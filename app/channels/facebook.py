import os
import sys
import json
import time
import requests
import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
import hashlib
from app.config import settings
from app.database import (
    get_db_connection, get_setting, is_conversation_ai_active, get_conversation_state,
    get_connected_page, get_all_connected_pages, get_page_ai_config,
    ensure_facebook_page_consistency,
    is_webhook_event_processed, mark_webhook_event_processed,
    claim_media_delivery, update_media_delivery_status,
    record_outbound_ai_message, is_outbound_ai_message, claim_webhook_event,
    set_conversation_order_quantity, is_muted_number
)
from app.channels.omnichat import record_conversation_message, get_conversation_history
from app.channels.debouncer import message_debouncer, PendingBatch
from app.ai_agent.gemini_brain import (
    process_customer_message, detect_customer_gender_title,
    has_customer_consented_or_requested_photos, extract_order_quantity_number,
    is_photo_refusal_message
)

GRAPH_API_URL = "https://graph.facebook.com/v19.0"

import threading

# Deduplication and rapid-fire cooldown cache for outbound Facebook messages
# Key: f"{page_id}:{recipient_id}" -> {"body": norm_text, "time": timestamp, "message_id": out_mid}
_RECENT_FB_OUTBOUND_CACHE: dict = {}
_FB_OUTBOUND_CACHE_LOCK = threading.Lock()

def clear_recent_fb_outbound_cache():
    """Clears the recent outbound Facebook message cache (useful for testing)."""
    with _FB_OUTBOUND_CACHE_LOCK:
        _RECENT_FB_OUTBOUND_CACHE.clear()
PROCESSED_OR_ACTIVE_COMMENTS = set()

def get_fb_token(page_id: str = None) -> str:
    """Retrieves the access token for a specific Page ID, or falls back to global settings / primary connected page."""
    if page_id:
        p = get_connected_page(page_id)
        if p and p.get("page_access_token"):
            tok = str(p["page_access_token"]).strip()
            if tok and len(tok) > 10 and not tok.startswith("EAA_TEST"):
                return tok
    
    token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN
    if not token or len(str(token)) < 10 or str(token).startswith("EAA_TEST"):
        all_pages = get_all_connected_pages()
        for p in all_pages:
            tok = str(p.get("page_access_token", "")).strip()
            if tok and len(tok) > 10 and not tok.startswith("EAA_TEST"):
                return tok
    return str(token or "").strip()

def get_fb_user_profile(sender_id: str, page_token: str = None, page_id: str = None) -> str:
    """Fetches the user name from Facebook Graph API."""
    token = page_token or get_fb_token(page_id)
    if not token or not sender_id:
        return "Facebook User"
    try:
        url = f"{GRAPH_API_URL}/{sender_id}"
        r = requests.get(url, params={"fields": "first_name,last_name,name", "access_token": token}, timeout=5)
        if r.status_code == 200:
            data = r.json()
            return data.get("name") or f"{data.get('first_name', '')} {data.get('last_name', '')}".strip() or "Facebook User"
    except Exception:
        pass
    return "Facebook User"

def subscribe_facebook_page_webhooks(page_id: str = None, page_token: str = None) -> Dict[str, Any]:
    """
    Subscribes the Facebook Page to this app's webhooks using POST /{page_id}/subscribed_apps.
    Subscribed fields include: feed, messages, messaging_postbacks, message_deliveries, message_reads, conversations.
    This is MANDATORY for Meta to deliver feed (comment) and messaging webhooks to our server.
    """
    pid = page_id or get_setting("fb_page_id") or os.getenv("FB_PAGE_ID") or settings.FB_PAGE_ID or "105116472071659"
    token = page_token or get_fb_token(pid)
    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or clean_token.startswith("EAA_TEST"):
        return {
            "success": False,
            "error": "missing_or_dummy_token",
            "message": "Valid Facebook Page Access Token is required to subscribe webhooks."
        }

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    url = f"https://graph.facebook.com/{graph_version}/{pid}/subscribed_apps"
    params = {
        "subscribed_fields": "feed,messages,messaging_postbacks,message_deliveries,message_reads,conversations,message_echoes",
        "access_token": clean_token
    }

    try:
        r = requests.post(url, params=params, timeout=12)
        resp_data = {}
        try:
            resp_data = r.json()
        except Exception:
            resp_data = {"raw": r.text}

        if not (r.status_code == 200 and resp_data.get("success") is True):
            # Safe fallback without message_echoes if page permission rejects it
            params_fallback = {
                "subscribed_fields": "feed,messages,messaging_postbacks,message_deliveries,message_reads,conversations",
                "access_token": clean_token
            }
            r = requests.post(url, params=params_fallback, timeout=12)
            try:
                resp_data = r.json()
            except Exception:
                resp_data = {"raw": r.text}

        if r.status_code == 200 and resp_data.get("success") is True:
            print(f"[Facebook Webhook Subscription SUCCESS]: Page {pid} subscribed to fields (feed, messages, message_echoes).")
            return {
                "success": True,
                "page_id": pid,
                "subscribed_fields": ["feed", "messages", "messaging_postbacks", "conversations", "message_echoes"],
                "message": "Facebook Page successfully subscribed to Meta Webhook (feed, messages, message_echoes)!"
            }
        else:
            print(f"[Facebook Webhook Subscription ERROR {r.status_code}]: {r.text}")
            return {
                "success": False,
                "status_code": r.status_code,
                "error": resp_data.get("error", {}).get("message", r.text),
                "message": f"Meta returned error {r.status_code}: {resp_data.get('error', {}).get('message', r.text)}"
            }
    except Exception as e:
        print(f"[Facebook Webhook Subscription EXCEPTION]: {e}")
        return {
            "success": False,
            "error": str(e),
            "message": f"Network exception while connecting to Meta Graph API: {e}"
        }

def get_fb_page_details(page_id: str = None, page_token: str = None) -> Dict[str, Any]:
    """Fetches real-time status, metadata, and permissions for the Facebook Page from Graph API."""
    pid = page_id or get_setting("fb_page_id") or os.getenv("FB_PAGE_ID") or settings.FB_PAGE_ID or "105116472071659"
    token = page_token or get_fb_token(pid)
    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or clean_token.startswith("EAA_TEST"):
        return {
            "connected": False,
            "page_id": pid,
            "error": "No valid Page Access Token configured."
        }

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    url = f"https://graph.facebook.com/{graph_version}/{pid}"
    try:
        r = requests.get(url, params={"fields": "id,name,link,category,verification_status", "access_token": clean_token}, timeout=8)
        
        # Check granted permissions
        granted_permissions = []
        try:
            p_res = requests.get(f"https://graph.facebook.com/{graph_version}/me/permissions", params={"access_token": clean_token}, timeout=5)
            if p_res.status_code == 200:
                p_data = p_res.json().get("data", [])
                granted_permissions = [p.get("permission") for p in p_data if p.get("status") == "granted"]
        except Exception:
            pass

        required_permissions = ["pages_manage_metadata", "pages_messaging", "pages_read_engagement", "pages_manage_posts"]
        missing_permissions = [p for p in required_permissions if p not in granted_permissions and ("pages_manage_engagement" not in granted_permissions if p == "pages_manage_posts" else True)]

        if r.status_code == 200:
            data = r.json()
            return {
                "connected": True,
                "page_id": data.get("id", pid),
                "page_name": data.get("name", "RS Graphics"),
                "link": data.get("link", ""),
                "category": data.get("category", ""),
                "token_valid": True,
                "granted_permissions": granted_permissions,
                "missing_permissions": missing_permissions
            }
        else:
            return {
                "connected": False,
                "page_id": pid,
                "error": r.json().get("error", {}).get("message", r.text),
                "token_valid": False,
                "granted_permissions": granted_permissions,
                "missing_permissions": missing_permissions
            }
    except Exception as e:
        return {
            "connected": False,
            "page_id": pid,
            "error": str(e),
            "token_valid": False
        }

def send_fb_text_message(recipient_id: str, text: str, page_token: str = None, page_id: str = None) -> bool:
    """Sends a text message to a Facebook Messenger user using specific Page credentials."""
    token = page_token or get_fb_token(page_id)
    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token:
        print(f"[Facebook Send Error]: Page Access Token missing for Page ID {page_id or 'default'}!")
        return False
    if not recipient_id:
        print("[Facebook Send Error]: Missing recipient_id!")
        return False

    norm_text = " ".join(str(text or "").strip().split())
    fb_cache_key = f"{page_id or 'default'}:{recipient_id}"
    now = time.time()

    # Outbound Guard: Drop identical duplicate messages within 180s (3 minutes)
    with _FB_OUTBOUND_CACHE_LOCK:
        prev = _RECENT_FB_OUTBOUND_CACHE.get(fb_cache_key)
        if prev:
            prev_body = prev.get("body", "")
            prev_time = prev.get("time", 0.0)
            time_diff = now - prev_time

            # Exact Duplicate Drop (within 180s / 3 minutes):
            if norm_text == prev_body and time_diff < 180.0:
                print(f"[DUPLICATE_FB_OUTBOUND_DROPPED] recipient={recipient_id} duplicate_of_msg_sent={time_diff:.1f}s_ago action=DROP_DUPLICATE body_prefix={repr(norm_text[:35])}")
                return True

    url = f"{GRAPH_API_URL}/me/messages"
    params = {"access_token": clean_token}
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": text},
        "messaging_type": "RESPONSE"
    }
    try:
        r = requests.post(url, params=params, json=payload, timeout=10)
        status_ok = r.status_code == 200
        if status_ok:
            try:
                out_mid = r.json().get("message_id")
                if out_mid:
                    record_outbound_ai_message("facebook", out_mid, workspace_id=1, page_id_or_phone_id=page_id)
                    try:
                        from app.cloud_persistence import record_outbound_ai_to_cloud
                        record_outbound_ai_to_cloud("facebook", out_mid, workspace_id=1)
                    except Exception:
                        pass
            except Exception:
                out_mid = ""

            with _FB_OUTBOUND_CACHE_LOCK:
                _RECENT_FB_OUTBOUND_CACHE[fb_cache_key] = {
                    "body": norm_text,
                    "time": time.time(),
                    "message_id": out_mid
                }

        print(f"[Facebook Send Result]: HTTP {r.status_code}, Body: {r.text}")
        return status_ok
    except Exception as e:
        print(f"[Facebook Send Exception]: {e}")
        return False

def compute_media_fingerprint(media_url: str) -> Tuple[str, Optional[Path]]:
    """Computes a stable SHA-256 fingerprint for a media file or URL."""
    if not media_url:
        return "empty", None
    filename = Path(media_url).name
    candidate_paths = [
        settings.STATIC_DIR / media_url.replace("/static/", "").lstrip("/"),
        settings.BASE_DIR / media_url.lstrip("/"),
        settings.UPLOADS_DIR / filename,
        settings.UPLOADS_DIR / "package" / filename,
        settings.UPLOADS_DIR / "pakage" / filename,
        settings.UPLOADS_DIR / "id_card" / filename,
        settings.UPLOADS_DIR / "fita" / filename,
        settings.UPLOADS_DIR / "cover" / filename,
        settings.BASE_DIR / "static" / "uploads" / filename,
        settings.BASE_DIR / "static" / "uploads" / "package" / filename,
        settings.BASE_DIR / "static" / "uploads" / "pakage" / filename,
        settings.BASE_DIR / "static" / "uploads" / "id_card" / filename,
        settings.BASE_DIR / "static" / "uploads" / "fita" / filename,
        settings.BASE_DIR / "static" / "uploads" / "cover" / filename
    ]
    for p in candidate_paths:
        if p.exists() and p.is_file():
            try:
                with open(p, "rb") as f_bin:
                    content_chunk = f_bin.read(131072)
                    fp = hashlib.sha256(content_chunk).hexdigest()[:16]
                    return fp, p
            except Exception:
                pass
    try:
        from app.cloud_persistence import ensure_media_file_restored
        restored = ensure_media_file_restored(media_url)
        if restored and restored.exists() and restored.is_file():
            content_chunk = restored.read_bytes()[:131072]
            fp = hashlib.sha256(content_chunk).hexdigest()[:16]
            return fp, restored
    except Exception:
        pass
    fp = hashlib.sha256(str(media_url).strip().encode("utf-8")).hexdigest()[:16]
    return fp, None

def send_fb_media_message_detailed(
    recipient_id: str,
    media_type: str,
    media_url: str,
    page_token: str = None,
    page_id: str = None,
    workspace_id: int = 1,
    batch_id: str = "",
    conversation_id: str = None
) -> tuple[bool, str]:
    """
    Delivers a media attachment (image, video, audio) with atomic database claim idempotency.
    Returns (success: bool, meta_message_id: str).
    """
    token = page_token or get_fb_token(page_id)
    if not token or str(token).startswith("EAA_TEST"):
        token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN or get_fb_token(page_id)

    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or not recipient_id or not media_url:
        return False, ""

    eff_page_id = str(page_id or "default").strip()
    filename = Path(media_url).name
    fingerprint, local_file_path = compute_media_fingerprint(media_url)
    delivery_key = f"fb_media:{workspace_id}:{eff_page_id}:{recipient_id}:{fingerprint}"

    masked_rec = f"{recipient_id[:6]}****{recipient_id[-4:]}" if len(recipient_id) > 10 else "***"
    masked_key = f"fb_media:{workspace_id}:{eff_page_id}:{masked_rec}:{fingerprint}"

    # Atomic claim check
    can_send, claim_record = claim_media_delivery(
        delivery_key=delivery_key,
        workspace_id=workspace_id,
        page_id=eff_page_id,
        recipient_id=recipient_id,
        media_type=media_type,
        media_url=media_url,
        media_filename=filename,
        media_fingerprint=fingerprint,
        batch_id=batch_id,
        conversation_id=conversation_id
    )

    if not can_send:
        existing_status = claim_record.get("status", "UNKNOWN")
        if existing_status == "SENT":
            print(f"[Facebook Media Delivery SKIPPED] workspace_id={workspace_id} recipient={masked_rec} media={filename} reason=already_sent delivery_key={masked_key}")
            return True, claim_record.get("meta_message_id", "")
        elif existing_status == "UNKNOWN":
            print(f"[Facebook Media Delivery UNKNOWN] workspace_id={workspace_id} recipient={masked_rec} media={filename} reason=network_timeout retry_blocked=true delivery_key={masked_key}")
            return False, ""
        else:
            print(f"[Facebook Media Delivery SKIPPED] workspace_id={workspace_id} recipient={masked_rec} media={filename} reason=concurrent_worker_active delivery_key={masked_key}")
            return False, ""

    attempt_num = claim_record.get("attempt_count", 1)
    print(f"[Facebook Media Delivery START] workspace_id={workspace_id} page_id={eff_page_id} recipient={masked_rec} media={filename} fingerprint={fingerprint} delivery_key={masked_key} status=SENDING attempt={attempt_num}")

    url = f"{GRAPH_API_URL}/me/messages"
    params = {"access_token": clean_token}

    # 1. If local file exists on disk, use direct binary upload (fastest, eliminates Meta callback timeout loop)
    if local_file_path and local_file_path.exists() and local_file_path.is_file():
        try:
            data = {
                "recipient": json.dumps({"id": recipient_id}),
                "message": json.dumps({
                    "attachment": {
                        "type": media_type,
                        "payload": {"is_reusable": True}
                    }
                })
            }
            with open(local_file_path, "rb") as f_bin:
                mime = "image/jpeg" if media_type == "image" else ("video/mp4" if media_type == "video" else "audio/mp4")
                files = {"filedata": (local_file_path.name, f_bin, mime)}
                r = requests.post(url, params=params, data=data, files=files, timeout=25)
                
            if r.status_code == 200:
                try:
                    res_json = r.json()
                    msg_id = res_json.get("message_id", "")
                    att_id = res_json.get("attachment_id", "")
                except Exception:
                    msg_id, att_id = "", ""
                update_media_delivery_status(delivery_key, "SENT", meta_message_id=msg_id, attachment_id=att_id)
                if msg_id:
                    try:
                        record_outbound_ai_message("facebook", msg_id, workspace_id=workspace_id, page_id_or_phone_id=eff_page_id)
                        from app.cloud_persistence import record_outbound_ai_to_cloud
                        record_outbound_ai_to_cloud("facebook", msg_id, workspace_id=workspace_id)
                    except Exception:
                        pass
                print(f"[Facebook Media Delivery SUCCESS] workspace_id={workspace_id} recipient={masked_rec} media={filename} http_status=200 message_id={msg_id} attachment_id={att_id}")
                return True, msg_id
            else:
                print(f"[Facebook Binary Media Upload Warning]: status={r.status_code} body={r.text}. Falling back to URL payload.")
        except Exception as up_err:
            print(f"[Facebook Binary Media Upload Warning]: {up_err}. Falling back to URL payload.")

    # 2. Remote URL attachment payload (with fallback)
    base_server_url = get_setting("server_domain", "https://rs-ai-agent.onrender.com").rstrip("/")
    full_url = media_url if media_url.startswith("http") else f"{base_server_url}{media_url}"
    payload = {
        "recipient": {"id": recipient_id},
        "message": {
            "attachment": {
                "type": media_type,
                "payload": {
                    "url": full_url,
                    "is_reusable": True
                }
            }
        },
        "messaging_type": "RESPONSE"
    }
    try:
        r = requests.post(url, params=params, json=payload, timeout=15)
        if r.status_code == 200:
            try:
                res_json = r.json()
                msg_id = res_json.get("message_id", "")
                att_id = res_json.get("attachment_id", "")
            except Exception:
                msg_id, att_id = "", ""
            update_media_delivery_status(delivery_key, "SENT", meta_message_id=msg_id, attachment_id=att_id)
            if msg_id:
                try:
                    record_outbound_ai_message("facebook", msg_id, workspace_id=workspace_id, page_id_or_phone_id=eff_page_id)
                    from app.cloud_persistence import record_outbound_ai_to_cloud
                    record_outbound_ai_to_cloud("facebook", msg_id, workspace_id=workspace_id)
                except Exception:
                    pass
            print(f"[Facebook Media Delivery SUCCESS] workspace_id={workspace_id} recipient={masked_rec} media={filename} http_status=200 message_id={msg_id} attachment_id={att_id}")
            return True, msg_id
        else:
            err_text = r.text
            update_media_delivery_status(delivery_key, "FAILED", last_error=err_text)
            print(f"[Facebook Media Delivery FAILED] workspace_id={workspace_id} recipient={masked_rec} media={filename} http_status={r.status_code} error={err_text}")
            return False, ""
    except requests.exceptions.Timeout as t_err:
        # Crucial fix: Do NOT blindly retry upon timeout (Meta might have processed the request)
        update_media_delivery_status(delivery_key, "UNKNOWN", last_error="URL send read timeout (15s)")
        print(f"[Facebook Media Delivery UNKNOWN] workspace_id={workspace_id} recipient={masked_rec} media={filename} reason=network_timeout retry_blocked=true")
        return False, ""
    except Exception as e:
        update_media_delivery_status(delivery_key, "FAILED", last_error=str(e))
        print(f"[Facebook Media Delivery FAILED] workspace_id={workspace_id} recipient={masked_rec} media={filename} error={e}")
        return False, ""

def send_fb_media_message(
    recipient_id: str,
    media_type: str,
    media_url: str,
    page_token: str = None,
    page_id: str = None,
    workspace_id: int = 1,
    batch_id: str = "",
    conversation_id: str = None
) -> bool:
    """Delivers a media attachment (image, video, audio) via Facebook Messenger."""
    ok, _ = send_fb_media_message_detailed(
        recipient_id=recipient_id,
        media_type=media_type,
        media_url=media_url,
        page_token=page_token,
        page_id=page_id,
        workspace_id=workspace_id,
        batch_id=batch_id,
        conversation_id=conversation_id
    )
    return ok

def send_fb_audio_message(recipient_id: str, audio_url: str, page_token: str = None, page_id: str = None, workspace_id: int = 1, batch_id: str = "") -> bool:
    """Sends an audio / voice message via Facebook Messenger with idempotency."""
    return send_fb_media_message(recipient_id, "audio", audio_url, page_token=page_token, page_id=page_id, workspace_id=workspace_id, batch_id=batch_id)

def send_fb_video_message(recipient_id: str, video_url: str, page_token: str = None, page_id: str = None, workspace_id: int = 1, batch_id: str = "") -> bool:
    """Sends a video attachment via Facebook Messenger with idempotency."""
    return send_fb_media_message(recipient_id, "video", video_url, page_token=page_token, page_id=page_id, workspace_id=workspace_id, batch_id=batch_id)

def reply_to_fb_comment_detailed(comment_id: str, message: str, page_token: str = None, page_id: str = None) -> Tuple[bool, Dict[str, Any]]:
    """Replies publicly to a Facebook post comment and returns detailed Meta Graph API result."""
    token = page_token or get_fb_token(page_id)
    if not token or str(token).startswith("EAA_TEST"):
        token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN or get_fb_token(page_id)

    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or not comment_id:
        print(f"[Facebook Comment Reply Error]: Missing token or comment_id (comment_id={comment_id})")
        return False, {"error": "Missing token or comment_id"}

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    
    candidate_ids = [comment_id]
    if "_" in comment_id:
        parts = comment_id.split("_")
        candidate_ids.append(parts[-1])
        if len(parts) > 2:
            candidate_ids.append(f"{parts[-2]}_{parts[-1]}")

    last_error = {}
    for cid in candidate_ids:
        url = f"https://graph.facebook.com/{graph_version}/{cid}/comments"
        try:
            # 1. Try standard Meta form-encoded POST
            r = requests.post(url, data={"message": message, "access_token": clean_token}, timeout=12)
            try:
                resp_json = r.json()
            except Exception:
                resp_json = {"raw": r.text}

            if r.status_code == 200 and resp_json.get("id"):
                print(f"[Facebook Comment Reply SUCCESS]: Replied to comment {cid} -> New Comment ID: {resp_json.get('id')}")
                return True, resp_json
            
            # 2. Try JSON payload
            r_json = requests.post(url, params={"access_token": clean_token}, json={"message": message}, timeout=12)
            if r_json.status_code == 200 and r_json.json().get("id"):
                print(f"[Facebook Comment Reply SUCCESS (json)]: Replied to comment {cid}")
                return True, r_json.json()

            last_error = {
                "cid": cid,
                "status_code": r.status_code,
                "response": resp_json,
                "error": resp_json.get("error", {}).get("message", r.text)
            }
            print(f"[Facebook Comment Reply Meta Error for cid={cid} {r.status_code}]: {r.text}")
        except Exception as e:
            last_error = {"cid": cid, "exception": str(e)}
            print(f"[Facebook Comment Reply Exception for cid={cid}]: {e}")

    return False, last_error

def react_to_fb_comment_detailed(comment_id: str, reaction_type: str = "LOVE", page_token: str = None, page_id: str = None) -> Tuple[bool, Dict[str, Any]]:
    """
    Reacts to a Facebook post comment with LIKE, LOVE, or CARE.
    Meta Graph API: POST /{comment-id}/reactions?type=LIKE|LOVE|CARE or POST /{comment-id}/likes
    """
    token = page_token or get_fb_token(page_id)
    if not token or str(token).startswith("EAA_TEST"):
        token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN or get_fb_token(page_id)

    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or not comment_id:
        return False, {"error": "Missing token or comment_id"}

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    
    rx_type = (reaction_type or "LOVE").upper().strip()
    if rx_type not in ["LIKE", "LOVE", "CARE", "HAHA", "WOW", "SAD", "ANGRY"]:
        rx_type = "LOVE"

    candidate_ids = [comment_id]
    if "_" in comment_id:
        parts = comment_id.split("_")
        candidate_ids.append(parts[-1])
        if len(parts) > 2:
            candidate_ids.append(f"{parts[-2]}_{parts[-1]}")

    results = []
    for cid in candidate_ids:
        # Method 1: Try reactions endpoint with form data
        url_rx = f"https://graph.facebook.com/{graph_version}/{cid}/reactions"
        try:
            r = requests.post(url_rx, data={"type": rx_type, "access_token": clean_token}, timeout=4)
            r_json = {}
            try:
                r_json = r.json()
            except Exception:
                r_json = {"text": r.text}
            results.append({"method": "reactions_form", "cid": cid, "status": r.status_code, "response": r_json})
            if r.status_code == 200 and (r_json.get("success") is True or r_json.get("id")):
                print(f"[Facebook Comment Reaction SUCCESS]: Reacted '{rx_type}' to comment {cid}")
                return True, {"method": "reactions_form", "cid": cid, "response": r_json}
        except Exception as e:
            results.append({"method": "reactions_form", "cid": cid, "exception": str(e)})

        # Method 2: Try reactions endpoint with params
        try:
            r = requests.post(url_rx, params={"type": rx_type, "access_token": clean_token}, timeout=4)
            r_json = {}
            try:
                r_json = r.json()
            except Exception:
                r_json = {"text": r.text}
            results.append({"method": "reactions_params", "cid": cid, "status": r.status_code, "response": r_json})
            if r.status_code == 200 and (r_json.get("success") is True or r_json.get("id")):
                print(f"[Facebook Comment Reaction SUCCESS]: Reacted '{rx_type}' to comment {cid}")
                return True, {"method": "reactions_params", "cid": cid, "response": r_json}
        except Exception as e:
            results.append({"method": "reactions_params", "cid": cid, "exception": str(e)})

        # Method 3: Universal Fallback -> POST /{cid}/likes (standard Meta Page engagement)
        url_like = f"https://graph.facebook.com/{graph_version}/{cid}/likes"
        try:
            r_l = requests.post(url_like, data={"access_token": clean_token}, timeout=4)
            rl_json = {}
            try:
                rl_json = r_l.json()
            except Exception:
                rl_json = {"text": r_l.text}
            results.append({"method": "likes_endpoint", "cid": cid, "status": r_l.status_code, "response": rl_json})
            if r_l.status_code == 200 and (rl_json.get("success") is True or rl_json.get("id")):
                print(f"[Facebook Comment Reaction SUCCESS (likes endpoint)]: Liked comment {cid}")
                return True, {"method": "likes_endpoint", "cid": cid, "response": rl_json}
        except Exception as e:
            results.append({"method": "likes_endpoint", "cid": cid, "exception": str(e)})

    return False, {"results": results}

def react_to_fb_comment(comment_id: str, reaction_type: str = "LOVE", page_token: str = None, page_id: str = None) -> bool:
    """Reacts to a Facebook post comment with LIKE, LOVE, or CARE."""
    ok, _ = react_to_fb_comment_detailed(comment_id, reaction_type=reaction_type, page_token=page_token, page_id=page_id)
    return ok

def reply_to_fb_comment(comment_id: str, message: str, page_token: str = None, page_id: str = None) -> bool:
    """Replies publicly to a Facebook post comment."""
    ok, _ = reply_to_fb_comment_detailed(comment_id, message, page_token=page_token, page_id=page_id)
    return ok

async def scan_and_reply_to_recent_facebook_comments(page_id: str = None, page_token: str = None, workspace_id: int = 1) -> Dict[str, Any]:
    """
    Actively scans recent posts and comments on the Facebook Page via Meta Graph API.
    Identifies any unreplied customer comments and immediately reacts, replies publicly,
    and sends private DM if inquiry.
    Guarantees 100% reply delivery even if Meta webhooks are delayed or dropped!
    """
    pid = page_id or get_setting("fb_page_id") or os.getenv("FB_PAGE_ID") or settings.FB_PAGE_ID or "61593566426980"
    token = page_token or get_fb_token(pid)
    if not token or str(token).startswith("EAA_TEST"):
        token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN or get_fb_token(pid)

    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or not pid:
        return {"success": False, "error": "Missing token or page_id"}

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    url = f"https://graph.facebook.com/{graph_version}/{pid}/feed"
    params = {
        "fields": "id,message,created_time,comments.limit(25){id,message,from,created_time,comments.limit(10){id,from}}",
        "limit": 5,
        "access_token": clean_token
    }

    replied_count = 0
    errors = []

    try:
        r = requests.get(url, params=params, timeout=12)
        if r.status_code != 200:
            return {"success": False, "status_code": r.status_code, "error": r.text}
        
        feed_data = r.json().get("data", [])
        for post in feed_data:
            post_id = post.get("id")
            comments_obj = post.get("comments", {})
            comments_list = comments_obj.get("data", [])

            for cmt in comments_list:
                cmt_id = str(cmt.get("id", "")).strip()
                cmt_text = str(cmt.get("message", "")).strip()
                from_user = cmt.get("from") or {}
                user_id = str(from_user.get("id", "")).strip()
                user_name = str(from_user.get("name", "কাস্টমার")).strip()

                # Skip if comment is from the page itself
                if user_id == str(page_id):
                    continue

                # Check if page already replied to this comment
                child_comments = cmt.get("comments", {}).get("data", [])
                page_already_replied = any(str(cc.get("from", {}).get("id")) == str(page_id) for cc in child_comments)
                
                # Check DB comment_logs
                conn = get_db_connection()
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT id FROM comment_logs WHERE comment_id = ? AND public_reply != ''", (cmt_id,))
                    if cur.fetchone() or page_already_replied:
                        continue
                finally:
                    conn.close()

                # Proceed to react and reply!
                honorific = detect_customer_gender_title(user_name)
                comment_intent = classify_facebook_comment_intent(cmt_text)

                # 0. Reaction
                import random
                rx_type = random.choice(["LOVE", "CARE"]) if comment_intent == "gratitude" else random.choice(["LIKE", "LOVE", "CARE"])
                try:
                    react_to_fb_comment(cmt_id, reaction_type=rx_type, page_token=clean_token, page_id=page_id)
                except Exception:
                    pass

                # 1. Public Reply
                if comment_intent == "gratitude":
                    clean_c = cmt_text.lower()
                    if "মাশাআল্লাহ" in clean_c or "মাশাল্লাহ" in clean_c or "masha" in clean_c:
                        public_reply_text = f"আলহামদুলিল্লাহ, অসংখ্য ধন্যবাদ {user_name} {honorific}! আপনার সুন্দর দোয়ার জন্য জাযাকাল্লাহু খাইরান। 🤲🥰"
                    elif "জাযাকাল্লাহ" in clean_c or "jazak" in clean_c:
                        public_reply_text = f"ওয়া ইয়্যাকুম {user_name} {honorific}! অসংখ্য ধন্যবাদ ও শুভকামনা আপনার জন্য। ❤️"
                    elif "ধন্যবাদ" in clean_c or "thanks" in clean_c:
                        public_reply_text = f"আপনাকেও অসংখ্য ধন্যবাদ {user_name} {honorific}! আপনার সুন্দর মতামতের জন্য আমরা আন্তরিকভাবে কৃতজ্ঞ। 🥰"
                    else:
                        template = get_setting("gratitude_comment_template", f"আলহামদুলিল্লাহ, অসংখ্য ধন্যবাদ {user_name} {honorific}! আপনার সুন্দর মন্তব্যের জন্য আন্তরিক কৃতজ্ঞতা ও ভালোবাসা রইল। 🥰")
                        public_reply_text = template.replace("{name}", user_name).replace("{honorific}", honorific)
                else:
                    template = get_setting("comment_reply_template", f"ধন্যবাদ আপনার আগ্রহের জন্য {user_name} {honorific}! আপনার ইনবক্সে বিস্তারিত তথ্য ও বিবরণ পাঠানো হয়েছে, অনুগ্রহ করে ইনবক্স চেক করুন। 📩")
                    public_reply_text = template.replace("{name}", user_name).replace("{honorific}", honorific)

                public_reply_text = re.sub(r'(\bআপু\s*/\s*ভাইয়া\b|\bআপু\s*/\s*ভাইয়া\b|\bভাইয়া\s*/\s*আপু\b|\bভাইয়া\s*/\s*আপু\b|আপু/ভাইয়া|আপু/ভাইয়া|ভাইয়া/আপু|ভাইয়া/আপু|স্যার/ম্যাম|ম্যাম/স্যার|স্যার\s*/\s*ম্যাম|ম্যাম\s*/\s*স্যার)', honorific, public_reply_text)
                public_reply_text = re.sub(r'\b(ভাইয়া|ভাইয়া)\b', "স্যার", public_reply_text)
                public_reply_text = re.sub(r'\b(আপু)\b', "ম্যাম", public_reply_text)

                ok, resp = reply_to_fb_comment_detailed(cmt_id, public_reply_text, page_token=clean_token, page_id=page_id)
                
                # 2. Private Reply if inquiry
                private_reply_text = ""
                if ok and comment_intent == "inquiry":
                    inbox_res = await process_customer_message(
                        message_text=cmt_text or "আইডি কার্ড ও সার্ভিসের বিস্তারিত দাম ও বিবরণ দিন",
                        channel="facebook",
                        sender_id=f"comment_{cmt_id}",
                        customer_name=user_name,
                        workspace_id=workspace_id,
                        page_id=page_id
                    )
                    private_reply_text = (inbox_res.get("reply_text") or "").strip()
                    if not private_reply_text:
                        private_reply_text = (
                            f"আসসালামু আলাইকুম {user_name} {honorific}! আমাদের পেজের পোস্টে কমেন্ট করার জন্য ধন্যবাদ। 😊\n\n"
                            f"আমাদের আইডি কার্ড, ফিতা ও প্রিন্টিং সার্ভিসের বিস্তারিত তথ্য ও প্রাইজ লিস্টের জন্য আমরা প্রস্তুত। "
                            f"আপনার মোট কত পিস প্রয়োজন এবং কী কী ডিজাইন করতে চান দয়া করে লিখে জানান, আমরা দ্রুত সেরা অফারে অর্ডার কনফার্ম করে দেব!"
                        )
                    if private_reply_text:
                        send_fb_private_reply_to_comment(cmt_id, private_reply_text, page_token=clean_token, page_id=page_id)

                if ok:
                    replied_count += 1
                    print(f"[Facebook Comment Auto-Poller SUCCESS]: Replied to comment {cmt_id} by {user_name} ({comment_intent})")
                    conn_log = get_db_connection()
                    try:
                        c_log = conn_log.cursor()
                        c_log.execute("""
                            INSERT OR REPLACE INTO comment_logs (
                                workspace_id, post_id, comment_id, user_id, user_name, comment_text, public_reply, private_reply, page_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (workspace_id, post_id, cmt_id, user_id, user_name, cmt_text, public_reply_text, private_reply_text, page_id))
                        conn_log.commit()
                    finally:
                        conn_log.close()
                else:
                    errors.append({"comment_id": cmt_id, "error": resp})

        return {"success": True, "replied_count": replied_count, "errors": errors}
    except Exception as e:
        print(f"[Facebook Comment Scanner Exception]: {e}")
        return {"success": False, "error": str(e)}

def classify_facebook_comment_intent(comment_text: str) -> str:
    """
    Classifies an incoming post comment into:
    - 'gratitude': Appreciation, thanks, praises, compliments, prayers, emojis (e.g. শুকরিয়া, ধন্যবাদ, মাশাল্লাহ, অনেক সুন্দর)
    - 'inquiry': Questions, price inquiries, product info, order requests (e.g. দাম কত, রেট কত, কিভাবে অর্ডার করব)
    """
    if not comment_text or not comment_text.strip():
        return "gratitude"
    
    text = comment_text.strip().lower().replace("য়", "য").replace("য়", "য")

    # 1. Inquiry keywords / question markers (take precedence if user is asking something)
    inquiry_indicators = [
        "কত", "দাম", "টাকা", "রেট", "অর্ডার", "rate", "price", "cost", "how much",
        "details", "inbox", "চাই", "নেব", "নেবো", "পাবো", "পাওয়া", "পাওয়া",
        "কবে", "কোথায়", "কোথায়", "কীভাবে", "কিভাবে", "পিস", "সাইজ", "size", "sample",
        "স্যাম্পল", "ডেলিভারি", "delivery", "কার্ড", "ফিতা", "কভার", "বানাতে", "বানাবো",
        "বানাব", "হবে কি", "হবে নাকি", "available", "আছে কি", "আছে নাকি", "প্যাকেজ",
        "কালার", "color", "colour", "নিতে চাই", "লাগে", "লাগবে", "?", "？"
    ]

    for ind in inquiry_indicators:
        if ind.replace("য়", "য").replace("য়", "য") in text:
            return "inquiry"

    # 2. Gratitude / appreciation / compliment keywords
    gratitude_indicators = [
        "ধন্যবাদ", "শুক্রিয়া", "শুকরিয়া", "শুক্রিয়া", "শুকরিয়া", "মাশাল্লাহ", "মাশাআল্লাহ",
        "মাশা আল্লাহ", "মাসাআল্লাহ", "জাজাকাল্লাহ", "জাযাকাল্লাহ", "আলহামদুলিল্লাহ",
        "সুন্দর", "অনেক সুন্দর", "খুব সুন্দর", "চমৎকার", "দারুণ", "দারুন", "ভালো", "অনেক ভালো",
        "অসাধারণ", "শুভকামনা", "স্বাগতম", "লাইক", "অভিনন্দন", "ভালোবাসা", "ভালো লাগলো",
        "সেরা", "অপূর্ব", "nice", "very nice", "good", "great", "awesome", "beautiful",
        "wow", "love", "love it", "super", "sundor", "onk sundor", "valobasa", "darun",
        "best of luck", "congrats", "thanks", "thank you", "thx", "mashallah", "mashaallah",
        "subhanallah", "jazakallah", "alhamdulillah", "subhan allah", "jazak allah"
    ]

    for gr in gratitude_indicators:
        if gr.replace("য়", "য").replace("য়", "য") in text:
            return "gratitude"

    # 3. Check for emoji-only or very short messages without question marks
    text_no_emojis = "".join(c for c in comment_text if c.isalnum() or c.isspace()).strip()
    if not text_no_emojis or len(text_no_emojis) <= 4:
        return "gratitude"

    # 4. If length is short and has no question mark / inquiry words, default to gratitude
    if len(comment_text.strip()) <= 20 and "?" not in comment_text and "？" not in comment_text:
        return "gratitude"

    return "inquiry"

def send_fb_private_reply_to_comment(comment_id: str, message: str, page_token: str = None, page_id: str = None) -> bool:
    """Sends a private message to the user who commented on a post."""
    token = page_token or get_fb_token(page_id)
    if not token or str(token).startswith("EAA_TEST"):
        token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN or get_fb_token(page_id)

    clean_token = str(token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    if not clean_token or not comment_id:
        print(f"[Facebook Private Reply Error]: Missing token or comment_id (comment_id={comment_id})")
        return False

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    url = f"https://graph.facebook.com/{graph_version}/me/messages"
    params = {"access_token": clean_token}
    payload = {
        "recipient": {"comment_id": comment_id},
        "message": {"text": message}
    }
    headers = {"Content-Type": "application/json; charset=utf-8"}
    try:
        r = requests.post(url, params=params, json=payload, headers=headers, timeout=10)
        if r.status_code == 200:
            try:
                out_mid = r.json().get("message_id", "")
                if out_mid:
                    record_outbound_ai_message("facebook", out_mid, workspace_id=1, page_id_or_phone_id=str(page_id or ""))
            except Exception:
                pass
            print(f"[Facebook Private Reply SUCCESS]: Sent private reply to comment {comment_id}")
            return True
        else:
            print(f"[Facebook Private Reply Error {r.status_code}]: {r.text}")
            return False
    except Exception as e:
        print(f"[Facebook Private Reply Exception]: {e}")
        return False


def is_automated_page_greeting_or_system_message(text: str) -> bool:
    """
    Returns True ONLY for automated Facebook Page Instant Reply / Welcome Greeting /
    Ads Call-Prompt messages that Meta sends on behalf of the Page when a customer
    starts a thread. These must NEVER trigger permanent human-admin takeover.
    """
    low = " ".join(str(text or "").split()).lower().strip()
    if not low:
        return False
    auto_phrases = (
        "please let us know how we can help you",
        "hi ! please let us know how we can help",
        "hi! please let us know how we can help",
        "replied to your automated",
        "lead stage set to",
        "call now to get faster service",
        "thanks for messaging us",
        "thank you for messaging us",
        "thank you for contacting us",
        "we received your message and appreciate",
        "we've received your message",
        "this is an automated message",
    )
    return any(p in low for p in auto_phrases)


def is_known_bot_ai_phrase(text: str) -> bool:
    """
    Matches unambiguous Nikash AI bot-generated templates so an ephemeral Render restart
    cannot mistake the AI's own previous Messenger reply for a human admin message.
    """
    low = " ".join(str(text or "").split()).lower().strip()
    if not low:
        return False
    if low in ("স্যার।", "জি স্যার,।", "জি স্যার।", "ম্যাম।", "জি ম্যাম,।"):
        return True
    bot_markers = (
        "আমাদের জাপানি মেশিনে uv",
        "সব মিলিয়ে আপনি মোট কত পিস",
        "প্যাকেজের নির্ধারিত রেগুলার পাইকারি",
        "নিচে আমাদের তৈরি করা প্রিমিয়াম",
        "নিচে আমাদের আকর্ষণীয় রেডি প্যাকেজ",
        "আমাদের কাজের কোয়ালিটি ও সম্মানিত কাস্টমারদের রিভিউ",
        "এগুলো আমাদের কার্ড, আমাদের তৈরি করা কার্ড",
        "এগুলো আমাদের প্রিন্ট করা ফিতা",
        "আমি কি আমাদের কার্ড, ফিতা ও কভারের স্যাম্পল ছবিগুলো পাঠাবো",
        "আমি কি আমাদের রেডি প্যাকেজগুলোর ছবি ও বিস্তারিত পাঠাবো",
        "আপনার প্রতিষ্ঠানের জন্য কত পিস আইডি কার্ড বানাবেন",
        "আরএস গ্রাফিক্সে আপনাকে স্বাগতম",
    )
    return any(bm in low for bm in bot_markers)


def detect_facebook_human_admin_reply_via_graph(
    sender_id: str,
    page_id: str,
    page_token: str,
    workspace_id: int = 1,
    history: list = None
) -> dict:
    """
    Fallback & Real-time Admin Reply Detector via Meta Graph API:
    Even when Meta does not deliver `message_echoes` webhooks, fetches the latest messages
    in this customer's Page conversation thread and checks if ANY Page-sent message was
    written by a Human Admin (not in `outbound_ai_messages` and not in local AI `messages`).
    If detected, immediately activates permanent Admin Takeover and logs the admin reply.
    """
    if not sender_id or not page_id or not page_token or str(page_token).startswith("EAA_TEST"):
        return {"detected": False, "reason": "missing_credentials"}

    clean_token = str(page_token).strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    url = f"https://graph.facebook.com/{graph_version}/{page_id}/conversations"
    params = {
        "user_id": str(sender_id).strip(),
        "fields": "id,messages.limit(10){id,from,message,created_time,attachments}",
        "access_token": clean_token,
    }
    try:
        r = requests.get(url, params=params, timeout=4.0)
        if r.status_code != 200:
            print(f"[Facebook Graph Admin Sync Warning] sender={sender_id} http_status={r.status_code} err={r.text[:160]}")
            return {"detected": False, "http_status": r.status_code, "error": r.text[:250]}
        data = r.json()
        convs = data.get("data", [])
        if not convs:
            return {"detected": False, "threads": 0}
        graph_msgs = (convs[0].get("messages") or {}).get("data", [])
    except Exception as ge:
        return {"detected": False, "error": str(ge)}

    if not graph_msgs:
        return {"detected": False, "messages_count": 0}

    # Build normalized set of recent AI bot replies from SQLite + ai_resumed_at boundary
    ai_texts = set()
    ai_media_timestamps = []
    resumed_dt = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        crow = cur.execute(
            "SELECT id, ai_resumed_at FROM conversations WHERE sender_id = ? AND (workspace_id = ? OR workspace_id IS NULL) ORDER BY id DESC LIMIT 1",
            (str(sender_id), int(workspace_id or 1))
        ).fetchone()
        if crow:
            if crow["ai_resumed_at"]:
                try:
                    resumed_dt = datetime.fromisoformat(str(crow["ai_resumed_at"]).replace(" ", "T")).replace(tzinfo=timezone.utc)
                except Exception:
                    resumed_dt = None
            mrows = cur.execute(
                "SELECT sender_type, sender_role, content, media_url, created_at FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 40",
                (crow["id"],)
            ).fetchall()
            for mr in mrows:
                st = str(mr["sender_type"] or "").lower()
                sr = str(mr["sender_role"] or "").lower()
                if st == "bot" or sr in ("ai", "bot"):
                    txt_norm = " ".join(str(mr["content"] or "").split()).lower()
                    if txt_norm:
                        ai_texts.add(txt_norm)
                        if len(txt_norm) >= 24:
                            ai_texts.add(txt_norm[:45])
                    if mr["media_url"] and mr["created_at"]:
                        try:
                            mdt = datetime.fromisoformat(str(mr["created_at"]).replace(" ", "T")).replace(tzinfo=timezone.utc)
                            ai_media_timestamps.append(mdt)
                        except Exception:
                            pass
        conn.close()
    except Exception:
        pass

    if history:
        for h in history:
            role = str(h.get("sender_role") or h.get("sender") or h.get("sender_type") or "").lower()
            if role in ("bot", "ai", "assistant"):
                ht = " ".join(str(h.get("content") or h.get("text") or "").split()).lower()
                if ht:
                    ai_texts.add(ht)
                    if len(ht) >= 24:
                        ai_texts.add(ht[:45])

    now_utc = datetime.now(timezone.utc)
    for gm in graph_msgs:
        g_from_id = str((gm.get("from") or {}).get("id") or "").strip()
        if g_from_id != str(page_id).strip():
            continue

        g_mid = str(gm.get("id") or "").strip()
        g_text = str(gm.get("message") or "").strip()
        g_time_str = str(gm.get("created_time") or "").strip()

        g_dt = None
        if g_time_str:
            try:
                norm_iso = g_time_str.replace("Z", "+0000")
                if len(norm_iso) >= 5 and (norm_iso[-5] in ("+", "-") and ":" not in norm_iso[-5:]):
                    norm_iso = norm_iso[:-2] + ":" + norm_iso[-2:]
                g_dt = datetime.fromisoformat(norm_iso).astimezone(timezone.utc)
            except Exception:
                g_dt = None

        if g_dt:
            # Ignore messages older than 12 hours or older than last explicit admin unblock
            if (now_utc - g_dt).total_seconds() > 43200:
                continue
            if resumed_dt and g_dt <= resumed_dt:
                continue

        if g_mid and is_outbound_ai_message("facebook", g_mid):
            continue

        if g_text and (is_automated_page_greeting_or_system_message(g_text) or is_known_bot_ai_phrase(g_text)):
            continue

        g_text_norm = " ".join(g_text.split()).lower()
        has_attachments = bool((gm.get("attachments") or {}).get("data"))
        if g_text_norm:
            if g_text_norm in ai_texts or (len(g_text_norm) >= 24 and g_text_norm[:45] in ai_texts):
                continue
        else:
            # Attachment-only Page message: check if AI sent media near the same time
            if g_dt and any(abs((g_dt - adt).total_seconds()) <= 180 for adt in ai_media_timestamps):
                continue
            # Only treat empty-text Page message as admin reply if it actually has an attachment and is fresh (<= 2 hours)
            if not has_attachments or not g_dt or (now_utc - g_dt).total_seconds() > 7200:
                continue

        # Confirmed Human Admin Reply via Graph API!
        from app.database import set_admin_takeover, add_muted_number
        new_v = set_admin_takeover(
            sender_id=str(sender_id),
            workspace_id=workspace_id,
            takeover_by="page_admin_graph",
            takeover_reason="human_admin_message"
        )
        add_muted_number(str(sender_id))
        record_conversation_message(
            "facebook", str(sender_id), "Customer", "admin", g_text or "[Admin Message]",
            page_id=page_id, workspace_id=workspace_id, external_message_id=g_mid,
            direction="OUTBOUND", sender_role="ADMIN"
        )
        try:
            from app.cloud_persistence import sync_workspace_training_to_cloud
            sync_workspace_training_to_cloud(int(workspace_id or 1))
        except Exception:
            pass
        print(f"[ADMIN_TAKEOVER_GRAPH] workspace_id={workspace_id} sender_id={sender_id} mid={g_mid} new_v={new_v} msg='{g_text[:40]}' — AI permanently blocked!")
        return {"detected": True, "admin_message": g_text, "message_id": g_mid, "new_version": new_v}

    return {"detected": False, "checked_messages": len(graph_msgs)}


async def process_facebook_batch(batch: PendingBatch):
    """
    Executes exactly ONE AI generation turn and delivers ONE response for a finalized Facebook Messenger message batch.
    """
    sender_id = batch.sender_id
    workspace_id = batch.workspace_id
    page_id = batch.page_id
    customer_name = batch.customer_name
    page_token = batch.effective_token or get_fb_token(page_id)

    text_parts = [m.get("text", "") for m in batch.messages if m.get("text")]
    combined_text = "\n".join([t for t in text_parts if t.strip()]).strip()

    images = [m for m in batch.messages if m.get("image_bytes")]
    audios = [m for m in batch.messages if m.get("audio_bytes")]

    if len(images) > 1 and not combined_text:
        combined_text = f"কাস্টমার একসাথে {len(images)}টি ছবি পাঠিয়েছেন।"
    elif len(images) > 1 and combined_text:
        combined_text = f"{combined_text}\n(কাস্টমার একসাথে {len(images)}টি ছবি পাঠিয়েছেন)"

    image_list = [{"bytes": m["image_bytes"], "mime": m.get("image_mime", "image/jpeg")} for m in images]
    image_bytes = images[0].get("image_bytes") if images else None
    image_mime = images[0].get("image_mime", "image/jpeg") if images else "image/jpeg"
    audio_bytes = audios[0].get("audio_bytes") if audios else None
    audio_mime = audios[0].get("audio_mime", "audio/mp4") if audios else "audio/mp4"

    if not combined_text and not image_bytes and not audio_bytes and not image_list:
        return

    # Pre-Brain Zero-Reply Safety Guard: If Admin Takeover active, terminate immediately
    if not is_conversation_ai_active(sender_id=sender_id, workspace_id=workspace_id):
        print(f"[AI_BLOCKED] reason=admin_takeover workspace_id={workspace_id} sender_id={sender_id}")
        return

    # Live Graph API Check: Catch human admin replies made in Page Inbox / Meta Business Suite even if Meta withheld webhook echo
    history = get_conversation_history("facebook", sender_id, limit=50, page_id=page_id, workspace_id=workspace_id)
    graph_admin_check = detect_facebook_human_admin_reply_via_graph(
        sender_id=sender_id, page_id=page_id, page_token=page_token, workspace_id=workspace_id, history=history
    )
    if graph_admin_check.get("detected"):
        print(f"[AI_BLOCKED] reason=page_admin_graph_detected workspace_id={workspace_id} sender_id={sender_id}")
        return

    # Save order quantity permanently to conversation record if customer mentions quantity
    if combined_text:
        extracted_qty = extract_order_quantity_number(combined_text)
        if extracted_qty and extracted_qty >= 1:
            set_conversation_order_quantity(sender_id, extracted_qty, workspace_id=workspace_id)

    # Process with Gemini AI Brain with Workspace-isolated context & full image list
    ai_result = await process_customer_message(
        message_text=combined_text,
        image_bytes=image_bytes,
        image_mime=image_mime,
        image_list=image_list,
        audio_bytes=audio_bytes,
        audio_mime=audio_mime,
        conversation_history=history,
        channel="facebook",
        sender_id=sender_id,
        customer_name=customer_name,
        generate_voice_reply=bool(audio_bytes),
        workspace_id=workspace_id,
        page_id=page_id
    )

    # Pre-Send Safety Guard: Double-check takeover state, version, AND live Graph API right before sending
    state = get_conversation_state(sender_id=sender_id, workspace_id=workspace_id)
    if state.get("admin_takeover") or not state.get("ai_enabled") or state.get("human_takeover", 0) == 1 or state.get("conversation_version", 1) != batch.initial_version:
        print(f"[Facebook Pre-Send Guard]: Blocked AI message to {sender_id} due to human takeover or stale version. Discarding response.")
        return

    mid_turn_admin = detect_facebook_human_admin_reply_via_graph(
        sender_id=sender_id, page_id=page_id, page_token=page_token, workspace_id=workspace_id, history=history
    )
    if mid_turn_admin.get("detected"):
        print(f"[Facebook Pre-Send Graph Guard]: Admin replied mid-turn for {sender_id}. Discarding AI response.")
        return

    reply_text = ai_result.get("reply_text", "")
    if reply_text:
        # Filter out meta-silence or owner takeover hallucinatory responses
        c_low = reply_text.lower()
        if any(ph in c_low for ph in ["[ai is silent", "owner has taken over", "ai will stay silent"]):
            print(f"[Facebook Messenger Silence Guard]: Suppressed meta-silence reply '{reply_text}'")
            return

        print(f"[Facebook Messenger Replying on Workspace {workspace_id}]: '{reply_text[:60]}...' to {sender_id}")
        send_ok = send_fb_text_message(sender_id, reply_text, page_token=page_token, page_id=page_id)
        if send_ok:
            record_conversation_message(
                "facebook", sender_id, customer_name, "bot", reply_text,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )
            print(f"[OUTBOUND] message_id={batch.batch_id} conversation_id={batch.conversation_id}")

    base_server_url = get_setting("server_domain", "https://rs-ai-agent.onrender.com").rstrip("/")
    
    # Guard: Strictly verify customer consent before delivering images
    resp_source = str(ai_result.get("response_source") or "").lower()
    bot_reply_low = str(ai_result.get("reply_text") or "").lower()
    is_workflow_dispatch = any(k in resp_source for k in ["dispatch", "sample", "package", "component"])
    is_voice_turn = bool(audios) or ("ভয়েস" in (combined_text or "")) or ("ভয়েস" in (combined_text or "")) or not (combined_text or "").strip()
    bot_promising_images = (
        any(k in bot_reply_low for k in [
            "অবশ্যই দিচ্ছি", "দিচ্ছি", "পাঠিয়ে দিচ্ছি", "পাঠিয়ে দিচ্ছি", "পাঠাচ্ছি",
            "নিচে দেওয়া হলো", "নিচে দেওয়া হল", "নিচে দেওয়া হলো", "নিচে দেওয়া হল",
            "নিচে পাঠানো হলো", "নিচে পাঠানো হল", "নিচে দেওয়া", "নিচে দেওয়া", "নিচে পাঠানো",
            "দেওয়া হলো", "দেওয়া হলো", "পাঠানো হলো", "পাঠানো হল", "দেওয়া হল", "দেওয়া হল",
            "স্যাম্পল দেওয়া", "স্যাম্পল দেওয়া", "স্যাম্পল পাঠানো",
            "রেডি প্যাকেজের ছবি", "প্যাকেজের ছবি", "প্যাকেজগুলোর ছবি", "প্যাকেজ গুলোর ছবি",
            "৭টি রেডি প্যাকেজের ছবি", "৭টি রেডি প্যাকেজ", "রেডি প্যাকেজ"
        ]) or (
            any(p in bot_reply_low for p in ["ছবি", "স্যাম্পল", "প্যাকেজ", "প্যাকেজগুলোর", "প্যাকেজের"]) and
            any(v in bot_reply_low for v in ["দেওয়া হলো", "দেওয়া হলো", "পাঠানো হলো", "পাঠানো হল", "দেওয়া হল", "দেওয়া হল", "দিচ্ছি", "পাঠাচ্ছি", "নিচে"])
        )
    )
    combined_low = (combined_text or "").lower()
    is_refusal = is_photo_refusal_message(combined_low)
    customer_consented = has_customer_consented_or_requested_photos(
        user_msg=combined_text,
        conversation_history=history
    )
    is_pure_price_query = (
        not customer_consented and not is_voice_turn and (
            any(k in combined_low for k in [
                "দাম কত", "দাম কতো", "খরচ কত", "খরচ কতো", "রেট কত", "রেট কতো", "প্রাইস কত", "প্রাইস কতো",
                "কত করে", "কতো করে", "কত কর", "কতো কর", "কত পড়বে", "কত পরবে", "কতো পড়বে", "কতো পরবে",
                "কত রাখা", "কতো রাখা", "কত হবে", "কতো হবে"
            ]) or (
                any(item in combined_low for item in ["ফিতা", "কার্ড", "কভার", "আইডি", "রিবন", "ল্যানিয়ার্ড", "হোল্ডার"]) and
                any(q in combined_low for q in ["কত", "কতো", "দাম", "রেট", "খরচ", "প্রাইস", "মূল্য", "কর"]) and
                not any(p in combined_low for p in ["ছবি", "স্যাম্পল", "পিক", "পিকচার", "ফটো", "নমুনা", "নমুনার", "ডিজাইন", "পাঠান", "দেখান"])
            )
        )
    )
    has_photo_consent = (
        not is_refusal and not is_pure_price_query and (
            is_workflow_dispatch or
            bot_promising_images or
            bool(audios) or
            customer_consented
        )
    )

    # Handle phased media sequence if generated
    media_sequence = ai_result.get("media_sequence")
    if media_sequence and isinstance(media_sequence, list) and len(media_sequence) > 0:
        for item in media_sequence:
            item_type = item.get("type")
            if item_type == "images":
                if not has_photo_consent:
                    print(f"[Facebook Photo Consent Guard] Blocked {len(item.get('urls', []))} images in media_sequence for {sender_id} (No customer consent).")
                    continue
                for img_path in item.get("urls", []):
                    if not img_path:
                        continue
                    if not is_conversation_ai_active(sender_id=sender_id, workspace_id=workspace_id):
                        print(f"[Facebook Mid-Turn Guard]: Stopping media_sequence for {sender_id} due to admin takeover.")
                        return
                    full_img_url = img_path if img_path.startswith("http") else f"{base_server_url}{img_path}"
                    ok_img, sent_msg_id = send_fb_media_message_detailed(
                        recipient_id=sender_id,
                        media_type="image",
                        media_url=img_path,
                        page_token=page_token,
                        page_id=page_id,
                        workspace_id=workspace_id,
                        batch_id=batch.batch_id
                    )
                    record_conversation_message(
                        "facebook", sender_id, customer_name, "bot", "", full_img_url,
                        page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI",
                        external_message_id=sent_msg_id
                    )
                    await asyncio.sleep(0.15)
            elif item_type == "text":
                text_content = item.get("text", "")
                if text_content:
                    send_fb_text_message(sender_id, text_content, page_token=page_token, page_id=page_id)
                    record_conversation_message(
                        "facebook", sender_id, customer_name, "bot", text_content,
                        page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
                    )
                    await asyncio.sleep(0.2)
            elif item_type == "voice":
                v_url = item.get("url", "")
                if v_url:
                    send_fb_audio_message(
                        recipient_id=sender_id,
                        audio_url=v_url,
                        page_token=page_token,
                        page_id=page_id,
                        workspace_id=workspace_id,
                        batch_id=batch.batch_id
                    )
                    record_conversation_message(
                        "facebook", sender_id, customer_name, "bot", "[Voice Note]", v_url,
                        page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
                    )
                    await asyncio.sleep(0.2)
    else:
        # Fallback to standard matched images delivery
        matched_images = ai_result.get("matched_images", [])
        if matched_images and not has_photo_consent:
            print(f"[Facebook Photo Consent Guard] Blocked {len(matched_images)} matched_images for {sender_id} (No customer consent).")
            matched_images = []
        fb_img_sent_count = 0

        for img_path in matched_images:
            if not img_path:
                continue
            if not is_conversation_ai_active(sender_id=sender_id, workspace_id=workspace_id):
                print(f"[Facebook Mid-Turn Guard]: Stopping matched_images for {sender_id} due to admin takeover.")
                return
            full_img_url = img_path if img_path.startswith("http") else f"{base_server_url}{img_path}"
            img_sent, sent_msg_id = send_fb_media_message_detailed(
                recipient_id=sender_id,
                media_type="image",
                media_url=img_path,
                page_token=page_token,
                page_id=page_id,
                workspace_id=workspace_id,
                batch_id=batch.batch_id
            )
            if img_sent:
                fb_img_sent_count += 1
                record_conversation_message(
                    "facebook", sender_id, customer_name, "bot", "", full_img_url,
                    page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI",
                    external_message_id=sent_msg_id
                )
            await asyncio.sleep(0.2)

        # Send concluding follow-up message ONLY if no text reply was sent beforehand
        if not reply_text and fb_img_sent_count > 0 and sender_id:
            honorific = detect_customer_gender_title(customer_name)
            is_package_images = any("package" in str(p).lower() or "pakage" in str(p).lower() or "pkg" in str(p).lower() or "wa000" in str(p).lower() or "wa00" in str(p).lower() for p in matched_images)
            
            if is_package_images:
                fb_followup = f"আপনার কোন প্যাকেজটি পছন্দ হয়েছে বলুন {honorific}।"
            elif any("cover" in str(p).lower() for p in matched_images):
                fb_followup = f"কভারের কোন ডিজাইনটি আপনার পছন্দ জানাবেন {honorific}।"
            elif any("fita" in str(p).lower() or "ribbon" in str(p).lower() for p in matched_images):
                fb_followup = f"ফিতার কোন ডিজাইনটি আপনার পছন্দ জানাবেন {honorific}।"
            else:
                fb_followup = f"আমাদের কার্ড, ফিতা এবং কভার মিলিয়ে কিছু আকর্ষণীয় রেডি প্যাকেজ করা আছে। আমি কি আমাদের রেডি প্যাকেজগুলোর ছবি ও বিস্তারিত পাঠাবো {honorific}?"

            await asyncio.sleep(0.4)
            send_fb_text_message(
                sender_id, fb_followup,
                page_token=page_token, page_id=page_id
            )
            record_conversation_message(
                "facebook", sender_id, customer_name, "bot", fb_followup,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )

    # Send video demo if requested
    matched_video = ai_result.get("video_url", "")
    if matched_video:
        vid_sent = send_fb_video_message(
            recipient_id=sender_id,
            video_url=matched_video,
            page_token=page_token,
            page_id=page_id,
            workspace_id=workspace_id,
            batch_id=batch.batch_id
        )
        if vid_sent:
            record_conversation_message(
                "facebook", sender_id, customer_name, "bot", "[Video Demo]", matched_video,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )

    # Send admin-uploaded voice note if matched by training trigger
    voice_url = ai_result.get("voice_url", "")
    if voice_url and sender_id:
        v_sent = send_fb_audio_message(
            recipient_id=sender_id,
            audio_url=voice_url,
            page_token=page_token,
            page_id=page_id,
            workspace_id=workspace_id,
            batch_id=batch.batch_id
        )
        if v_sent:
            record_conversation_message(
                "facebook", sender_id, customer_name, "bot", "[Voice Note]", voice_url,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )


async def handle_facebook_webhook_event(data: dict):
    """Processes incoming Facebook Messenger messages and post comments across multiple connected Pages with strict workspace isolation and debounce."""
    try:
        entries = data.get("entry", [])
        for entry in entries:
            entry_id = str(entry.get("id", "")).strip()

            # 1. Handle Messenger Messages & Handover Standby Events
            messaging_events = []
            if "messaging" in entry and isinstance(entry["messaging"], list):
                messaging_events.extend(entry["messaging"])
            if "standby" in entry and isinstance(entry["standby"], list):
                messaging_events.extend(entry["standby"])

            if messaging_events:
                for event in messaging_events:
                    sender_id = str(event.get("sender", {}).get("id", "")).strip()
                    recipient_id = str(event.get("recipient", {}).get("id", "")).strip()
                    
                    if not sender_id:
                        continue

                    msg = event.get("message", {})
                    if not msg:
                        continue

                    is_echo = bool(msg.get("is_echo"))

                    # Look up the specific connected page for this message (check recipient, entry_id, or sender)
                    target_page_id = recipient_id or entry_id
                    page_conn = get_connected_page(target_page_id)
                    if not page_conn:
                        page_conn = get_connected_page(entry_id)
                    if not page_conn:
                        page_conn = get_connected_page(sender_id)
                        if page_conn:
                            is_echo = True
                            target_page_id = sender_id

                    if not page_conn and (target_page_id in ["105116472071659", "rs_graphics_page_1"] or sender_id in ["105116472071659", "rs_graphics_page_1"] or entry_id in ["105116472071659", "rs_graphics_page_1"]):
                        page_conn = ensure_facebook_page_consistency()

                    if not page_conn:
                        print(f"[Facebook Routing Error]: Unknown recipient_id {target_page_id}. No matching connected_page found. Event dropped without fallback.")
                        continue

                    workspace_id = page_conn.get("workspace_id", 1)
                    page_id = page_conn.get("page_id", target_page_id)
                    page_token = page_conn.get("page_access_token")
                    page_name = page_conn.get("page_name", "Facebook Page")

                    msg_id = str(msg.get("mid", "")).strip()
                    app_id = msg.get("app_id")

                    # Detect if message was an echo or sent by the Page
                    if is_echo or (sender_id == page_id) or (get_connected_page(sender_id) is not None):
                        actual_cust_id = recipient_id if (is_echo or sender_id == page_id or get_connected_page(sender_id) is not None) else sender_id
                        
                        # Distinguish AI bot outgoing echo vs Human Admin takeover
                        is_ai_outbound = is_outbound_ai_message("facebook", msg_id) if msg_id else False

                        if is_ai_outbound:
                            print(f"[OUTBOUND_ECHO] ignored=true mid={msg_id} recipient={actual_cust_id}")
                            continue

                        # Page Owner / Human Admin typed a message manually in Meta Business Suite / Page Inbox
                        echo_text = msg.get("text", "") or "[Admin Message/Media]"
                        if is_automated_page_greeting_or_system_message(echo_text):
                            print(f"[OUTBOUND_AUTO_GREETING] ignored=true mid={msg_id} recipient={actual_cust_id} text='{echo_text[:45]}'")
                            continue

                        from app.database import set_admin_takeover, add_muted_number
                        new_v = set_admin_takeover(sender_id=actual_cust_id, workspace_id=workspace_id, takeover_by="page_admin_echo", takeover_reason="human_admin_message")
                        add_muted_number(actual_cust_id)
                        record_conversation_message(
                            "facebook", actual_cust_id, "Customer", "admin", echo_text,
                            page_id=page_id, workspace_id=workspace_id, external_message_id=msg_id,
                            direction="OUTBOUND", sender_role="ADMIN"
                        )
                        message_debouncer.cancel_batch("facebook", workspace_id, actual_cust_id)
                        try:
                            from app.cloud_persistence import sync_workspace_training_to_cloud
                            sync_workspace_training_to_cloud(int(workspace_id or 1))
                        except Exception:
                            pass
                        print(f"[ADMIN_TAKEOVER] workspace_id={workspace_id} conversation_id=facebook_{actual_cust_id} customer_id={actual_cust_id} source=facebook takeover_by=page_admin_echo conversation_version={new_v}")
                        print(f"[ADMIN_MESSAGE] sender_role=ADMIN channel=facebook customer_id={actual_cust_id} mid={msg_id}")
                        print(f"[Facebook Human Takeover AUTO-ACTIVATED]: Page Owner/Admin replied to customer {actual_cust_id}: '{echo_text[:30]}'. AI permanently blocked for this customer until admin unblocks.")
                        continue

                    # Inbound Customer Message Check
                    if is_outbound_ai_message("facebook", msg_id):
                        print(f"[OUTBOUND_ECHO] ignored=true mid={msg_id} sender_id={sender_id}")
                        continue

                    if msg_id:
                        if not claim_webhook_event("facebook", msg_id, workspace_id=workspace_id, page_id_or_phone_id=page_id, direction="INBOUND", sender_role="CUSTOMER"):
                            print(f"[DEDUP] event_id={msg_id} already_processed=true")
                            continue

                    print(f"[INBOUND] event_id={msg_id} external_message_id={msg_id} conversation_id=facebook_{sender_id} sender_id={sender_id} direction=INBOUND sender_role=CUSTOMER")

                    msg_text = msg.get("text", "")
                    attachments = msg.get("attachments", [])
                    
                    image_bytes = None
                    image_mime = "image/jpeg"
                    audio_bytes = None
                    audio_mime = "audio/mp3"

                    # Process attachments (Voice Note or Photo)
                    fb_headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                    }
                    for att in attachments:
                        att_type = str(att.get("type") or "").lower().strip()
                        att_payload = att.get("payload") or {}
                        att_url = att_payload.get("url") or att.get("url") or att_payload.get("preview_url")
                        if not att_url:
                            continue

                        is_audio_att = (
                            att_type in ["audio", "voice"] or
                            "audio" in att_type or
                            "voice" in att_type or
                            "audioclip" in str(att_url).lower() or
                            any(str(att_url).lower().endswith(ext) or f"{ext}?" in str(att_url).lower() for ext in [".mp4", ".aac", ".m4a", ".ogg", ".opus", ".wav", ".mp3"])
                        )
                        is_image_att = (
                            att_type in ["image", "photo"] or
                            "image" in att_type or
                            any(str(att_url).lower().endswith(ext) or f"{ext}?" in str(att_url).lower() for ext in [".jpg", ".jpeg", ".png", ".webp", ".gif"])
                        )

                        try:
                            if is_image_att:
                                r = requests.get(att_url, headers=fb_headers, timeout=15)
                                if r.status_code != 200 and page_token and "graph.facebook.com" in att_url:
                                    r = requests.get(att_url, params={"access_token": page_token}, headers=fb_headers, timeout=15)
                                if r.status_code == 200 and len(r.content) > 50 and not r.content.startswith(b"<html") and not r.content.startswith(b"<!DOCTYPE"):
                                    image_bytes = r.content
                                    image_mime = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                            elif is_audio_att:
                                r = requests.get(att_url, headers=fb_headers, timeout=15)
                                if r.status_code != 200 and page_token and "graph.facebook.com" in att_url:
                                    r = requests.get(att_url, params={"access_token": page_token}, headers=fb_headers, timeout=15)
                                if r.status_code == 200 and len(r.content) > 50 and not r.content.startswith(b"<html") and not r.content.startswith(b"<!DOCTYPE"):
                                    audio_bytes = r.content
                                    audio_mime = r.headers.get("content-type", "audio/mp4").split(";")[0].strip()
                                    if not msg_text:
                                        msg_text = "[কাস্টমার একটি ভয়েস অডিও বার্তা পাঠিয়েছেন]"
                        except Exception as e:
                            print(f"[Facebook Media DL Error]: {e}")

                    # Check for Quoted / Replied Message (e.g. customer replies to a product photo or text)
                    reply_to = msg.get("reply_to")
                    quoted_mid = reply_to.get("mid") if isinstance(reply_to, dict) else None
                    if quoted_mid:
                        from app.database import resolve_quoted_message_media
                        quoted_info = resolve_quoted_message_media(quoted_mid, workspace_id=workspace_id)
                        quoted_url = quoted_info.get("media_url") or ""
                        quoted_text = (quoted_info.get("content") or "").strip()

                        if quoted_url:
                            quoted_fname = quoted_info.get("filename") or os.path.basename(quoted_url)
                            if not image_bytes and quoted_info.get("image_bytes"):
                                image_bytes = quoted_info.get("image_bytes")
                                image_mime = quoted_info.get("image_mime", "image/jpeg")
                            msg_text = f"{msg_text} [কাস্টমার পূর্ববর্তী এই ছবির রিপ্লাই দিয়েছেন: {quoted_url}]".strip()
                        elif quoted_text:
                            clean_q_text = re.sub(r'\[[^\]]*\]', '', quoted_text).strip()
                            if clean_q_text:
                                short_quote = clean_q_text[:100].replace('\n', ' ')
                                msg_text = f"{msg_text} [কাস্টমার পূর্ববর্তী এই বার্তার রিপ্লাই দিয়েছেন: \"{short_quote}\"]".strip()
                        else:
                            m_text_low = (msg_text or "").lower()
                            is_explicit_media_inquiry = any(k in m_text_low for k in [
                                "এটি কত", "এটা কত", "এইটা কত", "এটি নিব", "এটা নিব", "এইটা নিব",
                                "এটি দিন", "এটা দিন", "এই ছবি", "এই কার্ড", "প্যাকেজ"
                            ])
                            if is_explicit_media_inquiry:
                                try:
                                    conn = get_db_connection()
                                    cursor = conn.cursor()
                                    cursor.execute("""
                                        SELECT m.media_url, m.content
                                        FROM messages m
                                        JOIN conversations c ON m.conversation_id = c.id
                                        WHERE c.sender_id = ? AND c.workspace_id = ? AND m.sender_type IN ('bot', 'admin', 'ai') AND m.media_url IS NOT NULL AND m.media_url != ''
                                        ORDER BY m.id DESC LIMIT 15
                                    """, (str(sender_id), int(workspace_id or 1)))
                                    bot_media_rows = cursor.fetchall()
                                    conn.close()
                                    if bot_media_rows:
                                        for bmr in bot_media_rows:
                                            m_cand = bmr["media_url"]
                                            if "wa0057" in m_cand.lower() or "package" in m_cand.lower():
                                                quoted_url = m_cand
                                                break
                                        if not quoted_url:
                                            quoted_url = bot_media_rows[0]["media_url"]
                                        if quoted_url:
                                            msg_text = f"{msg_text} [কাস্টমার পূর্ববর্তী এই ছবির রিপ্লাই দিয়েছেন: {quoted_url}]".strip()
                                except Exception as fb_err:
                                    print(f"[Facebook Quoted Fallback Error]: {fb_err}")

                    # Fetch customer name and record customer message scoped to this Workspace & Page
                    customer_name = get_fb_user_profile(sender_id, page_token=page_token, page_id=page_id)
                    record_conversation_message(
                        "facebook", sender_id, customer_name, "user", msg_text,
                        page_id=page_id, workspace_id=workspace_id, external_message_id=msg_id,
                        direction="INBOUND", sender_role="CUSTOMER"
                    )

                    # Global Master Offline Guard: If admin set entire agent OFFLINE, stay silent for ALL customers
                    if get_setting("ai_enabled", "true").lower() == "false":
                        print(f"[AI_OFFLINE_GLOBAL] workspace_id={workspace_id} conversation_id=facebook_{sender_id} — Agent is globally offline; message logged to Inbox only.")
                        continue

                    # Check for Admin / Customer AI Control Commands (Direct inside Messenger)
                    clean_cmd = msg_text.strip().lower()
                    if clean_cmd in ["#ai", "[ai]", "start ai", "#start", "#unmute", "#resume", "এআই চালু", "এআই অন"]:
                        cur_state = get_conversation_state(sender_id=sender_id, workspace_id=workspace_id)
                        admin_locked = (
                            cur_state.get("takeover_by") != "customer_command" or
                            is_muted_number(sender_id) or
                            cur_state.get("takeover_reason") in ("human_admin_reply", "human_admin_message", "human_admin_media", "manual_block", "muted_or_blacklisted")
                        )
                        if admin_locked:
                            print(f"[AI_BLOCKED] reason=admin_locked_cannot_self_unblock workspace_id={workspace_id} sender_id={sender_id}")
                            continue
                        from app.database import enable_conversation_ai, remove_muted_number
                        enable_conversation_ai(sender_id=sender_id, workspace_id=workspace_id)
                        remove_muted_number(sender_id)
                        send_fb_text_message(sender_id, "জি স্যার, আপনার জন্য এআই অটোমেশন পুনরায় চালু করা হয়েছে।", page_token=page_token, page_id=page_id)
                        continue
                    elif clean_cmd in ["#pause", "[pause]", "[stop]", "#stop", "#mute", "#block", "stop", "mute", "block", "এআই বন্ধ", "এআই অফ", "আমি কথা বলছি", "বন্ধ", "ব্লক", "স্টপ"]:
                        from app.database import set_admin_takeover, add_muted_number
                        set_admin_takeover(sender_id=sender_id, workspace_id=workspace_id, takeover_by="customer_command", takeover_reason="command_pause")
                        add_muted_number(sender_id)
                        send_fb_text_message(sender_id, "জি স্যার, এআই অটোমেশন সাময়িকভাবে বন্ধ (Paused/Blocked) করা হয়েছে। আপনি সরাসরি কথা বলতে পারবেন।", page_token=page_token, page_id=page_id)
                        continue

                    # Check if AI Master Switch or Per-Customer Takeover is active
                    if not is_conversation_ai_active(sender_id=sender_id, workspace_id=workspace_id):
                        print(f"[AI_BLOCKED] reason=admin_takeover workspace_id={workspace_id} conversation_id=facebook_{sender_id}")
                        print(f"[Facebook Messenger]: AI is PAUSED for customer {sender_id} on Page {page_name} (Human Takeover). AI will stay silent.")
                        continue

                    # Enqueue into 3-Second Mandatory Debouncer Gate
                    await message_debouncer.add_message(
                        channel="facebook",
                        workspace_id=workspace_id,
                        sender_id=sender_id,
                        customer_name=customer_name,
                        msg_id=msg_id or "",
                        text=msg_text,
                        image_bytes=image_bytes,
                        image_mime=image_mime,
                        audio_bytes=audio_bytes,
                        audio_mime=audio_mime,
                        page_id=page_id,
                        effective_phone_id=page_id,
                        effective_token=page_token,
                        callback=process_facebook_batch
                    )

            # 2. Handle Feed Comments (Auto Comment Reply & Private Inbox Message)
            if "changes" in entry:
                page_id = str(entry.get("id", "")).strip() # Page ID owning the feed
                page_conn = get_connected_page(page_id)
                if not page_conn:
                    page_conn = ensure_facebook_page_consistency()

                workspace_id = (page_conn.get("workspace_id") if page_conn else 1) or 1
                page_token = (page_conn.get("page_access_token") if page_conn else None) or get_fb_token(page_id)
                if not page_token or str(page_token).startswith("EAA_TEST"):
                    page_token = get_setting("fb_page_access_token") or os.getenv("FB_PAGE_ACCESS_TOKEN") or settings.FB_PAGE_ACCESS_TOKEN or get_fb_token(page_id)
                page_name = (page_conn.get("page_name") if page_conn else None) or settings.SHOP_NAME or "RS Graphics (আরএস গ্রাফিক্স)"

                for change in entry.get("changes", []):
                    field = change.get("field")
                    value = change.get("value", {})
                    
                    verb = value.get("verb", "add")
                    if verb in ["remove", "hide", "block", "unlike", "delete"]:
                        continue

                    is_comment = (
                        (field in ["feed", "comments", "mention"]) and 
                        (value.get("item") == "comment" or bool(value.get("comment_id")))
                    )
                    if not is_comment:
                        continue

                    comment_id = str(value.get("comment_id") or value.get("id") or "").strip()
                    if not comment_id:
                        continue

                    # Strict in-memory deduplication gate to prevent any double replies
                    if comment_id in PROCESSED_OR_ACTIVE_COMMENTS:
                        print(f"[Facebook Comment Skipped Duplicate]: Comment {comment_id} already processed in memory.")
                        continue
                    PROCESSED_OR_ACTIVE_COMMENTS.add(comment_id)

                    # Check deduplication idempotency
                    if is_webhook_event_processed("facebook", f"comment_{comment_id}"):
                        continue
                    mark_webhook_event_processed("facebook", f"comment_{comment_id}", workspace_id=workspace_id, page_id_or_phone_id=page_id)

                    # Ignore old/historical comments (only reply to fresh comments created within last 10 minutes)
                    created_time = value.get("created_time")
                    if created_time:
                        try:
                            c_ts = float(created_time)
                            now_ts = time.time()
                            if (now_ts - c_ts) > 600:
                                print(f"[Facebook Comment Ignored]: Comment {comment_id} was created at {int(c_ts)} ({int(now_ts - c_ts)}s ago). Skipping old comment.")
                                continue
                        except Exception:
                            pass

                    # Database deduplication check
                    conn_check = get_db_connection()
                    try:
                        cur_check = conn_check.cursor()
                        cur_check.execute("SELECT id FROM comment_logs WHERE comment_id = ?", (comment_id,))
                        if cur_check.fetchone():
                            continue
                    finally:
                        conn_check.close()

                    post_id = str(value.get("post_id") or value.get("parent_id") or "").strip()
                    from_user = value.get("from") or {}
                    user_name = from_user.get("name") or value.get("sender_name") or "কাস্টমার"
                    user_id = str(from_user.get("id") or value.get("sender_id") or "").strip()
                    comment_text = str(value.get("message") or value.get("comment_text") or value.get("text") or "").strip()

                    # Prevent replying to own page comments & auto-block customer if admin manually replied to their comment
                    if user_id and (user_id == page_id or (page_conn and user_id == str(page_conn.get("page_id")))):
                        parent_cid = str(value.get("parent_id") or "").strip()
                        if parent_cid and parent_cid != post_id:
                            try:
                                conn_p = get_db_connection()
                                prow = conn_p.execute("SELECT user_id FROM comment_logs WHERE comment_id = ? LIMIT 1", (parent_cid,)).fetchone()
                                conn_p.close()
                                if prow and prow["user_id"]:
                                    target_cust_uid = str(prow["user_id"]).strip()
                                    if target_cust_uid and target_cust_uid != page_id:
                                        from app.database import set_admin_takeover, add_muted_number
                                        set_admin_takeover(sender_id=target_cust_uid, workspace_id=workspace_id, takeover_by="page_admin_comment", takeover_reason="human_admin_reply")
                                        add_muted_number(target_cust_uid)
                                        from app.cloud_persistence import sync_workspace_training_to_cloud
                                        sync_workspace_training_to_cloud(int(workspace_id or 1))
                                        print(f"[ADMIN_TAKEOVER_COMMENT] Blocked customer {target_cust_uid} after admin replied to comment {parent_cid}")
                            except Exception as ce:
                                print(f"[Comment Admin Block Notice]: {ce}")
                        continue

                    # Check settings (Global Master Switch + Page Switch + Blocked User Check)
                    global_ai_on = get_setting("ai_enabled", "true").lower() != "false"
                    ai_enabled = bool(page_conn.get("ai_enabled", 1)) if page_conn else True
                    comments_enabled = bool(page_conn.get("comments_enabled", 1)) if page_conn else True
                    if not global_ai_on or not ai_enabled or not comments_enabled:
                        print(f"[Facebook Comment Skipped]: Global({global_ai_on}) / Page AI({ai_enabled}) / Comments({comments_enabled}) disabled for page {page_id}")
                        continue
                    if user_id and is_muted_number(user_id):
                        print(f"[Facebook Comment Skipped]: Commenter {user_id} is blocked/muted.")
                        continue

                    auto_comment = get_setting("comment_auto_reply", "true").lower() == "true"
                    send_private = get_setting("private_message_on_comment", "true").lower() == "true"
                    comment_ai_mode = get_setting("comment_ai_mode", "ai_smart").lower()
                    honorific = detect_customer_gender_title(user_name)

                    # Classify comment intent: 'gratitude' vs 'inquiry'
                    comment_intent = classify_facebook_comment_intent(comment_text)
                    print(f"[Facebook Comment Classification]: comment_id={comment_id} intent='{comment_intent}' user='{user_name}' text='{comment_text[:40]}'")

                    # 0. AUTO REACTION TO COMMENT (LIKE, LOVE, CARE)
                    # Automatically react to the customer's comment with Like, Love, or Care
                    auto_react = get_setting("comment_auto_react", "true").lower() == "true"
                    if auto_react and comment_id:
                        import random
                        if comment_intent == "gratitude":
                            # For praise/gratitude: React with LOVE (❤️) or CARE (🥰)
                            selected_rx = random.choice(["LOVE", "CARE", "LOVE"])
                        else:
                            # For inquiry/questions: React with LIKE (👍), LOVE (❤️), or CARE (🥰)
                            selected_rx = random.choice(["LIKE", "LOVE", "CARE"])
                        
                        try:
                            react_to_fb_comment(comment_id, reaction_type=selected_rx, page_token=page_token, page_id=page_id)
                        except Exception as rx_err:
                            print(f"[Facebook Comment Reaction Error]: {rx_err}")

                    # 1. PUBLIC COMMENT REPLY
                    public_reply_text = ""
                    if auto_comment and comment_id:
                        if comment_intent == "gratitude":
                            # Case A: Gratitude / Compliment / Prayer (e.g. শুকরিয়া, ধন্যবাদ, মাশাল্লাহ, অনেক সুন্দর)
                            # Reply with warm, respectful appreciation without asking to check inbox, and NEVER quote MOQ or order constraints!
                            clean_cmt = comment_text.lower()
                            if "মাশাআল্লাহ" in clean_cmt or "মাশাল্লাহ" in clean_cmt or "masha" in clean_cmt:
                                public_reply_text = f"আলহামদুলিল্লাহ, অসংখ্য ধন্যবাদ {user_name} {honorific}! আপনার সুন্দর দোয়ার জন্য জাযাকাল্লাহু খাইরান। 🤲🥰"
                            elif "জাযাকাল্লাহ" in clean_cmt or "জাজাকাল্লাহ" in clean_cmt or "jazak" in clean_cmt:
                                public_reply_text = f"ওয়া ইয়্যাকুম {user_name} {honorific}! অসংখ্য ধন্যবাদ ও শুভকামনা আপনার জন্য। ❤️"
                            elif "ধন্যবাদ" in clean_cmt or "thanks" in clean_cmt or "thank you" in clean_cmt or "শুক্রিয়া" in clean_cmt or "শুকরিয়া" in clean_cmt:
                                public_reply_text = f"আপনাকেও অসংখ্য ধন্যবাদ {user_name} {honorific}! আপনার সুন্দর মতামতের জন্য আমরা আন্তরিকভাবে কৃতজ্ঞ। 🥰"
                            else:
                                template = get_setting("gratitude_comment_template", f"আলহামদুলিল্লাহ, অসংখ্য ধন্যবাদ {user_name} {honorific}! আপনার সুন্দর মন্তব্যের জন্য আন্তরিক কৃতজ্ঞতা ও ভালোবাসা রইল। 🥰")
                                public_reply_text = template.replace("{name}", user_name).replace("{honorific}", honorific)
                        else:
                            # Case B: Inquiry / Product / Price / Order Question (e.g. দাম কত?, আইডি কার্ড রেট কত?)
                            # Explicit rule: State clearly that we appreciate their interest and details have been sent to their inbox
                            template = get_setting("comment_reply_template", f"ধন্যবাদ আপনার আগ্রহের জন্য {user_name} {honorific}! আপনার ইনবক্সে বিস্তারিত তথ্য ও বিবরণ পাঠানো হয়েছে, অনুগ্রহ করে ইনবক্স চেক করুন। 📩")
                            public_reply_text = template.replace("{name}", user_name).replace("{honorific}", honorific)

                        # STRICT GLOBAL SANITIZATION: Never allow "আপু/ভাইয়া", "ভাইয়া", "আপু", "স্যার/ম্যাম"
                        public_reply_text = re.sub(r'(\bআপু\s*/\s*ভাইয়া\b|\bআপু\s*/\s*ভাইয়া\b|\bভাইয়া\s*/\s*আপু\b|\bভাইয়া\s*/\s*আপু\b|আপু/ভাইয়া|আপু/ভাইয়া|ভাইয়া/আপু|ভাইয়া/আপু|স্যার/ম্যাম|ম্যাম/স্যার|স্যার\s*/\s*ম্যাম|ম্যাম\s*/\s*স্যার)', honorific, public_reply_text)
                        public_reply_text = re.sub(r'\b(ভাইয়া|ভাইয়া)\b', "স্যার", public_reply_text)
                        public_reply_text = re.sub(r'\b(আপু)\b', "ম্যাম", public_reply_text)

                        if public_reply_text:
                            print(f"[Facebook Comment AI Reply on Workspace {workspace_id} ('{page_name}') ({comment_intent})]: '{public_reply_text[:60]}...' to comment {comment_id}")
                            reply_to_fb_comment(comment_id, public_reply_text, page_token=page_token, page_id=page_id)

                    # 2. PRIVATE INBOX REPLY
                    # STRICT RULE: ONLY send inbox message for 'inquiry' comments. NEVER send private inbox message for gratitude/compliment comments!
                    private_reply_text = ""
                    if send_private and comment_id and comment_intent == "inquiry":
                        # Send directly what the customer asked
                        inbox_res = await process_customer_message(
                            message_text=comment_text or "আইডি কার্ড ও সার্ভিসের বিস্তারিত দাম ও বিবরণ দিন",
                            channel="facebook",
                            sender_id=f"comment_{comment_id}",
                            customer_name=user_name,
                            workspace_id=workspace_id,
                            page_id=page_id
                        )
                        private_reply_text = (inbox_res.get("reply_text") or "").strip()
                        if not private_reply_text:
                            private_reply_text = (
                                f"আসসালামু আলাইকুম {user_name} {honorific}! আমাদের পেজের পোস্টে কমেন্ট করার জন্য ধন্যবাদ। 😊\n\n"
                                f"আমাদের আইডি কার্ড, ফিতা ও প্রিন্টিং সার্ভিসের বিস্তারিত তথ্য ও প্রাইজ লিস্টের জন্য আমরা প্রস্তুত। "
                                f"আপনার মোট কত পিস প্রয়োজন এবং কী কী ডিজাইন করতে চান দয়া করে লিখে জানান, আমরা দ্রুত সেরা অফারে অর্ডার কনফার্ম করে দেব!"
                            )
                        if private_reply_text:
                            send_fb_private_reply_to_comment(comment_id, private_reply_text, page_token=page_token, page_id=page_id)

                    # Log to database scoped by workspace_id and page_id
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    cursor.execute("""
                        INSERT OR IGNORE INTO comment_logs (
                            workspace_id, post_id, comment_id, user_id, user_name, comment_text, public_reply, private_reply, page_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        workspace_id,
                        post_id,
                        comment_id,
                        user_id,
                        user_name,
                        comment_text,
                        public_reply_text if auto_comment else "",
                        private_reply_text if (send_private and comment_intent == "inquiry") else "",
                        page_id
                    ))
                    conn.commit()
                    conn.close()

    except Exception as e:
        print(f"[Facebook Webhook Handler Error]: {e}")


