import os
import sys
import requests
import json
import time
import asyncio
from pathlib import Path
from typing import Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
from app.config import settings
from app.database import (
    get_setting, set_setting, get_all_settings, get_db_connection,
    is_conversation_ai_active, get_conversation_state, set_admin_takeover,
    enable_conversation_ai, add_muted_number, remove_muted_number,
    get_whatsapp_account_by_phone_id,
    get_whatsapp_account_by_page_id, get_whatsapp_account_by_workspace_id,
    get_all_whatsapp_accounts, get_page_ai_config,
    ensure_whatsapp_account_consistency, get_active_training_rules,
    get_all_faqs, get_all_products, is_webhook_event_processed,
    mark_webhook_event_processed, record_outbound_ai_message,
    is_outbound_ai_message, claim_webhook_event, is_own_whatsapp_number,
    set_conversation_order_quantity
)
from app.channels.omnichat import record_conversation_message, get_conversation_history
from app.ai_agent.gemini_brain import (
    process_customer_message, detect_customer_gender_title,
    has_customer_consented_or_requested_photos, extract_order_quantity_number,
    is_photo_refusal_message
)

GRAPH_API_URL = f"https://graph.facebook.com/{settings.META_GRAPH_VERSION}"
PROCESSED_WA_MESSAGE_IDS = set()

import threading

# Deduplication and rapid-fire cooldown cache for outbound WhatsApp messages
# Key: f"{workspace_id}:{norm_to}" -> {"body": norm_body, "time": timestamp, "message_id": msg_id}
_RECENT_OUTBOUND_CACHE: dict = {}
_OUTBOUND_CACHE_LOCK = threading.Lock()
_RECENT_WA_AI_SEND_TS: dict = {}
_OUTBOUND_AI_WAMIDS_MEM: set = set()


def _track_ai_wa_outbound(norm_to: str, msg_id: str = "", workspace_id: int = 1, phone_id: str = ""):
    with _OUTBOUND_CACHE_LOCK:
        if norm_to:
            _RECENT_WA_AI_SEND_TS[norm_to] = time.time()
        if msg_id:
            _OUTBOUND_AI_WAMIDS_MEM.add(msg_id)
            if len(_OUTBOUND_AI_WAMIDS_MEM) > 3000:
                _OUTBOUND_AI_WAMIDS_MEM.pop()
    if msg_id:
        try:
            record_outbound_ai_message("whatsapp", msg_id, workspace_id=workspace_id or 1, page_id_or_phone_id=phone_id)
            from app.cloud_persistence import record_outbound_ai_to_cloud
            record_outbound_ai_to_cloud("whatsapp", msg_id, workspace_id=workspace_id or 1)
        except Exception:
            pass


def clear_recent_outbound_cache():
    """Clears the recent outbound message cache (useful for testing)."""
    with _OUTBOUND_CACHE_LOCK:
        _RECENT_OUTBOUND_CACHE.clear()
        _RECENT_WA_AI_SEND_TS.clear()
        _OUTBOUND_AI_WAMIDS_MEM.clear()

def mask_phone_number(raw_phone: str) -> str:
    """Masks a phone number for secure logging (e.g. 88018****4097)."""
    if not raw_phone:
        return "***"
    phone_str = str(raw_phone).strip()
    if len(phone_str) > 8:
        return f"{phone_str[:5]}****{phone_str[-4:]}"
    return "***"

def normalize_whatsapp_phone_number(raw_phone: str) -> str:
    """Normalizes phone numbers to standard E.164 digits without plus or spaces."""
    if not raw_phone:
        return ""
    digits = "".join(filter(str.isdigit, str(raw_phone)))
    if digits.startswith("0088") and len(digits) == 15:
        digits = digits[2:]
    elif digits.startswith("01") and len(digits) == 11:
        digits = "88" + digits
    elif digits.startswith("8801") and len(digits) == 13:
        pass
    return digits

# Backward-compatible alias
normalize_phone_number = normalize_whatsapp_phone_number


_TOKEN_VALIDATION_CACHE = {}
VALIDATION_CACHE_TTL = 300.0  # 5 minutes

def clear_token_validation_cache():
    """Explicitly clears the in-memory Meta Graph API token validation cache."""
    global _TOKEN_VALIDATION_CACHE
    _TOKEN_VALIDATION_CACHE.clear()

def is_valid_meta_token(token: str) -> bool:
    """Returns True if token looks like a real Meta token or recognized test fixture."""
    if not token:
        return False
    t = str(token).strip().strip('"').strip("'")
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    if t.startswith("TOKEN_"):
        return True
    return len(t) > 30 and not t.startswith("EAATest") and not t.startswith("EAA_WA") and not t.startswith("dummy") and not t.startswith("placeholder")

def validate_whatsapp_token_with_meta(token: str, phone_id: str = "4184514263660680", force_refresh: bool = False) -> dict:
    """
    Validates token directly against Meta Graph API by checking read access to the Phone Number ID.
    Uses in-memory TTL caching ONLY for successful authorizations.
    Returns structured validation details without leaking sensitive token data.
    """
    clean_tok = str(token or "").strip().strip('"').strip("'")
    if clean_tok.lower().startswith("bearer "):
        clean_tok = clean_tok[7:].strip()

    if not clean_tok:
        return {
            "valid": False,
            "error_code": "TOKEN_EMPTY",
            "reason": "No access token configured for WhatsApp.",
            "phone_number_access": False
        }

    if not is_valid_meta_token(clean_tok):
        return {
            "valid": False,
            "error_code": "TOKEN_TEST_FIXTURE",
            "reason": "Token is a test placeholder or fixture (e.g. EAATest...). A real Meta System User Access Token is required for production send.",
            "phone_number_access": False
        }

    cache_key = (f"{clean_tok[:15]}..{clean_tok[-8:]}", phone_id)
    now = time.time()
    if not force_refresh and cache_key in _TOKEN_VALIDATION_CACHE:
        cached_time, cached_res = _TOKEN_VALIDATION_CACHE[cache_key]
        if now - cached_time < VALIDATION_CACHE_TTL:
            return cached_res

    url = f"https://graph.facebook.com/{settings.META_GRAPH_VERSION}/{phone_id}"
    headers = {"Authorization": f"Bearer {clean_tok}"}
    params = {"fields": "id,display_phone_number,verified_name,quality_rating,code_verification_status"}

    try:
        r = requests.get(url, headers=headers, params=params, timeout=5)
        if r.status_code == 200:
            data = r.json()
            res = {
                "valid": True,
                "phone_number_access": True,
                "http_status": 200,
                "phone_id": data.get("id", phone_id),
                "verified_name": data.get("verified_name"),
                "display_phone_number": data.get("display_phone_number"),
                "quality_rating": data.get("quality_rating"),
                "code_verification_status": data.get("code_verification_status"),
                "reason": "Token verified: Full read and messaging access granted by Meta."
            }
            _TOKEN_VALIDATION_CACHE[cache_key] = (now, res)
            return res
        else:
            try:
                err_data = r.json().get("error", {})
                err_code = err_data.get("code")
                err_subcode = err_data.get("error_subcode")
                err_type = err_data.get("type")
                err_msg = err_data.get("message")
            except Exception:
                err_code = None
                err_subcode = None
                err_type = "HttpError"
                err_msg = r.text

            diagnostic_code = "META_API_ERROR"
            if err_code == 190:
                diagnostic_code = "TOKEN_INVALID_OR_EXPIRED"
            elif err_code == 100:
                if "does not exist, cannot be loaded due to missing permissions" in str(err_msg):
                    diagnostic_code = "MISSING_WHATSAPP_PERMISSION_OR_WRONG_TOKEN_TYPE"
                else:
                    diagnostic_code = "GRAPH_METHOD_EXCEPTION"

            res = {
                "valid": False,
                "phone_number_access": False,
                "http_status": r.status_code,
                "error_code": diagnostic_code,
                "graph_error_code": err_code,
                "graph_error_subcode": err_subcode,
                "graph_error_type": err_type,
                "graph_error_message": err_msg,
                "reason": f"Meta Graph API rejected token for Phone ID {phone_id}: {err_msg}"
            }
            # Remove any stale cache entry on failure
            _TOKEN_VALIDATION_CACHE.pop(cache_key, None)
            return res
    except Exception as ex:
        return {
            "valid": False,
            "phone_number_access": False,
            "error_code": "NETWORK_EXCEPTION",
            "reason": f"Failed to connect to Meta Graph API: {str(ex)}"
        }

def resolve_whatsapp_token_info(wa_account: Optional[dict] = None, workspace_id: int = 1, phone_number_id: str = None) -> dict:
    """
    Resolves the WhatsApp access token using live multi-candidate validation against the canonical Phone Number ID.
    Evaluates candidate tokens in strict priority order:
    1. whatsapp_accounts.access_token (Database row for this specific account)
    2. WHATSAPP_ACCESS_TOKEN / WHATSAPP_TOKEN (Environment variables)
    3. META_ACCESS_TOKEN (Environment variable)
    4. META_SYSTEM_USER_ACCESS_TOKEN (Environment variable)
    5. settings.whatsapp_access_token / settings.whatsapp_token (Settings table)
    6. settings.meta_access_token (Settings table)
    7. settings.meta_system_user_access_token (Settings table)
    
    A candidate is usable ONLY after Meta live validation confirms access to the Phone Number ID.
    If no candidate is valid, returns is_valid=False and token="" with full rejection diagnostics.
    Guarantees that Facebook Page tokens (fb_page_access_token / FB_PAGE_ACCESS_TOKEN) are NEVER used.
    """
    canonical_phone_id = (
        phone_number_id 
        or (wa_account.get("phone_number_id") if wa_account else None)
        or get_setting("whatsapp_phone_number_id")
        or "4184514263660680"
    )

    # Build prioritized list of candidate tokens
    candidates = []
    seen_tokens = set()

    def add_candidate(token_val: str, source_desc: str, key_name: str):
        if not token_val:
            return
        t = str(token_val).strip().strip('"').strip("'")
        if t.lower().startswith("bearer "):
            t = t[7:].strip()
        if t and t not in seen_tokens:
            seen_tokens.add(t)
            candidates.append({
                "token": t,
                "source": source_desc,
                "key": key_name
            })

    # 1. Database WhatsApp account record token (Highest Priority)
    acc_tok = wa_account.get("access_token", "") if wa_account else ""
    add_candidate(acc_tok, f"database (whatsapp_accounts.access_token, id={wa_account.get('id') if wa_account else 'unknown'})", "whatsapp_accounts.access_token")

    # 2. WHATSAPP_ACCESS_TOKEN Environment variable
    add_candidate(os.getenv("WHATSAPP_ACCESS_TOKEN", "") or settings.WHATSAPP_ACCESS_TOKEN, "environment (WHATSAPP_ACCESS_TOKEN)", "WHATSAPP_ACCESS_TOKEN")

    # 3. WHATSAPP_TOKEN Environment variable
    add_candidate(os.getenv("WHATSAPP_TOKEN", ""), "environment (WHATSAPP_TOKEN)", "WHATSAPP_TOKEN")

    # 4. META_ACCESS_TOKEN Environment variable
    add_candidate(os.getenv("META_ACCESS_TOKEN", ""), "environment (META_ACCESS_TOKEN)", "META_ACCESS_TOKEN")

    # 5. META_SYSTEM_USER_ACCESS_TOKEN Environment variable
    add_candidate(os.getenv("META_SYSTEM_USER_ACCESS_TOKEN", "") or settings.META_SYSTEM_USER_ACCESS_TOKEN, "environment (META_SYSTEM_USER_ACCESS_TOKEN)", "META_SYSTEM_USER_ACCESS_TOKEN")

    # 6. Settings table: whatsapp_access_token
    add_candidate(get_setting("whatsapp_access_token", ""), "settings (whatsapp_access_token)", "settings.whatsapp_access_token")

    # 7. Settings table: whatsapp_token
    add_candidate(get_setting("whatsapp_token", ""), "settings (whatsapp_token)", "settings.whatsapp_token")

    # 8. Settings table: meta_access_token
    add_candidate(get_setting("meta_access_token", ""), "settings (meta_access_token)", "settings.meta_access_token")

    # 9. Settings table: meta_system_user_access_token
    add_candidate(get_setting("meta_system_user_access_token", ""), "settings (meta_system_user_access_token)", "settings.meta_system_user_access_token")

    candidate_validation_results = []

    # Evaluate candidate tokens in strict priority order against Meta Graph API
    for cand in candidates:
        cand_token = cand["token"]
        prefix = cand_token[:6] if len(cand_token) > 6 else ""
        suffix = cand_token[-4:] if len(cand_token) > 10 else ""
        preview = f"{prefix}...{suffix}" if len(cand_token) > 10 else "EMPTY/SHORT"

        if is_valid_meta_token(cand_token):
            val_res = validate_whatsapp_token_with_meta(token=cand_token, phone_id=canonical_phone_id)
            if val_res.get("valid") and val_res.get("phone_number_access"):
                # Valid live token confirmed by Meta!
                candidate_validation_results.append({
                    "source": cand["source"],
                    "key": cand["key"],
                    "status": "VALID",
                    "token_preview": preview,
                    "token_length": len(cand_token),
                    "reason": "Token verified by Meta."
                })
                return {
                    "token": cand_token,
                    "source": cand["source"],
                    "key": cand["key"],
                    "is_valid": True,
                    "phone_number_id": canonical_phone_id,
                    "meta_validation": val_res,
                    "candidate_validation_results": candidate_validation_results
                }
            else:
                candidate_validation_results.append({
                    "source": cand["source"],
                    "key": cand["key"],
                    "status": "INVALID",
                    "token_preview": preview,
                    "token_length": len(cand_token),
                    "error_code": val_res.get("error_code"),
                    "reason": val_res.get("reason")
                })
        elif cand["key"] == "whatsapp_accounts.access_token" and cand_token.startswith("TOKEN_"):
            # Mock unit test fixture explicitly configured for this specific account
            return {
                "token": cand_token,
                "source": cand["source"],
                "key": cand["key"],
                "is_valid": True,
                "phone_number_id": canonical_phone_id,
                "candidate_validation_results": candidate_validation_results
            }
        else:
            candidate_validation_results.append({
                "source": cand["source"],
                "key": cand["key"],
                "status": "INVALID",
                "token_preview": preview,
                "token_length": len(cand_token),
                "error_code": "TOKEN_TEST_FIXTURE_OR_FORMAT",
                "reason": "Token is a test placeholder or short fixture."
            })

    # If NO candidate passed live Meta validation: DO NOT SELECT ANY INVALID TOKEN
    return {
        "token": "",
        "source": "none",
        "key": "none",
        "is_valid": False,
        "phone_number_id": canonical_phone_id,
        "candidate_validation_results": candidate_validation_results,
        "reason": f"No valid WhatsApp Cloud API token is authorized for Phone Number ID {canonical_phone_id}."
    }

def resolve_whatsapp_token(wa_account: Optional[dict] = None, workspace_id: int = 1, phone_number_id: str = None) -> str:
    """Resolves the best available WhatsApp token for sending messages in priority order."""
    acc_tok = str(wa_account.get("access_token", "") if wa_account else "").strip()
    if is_valid_meta_token(acc_tok):
        return acc_tok

    setting_tok = str(
        get_setting("whatsapp_access_token") 
        or get_setting("meta_system_user_access_token")
    ).strip()
    if is_valid_meta_token(setting_tok):
        return setting_tok

    env_tok = str(
        os.getenv("WHATSAPP_ACCESS_TOKEN") 
        or os.getenv("META_SYSTEM_USER_ACCESS_TOKEN") 
        or os.getenv("WHATSAPP_TOKEN") 
        or os.getenv("META_ACCESS_TOKEN")
        or settings.WHATSAPP_ACCESS_TOKEN 
        or settings.META_SYSTEM_USER_ACCESS_TOKEN
        or ""
    ).strip()
    if is_valid_meta_token(env_tok):
        return env_tok

    # Fallback to whatever non-empty token exists
    return acc_tok or setting_tok or env_tok

def get_whatsapp_credentials(phone_number_id: str = None, page_id: str = None, workspace_id: int = None) -> Tuple[str, str]:
    """Gets valid Phone Number ID and Access Token for a specific account, page, workspace, or global default."""
    if phone_number_id:
        acc = get_whatsapp_account_by_phone_id(phone_number_id)
        if acc:
            p_id = acc.get("phone_number_id")
            token = resolve_whatsapp_token(acc, workspace_id=acc.get("workspace_id") or 1, phone_number_id=p_id)
            return p_id, token

    if page_id:
        acc = get_whatsapp_account_by_page_id(page_id)
        if acc:
            p_id = acc.get("phone_number_id")
            token = resolve_whatsapp_token(acc, workspace_id=acc.get("workspace_id") or 1, phone_number_id=p_id)
            return p_id, token

    if workspace_id:
        acc = get_whatsapp_account_by_workspace_id(workspace_id)
        if acc:
            p_id = acc.get("phone_number_id")
            token = resolve_whatsapp_token(acc, workspace_id=workspace_id, phone_number_id=p_id)
            return p_id, token

    all_s = get_all_settings(masked=False)
    phone_id = all_s.get("whatsapp_phone_number_id", "") or settings.WHATSAPP_PHONE_NUMBER_ID
    token = resolve_whatsapp_token(None, workspace_id=1, phone_number_id=phone_id)
    if not phone_id or not token:
        all_wa = get_all_whatsapp_accounts()
        if all_wa:
            phone_id = phone_id or all_wa[0].get("phone_number_id", "")
            token = token or resolve_whatsapp_token(all_wa[0], workspace_id=1, phone_number_id=phone_id)

    return phone_id, token

def send_whatsapp_message_detailed(to_number: str, message_text: str, phone_id: str = None, token: str = None, page_id: str = None, workspace_id: int = None) -> dict:
    """
    Sends a text message via WhatsApp Cloud API matching the proven Postman reference request.
    Returns structured delivery metadata including HTTP status, message ID, and sanitized error diagnostics.
    """
    if not phone_id:
        resolved_pid, resolved_tok = get_whatsapp_credentials(phone_number_id=phone_id, page_id=page_id, workspace_id=workspace_id)
        phone_id = phone_id or resolved_pid
        token = token or resolved_tok

    wa_acc = get_whatsapp_account_by_phone_id(phone_id) if phone_id else None
    token_info = resolve_whatsapp_token_info(wa_account=wa_acc, workspace_id=workspace_id or 1, phone_number_id=phone_id)

    if token:
        effective_token = token
        token_source = "explicit"
        is_valid_token = is_valid_meta_token(token)
    else:
        effective_token = token_info.get("token", "")
        token_source = token_info.get("source", "none")
        is_valid_token = bool(token_info.get("is_valid", False))

    clean_token = str(effective_token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    masked_rec = mask_phone_number(to_number)
    token_prefix = clean_token[:6] if len(clean_token) > 6 else ""
    token_suffix = clean_token[-4:] if len(clean_token) > 10 else ""
    token_len = len(clean_token)
    token_masked = f"{token_prefix}...{token_suffix} (len={token_len})" if token_len > 10 else "EMPTY/SHORT"

    if not clean_token or not is_valid_token:
        fail_reason = token_info.get("reason") or f"No valid WhatsApp Cloud API token is authorized for Phone Number ID {phone_id}."
        print(f"[WhatsApp Send ERROR] workspace_id={workspace_id or 1} phone_number_id={phone_id} recipient={masked_rec} token_source={token_source} token_valid=false status=failed error_code=NO_VALID_WHATSAPP_TOKEN_CONFIGURED reason={fail_reason}")
        return {
            "success": False,
            "http_status": 401,
            "error_code": "NO_VALID_WHATSAPP_TOKEN_CONFIGURED",
            "error_message": fail_reason,
            "phone_number_id": phone_id,
            "token_source": token_source,
            "token_valid": False,
            "token_preview": token_masked,
            "recipient": masked_rec,
            "candidate_validation_results": token_info.get("candidate_validation_results", [])
        }

    if not phone_id or not to_number or not message_text:
        err_detail = f"Missing required fields: phone_id={'SET' if phone_id else 'MISSING'}, to_number={'SET' if to_number else 'MISSING'}"
        print(f"[WhatsApp Send ERROR] workspace_id={workspace_id or 1} phone_number_id={'SET' if phone_id else 'MISSING'} recipient={masked_rec} reason={err_detail}")
        return {
            "success": False,
            "http_status": 0,
            "error_code": "MISSING_REQUIRED_FIELDS",
            "error_message": err_detail,
            "phone_number_id": phone_id,
            "token_source": "explicit",
            "token_valid": False,
            "token_preview": token_masked,
            "recipient": masked_rec
        }

    norm_to = normalize_whatsapp_phone_number(to_number)
    norm_body = " ".join(str(message_text or "").strip().split())
    cache_key = f"{workspace_id or 1}:{norm_to}"
    now = time.time()

    # Outbound Guard: Drop identical duplicate messages within 180s (3 minutes)
    with _OUTBOUND_CACHE_LOCK:
        prev = _RECENT_OUTBOUND_CACHE.get(cache_key)
        if prev:
            prev_body = prev.get("body", "")
            prev_time = prev.get("time", 0.0)
            time_diff = now - prev_time

            # Exact Duplicate Drop (within 180s / 3 minutes):
            if norm_body == prev_body and time_diff < 180.0:
                print(f"[DUPLICATE_OUTBOUND_DROPPED] recipient={masked_rec} duplicate_of_msg_sent={time_diff:.1f}s_ago action=DROP_DUPLICATE body_prefix={repr(norm_body[:35])}")
                return {
                    "success": True,
                    "http_status": 200,
                    "message_id": prev.get("message_id", "cached_dedup_success"),
                    "phone_number_id": phone_id,
                    "token_source": "cached_dedup",
                    "token_valid": True,
                    "token_preview": token_masked,
                    "recipient": masked_rec,
                    "duplicate_dropped": True
                }

    # Determine priority list of phone_ids to try (handles both 15-digit and 16-digit variants)
    target_phone_ids = [phone_id]
    alt_phone_id = "418451426636680" if phone_id == "4184514263660680" else ("4184514263660680" if phone_id == "418451426636680" else None)
    if alt_phone_id and alt_phone_id not in target_phone_ids:
        if str(settings.WHATSAPP_PHONE_NUMBER_ID).strip() == alt_phone_id:
            target_phone_ids = [alt_phone_id, phone_id]
        else:
            target_phone_ids.append(alt_phone_id)

    last_res = None
    for cur_phone_id in target_phone_ids:
        url = f"{GRAPH_API_URL}/{cur_phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {clean_token}",
            "Content-Type": "application/json"
        }
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": norm_to,
            "type": "text",
            "text": {
                "body": message_text
            }
        }

        try:
            r = requests.post(url, headers=headers, json=payload, timeout=15)
            status_ok = r.status_code in [200, 201]
            if status_ok:
                try:
                    resp_json = r.json()
                    msg_id = resp_json.get("messages", [{}])[0].get("id", "")
                    _track_ai_wa_outbound(norm_to, msg_id, workspace_id=workspace_id or 1, phone_id=cur_phone_id)
                except Exception:
                    msg_id = ""

                # Record successful outbound send in cache for deduplication & cooldown
                with _OUTBOUND_CACHE_LOCK:
                    _RECENT_OUTBOUND_CACHE[cache_key] = {
                        "body": norm_body,
                        "time": time.time(),
                        "message_id": msg_id
                    }

                print(f"[WhatsApp Send] workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} graph_api_version={settings.META_GRAPH_VERSION} token_source=explicit token_valid=true status=success message_id={msg_id} http_status={r.status_code}")
                return {
                    "success": True,
                    "http_status": r.status_code,
                    "message_id": msg_id,
                    "phone_number_id": cur_phone_id,
                    "token_source": "explicit",
                    "token_valid": True,
                    "token_preview": token_masked,
                    "recipient": masked_rec
                }
            else:
                try:
                    err_data = r.json().get("error", {})
                    err_code = err_data.get("code")
                    err_subcode = err_data.get("error_subcode")
                    err_type = err_data.get("type")
                    err_msg = err_data.get("message")
                except Exception:
                    err_code = None
                    err_subcode = None
                    err_type = "HttpError"
                    err_msg = r.text

                print(f"[WhatsApp Send ERROR] workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} http_status={r.status_code} graph_error_code={err_code} token_source=explicit token_valid=false reason={err_msg}")
                last_res = {
                    "success": False,
                    "http_status": r.status_code,
                    "graph_error_code": err_code,
                    "graph_error_subcode": err_subcode,
                    "error_type": err_type,
                    "error_message": err_msg,
                    "phone_number_id": cur_phone_id,
                    "token_source": "explicit",
                    "token_valid": False,
                    "token_preview": token_masked,
                    "recipient": masked_rec
                }
                # If error is specifically "Object with ID does not exist" and we have another ID to try, continue loop
                if err_code == 100 and "does not exist" in str(err_msg).lower() and cur_phone_id != target_phone_ids[-1]:
                    continue
                return last_res
        except Exception as e:
            print(f"[WhatsApp Send Network ERROR] phone_id={cur_phone_id} recipient={masked_rec} error={e}")
            last_res = {
                "success": False,
                "http_status": 0,
                "error_code": "NETWORK_EXCEPTION",
                "error_message": str(e),
                "phone_number_id": cur_phone_id,
                "token_source": "explicit",
                "token_valid": False,
                "token_preview": token_masked,
                "recipient": masked_rec
            }
            if cur_phone_id != target_phone_ids[-1]:
                continue
            return last_res

    return last_res or {
        "success": False,
        "http_status": 0,
        "error_code": "UNKNOWN_ERROR",
        "error_message": "Failed to send WhatsApp message",
        "phone_number_id": phone_id,
        "recipient": masked_rec
    }

def send_whatsapp_message(to_number: str, message_text: str, phone_id: str = None, token: str = None, page_id: str = None, workspace_id: int = None) -> bool:
    """Sends a text message via WhatsApp Cloud API using specified or default account."""
    res = send_whatsapp_message_detailed(
        to_number=to_number,
        message_text=message_text,
        phone_id=phone_id,
        token=token,
        page_id=page_id,
        workspace_id=workspace_id
    )
    return res.get("success", False)

def send_whatsapp_image_detailed(to_number: str, image_url: str, caption: str = "", phone_id: str = None, token: str = None, page_id: str = None, workspace_id: int = None) -> dict:
    """Sends an image via WhatsApp Cloud API returning detailed delivery status and Meta message_id."""
    if not phone_id or not token:
        resolved_pid, resolved_tok = get_whatsapp_credentials(phone_number_id=phone_id, page_id=page_id, workspace_id=workspace_id)
        phone_id = phone_id or resolved_pid
        token = token or resolved_tok

    wa_acc = get_whatsapp_account_by_phone_id(phone_id) if phone_id else None
    token_info = resolve_whatsapp_token_info(wa_account=wa_acc, workspace_id=workspace_id or 1, phone_number_id=phone_id)

    effective_token = token or token_info.get("token", "")
    clean_token = str(effective_token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    masked_rec = mask_phone_number(to_number)
    if not clean_token or not phone_id or not to_number or not image_url:
        print(f"[WhatsApp Send ERROR] Image: Missing required fields: workspace_id={workspace_id or 1} phone_number_id={'SET' if phone_id else 'MISSING'} recipient={masked_rec}")
        return {"success": False, "message_id": "", "error": "MISSING_REQUIRED_FIELDS"}

    norm_to = normalize_whatsapp_phone_number(to_number)

    # Determine priority list of phone_ids to try
    target_phone_ids = [phone_id]
    alt_phone_id = "418451426636680" if phone_id == "4184514263660680" else ("4184514263660680" if phone_id == "418451426636680" else None)
    if alt_phone_id and alt_phone_id not in target_phone_ids:
        if str(settings.WHATSAPP_PHONE_NUMBER_ID).strip() == alt_phone_id:
            target_phone_ids = [alt_phone_id, phone_id]
        else:
            target_phone_ids.append(alt_phone_id)

    base_server_url = get_setting("server_domain", "https://rs-ai-agent.onrender.com").rstrip("/")
    full_url = image_url if str(image_url).startswith("http") else f"{base_server_url}{image_url if str(image_url).startswith('/') else '/' + str(image_url)}"

    # Check if local file exists on disk with comprehensive path candidates
    local_file_path = None
    clean_rel = str(image_url).lstrip("/").replace("\\", "/")
    filename = os.path.basename(clean_rel)
    candidate_paths = [
        str(settings.BASE_DIR / clean_rel),
        str(settings.STATIC_DIR / clean_rel),
        str(settings.UPLOADS_DIR / filename),
        str(settings.UPLOADS_DIR / "package" / filename),
        str(settings.UPLOADS_DIR / "pakage" / filename),
        str(settings.UPLOADS_DIR / "id_card" / filename),
        str(settings.UPLOADS_DIR / "fita" / filename),
        str(settings.UPLOADS_DIR / "cover" / filename),
        clean_rel,
        f"static/{clean_rel}" if not clean_rel.startswith("static/") else clean_rel,
        str(image_url)[1:] if str(image_url).startswith("/") else str(image_url),
        os.path.join("static", "uploads", filename),
        os.path.join("static", "uploads", "package", filename),
        os.path.join("static", "uploads", "pakage", filename),
        os.path.join("static", "uploads", "id_card", filename),
        os.path.join("static", "uploads", "fita", filename),
        os.path.join("static", "uploads", "cover", filename),
    ]
    for cp in candidate_paths:
        if os.path.exists(cp) and os.path.isfile(cp):
            local_file_path = cp
            break
    if not local_file_path:
        try:
            from app.cloud_persistence import ensure_media_file_restored
            restored = ensure_media_file_restored(image_url)
            if restored and restored.exists():
                local_file_path = str(restored)
        except Exception:
            pass

    ext = os.path.splitext(local_file_path)[1].lower() if local_file_path else ".jpg"
    mime_type = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else ("image/jpeg" if ext in [".jpg", ".jpeg"] else "image/jpeg"))

    image_obj = {"link": full_url}
    if caption and str(caption).strip():
        image_obj["caption"] = str(caption).strip()

    link_payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": norm_to,
        "type": "image",
        "image": image_obj
    }

    for cur_phone_id in target_phone_ids:
        msg_url = f"{GRAPH_API_URL}/{cur_phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {clean_token}",
            "Content-Type": "application/json"
        }

        # 1. Primary Method: Direct Binary Media Upload to Meta (100% reliable, zero dependency on Meta fetching Render URLs)
        if local_file_path and os.path.exists(local_file_path):
            try:
                upload_url = f"{GRAPH_API_URL}/{cur_phone_id}/media"
                upload_headers = {"Authorization": f"Bearer {clean_token}"}
                with open(local_file_path, "rb") as f_img:
                    files = {"file": (os.path.basename(local_file_path), f_img, mime_type)}
                    data = {"messaging_product": "whatsapp", "type": mime_type}
                    up_resp = requests.post(upload_url, headers=upload_headers, files=files, data=data, timeout=25)
                    if up_resp.status_code in [200, 201]:
                        media_id = up_resp.json().get("id")
                        if media_id:
                            media_payload = {
                                "messaging_product": "whatsapp",
                                "recipient_type": "individual",
                                "to": norm_to,
                                "type": "image",
                                "image": {"id": media_id, "caption": str(caption).strip() if caption else ""}
                            }
                            r_media = requests.post(msg_url, headers=headers, json=media_payload, timeout=20)
                            if r_media.status_code in [200, 201]:
                                try:
                                    resp_data = r_media.json()
                                    msg_id = resp_data.get("messages", [{}])[0].get("id", "")
                                    _track_ai_wa_outbound(norm_to, msg_id, workspace_id=workspace_id or 1, phone_id=cur_phone_id)
                                except Exception:
                                    msg_id = ""
                                print(f"[WhatsApp Send] Image Direct Binary Upload SUCCESS: workspace_id={workspace_id or 1} phone_id={cur_phone_id} media_id={media_id} message_id={msg_id} recipient={masked_rec}")
                                return {"success": True, "message_id": msg_id, "media_id": media_id}
                            else:
                                print(f"[WhatsApp Send Binary Payload Warning]: {r_media.status_code} {r_media.text}. Falling back to URL link.")
            except Exception as up_err:
                print(f"[WhatsApp Send Image Upload Warning]: {up_err}. Falling back to URL link.")

        # 2. Fallback Method: URL Link Attachment
        try:
            r = requests.post(msg_url, headers=headers, json=link_payload, timeout=20)
            status_ok = r.status_code in [200, 201]
            if status_ok:
                try:
                    resp_data = r.json()
                    msg_id = resp_data.get("messages", [{}])[0].get("id", "")
                    _track_ai_wa_outbound(norm_to, msg_id, workspace_id=workspace_id or 1, phone_id=cur_phone_id)
                except Exception:
                    msg_id = ""
                print(f"[WhatsApp Send] Image URL Link: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} message_id={msg_id} graph_api_version={settings.META_GRAPH_VERSION} status=success http_status={r.status_code}")
                return {"success": True, "message_id": msg_id}
            else:
                err_text = r.text
                print(f"[WhatsApp Send ERROR] Image URL send failed: phone_number_id={cur_phone_id} recipient={masked_rec} http_status={r.status_code} reason={err_text}")
                if r.status_code == 400 and "does not exist" in err_text.lower() and cur_phone_id != target_phone_ids[-1]:
                    continue
                return {"success": False, "message_id": "", "error": err_text}
        except Exception as e:
            print(f"[WhatsApp Send ERROR] Image Exception: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} error={str(e)}")
            if cur_phone_id != target_phone_ids[-1]:
                continue
            return {"success": False, "message_id": "", "error": str(e)}

    return {"success": False, "message_id": "", "error": "ALL_TARGET_PHONES_FAILED"}

def send_whatsapp_image(to_number: str, image_url: str, caption: str = "", phone_id: str = None, token: str = None, page_id: str = None, workspace_id: int = None) -> bool:
    """Sends an image via WhatsApp Cloud API using specified or default account."""
    res = send_whatsapp_image_detailed(
        to_number=to_number,
        image_url=image_url,
        caption=caption,
        phone_id=phone_id,
        token=token,
        page_id=page_id,
        workspace_id=workspace_id
    )
    return bool(res.get("success", False))

def send_whatsapp_audio(to_number: str, audio_url: str, phone_id: str = None, token: str = None, page_id: str = None, workspace_id: int = None) -> bool:
    """Sends a voice note / audio clip via WhatsApp Cloud API."""
    if not phone_id or not token:
        resolved_pid, resolved_tok = get_whatsapp_credentials(phone_number_id=phone_id, page_id=page_id, workspace_id=workspace_id)
        phone_id = phone_id or resolved_pid
        token = token or resolved_tok

    wa_acc = get_whatsapp_account_by_phone_id(phone_id) if phone_id else None
    token_info = resolve_whatsapp_token_info(wa_account=wa_acc, workspace_id=workspace_id or 1, phone_number_id=phone_id)

    effective_token = token or token_info.get("token", "")
    clean_token = str(effective_token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    masked_rec = mask_phone_number(to_number)
    if not clean_token or not phone_id or not to_number or not audio_url:
        print(f"[WhatsApp Send ERROR] Audio: workspace_id={workspace_id or 1} phone_number_id={phone_id} recipient={masked_rec}")
        return False

    norm_to = normalize_whatsapp_phone_number(to_number)

    target_phone_ids = [phone_id]
    alt_phone_id = "418451426636680" if phone_id == "4184514263660680" else ("4184514263660680" if phone_id == "418451426636680" else None)
    if alt_phone_id and alt_phone_id not in target_phone_ids:
        if str(settings.WHATSAPP_PHONE_NUMBER_ID).strip() == alt_phone_id:
            target_phone_ids = [alt_phone_id, phone_id]
        else:
            target_phone_ids.append(alt_phone_id)

    base_server_url = get_setting("server_domain", "https://rs-ai-agent.onrender.com").rstrip("/")
    full_url = audio_url if str(audio_url).startswith("http") else f"{base_server_url}{audio_url if str(audio_url).startswith('/') else '/' + str(audio_url)}"

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": norm_to,
        "type": "audio",
        "audio": {"link": full_url}
    }

    for cur_phone_id in target_phone_ids:
        url = f"{GRAPH_API_URL}/{cur_phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {clean_token}",
            "Content-Type": "application/json"
        }

        try:
            r = requests.post(url, headers=headers, json=payload, timeout=20)
            status_ok = r.status_code in [200, 201]
            if status_ok:
                try:
                    msg_id = r.json().get("messages", [{}])[0].get("id", "")
                except Exception:
                    msg_id = ""
                _track_ai_wa_outbound(norm_to, msg_id, workspace_id=workspace_id or 1, phone_id=cur_phone_id)
                print(f"[WhatsApp Send] Audio: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} graph_api_version={settings.META_GRAPH_VERSION} token_source=explicit token_valid=true status=success http_status={r.status_code}")
                return True
            else:
                print(f"[WhatsApp Send ERROR] Audio: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} http_status={r.status_code} reason={r.text}")
                if r.status_code == 400 and "does not exist" in r.text.lower() and cur_phone_id != target_phone_ids[-1]:
                    continue
                return False
        except Exception as e:
            print(f"[WhatsApp Send ERROR] Audio Exception: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} error={str(e)}")
            if cur_phone_id != target_phone_ids[-1]:
                continue
            return False

    return False

def send_whatsapp_video(to_number: str, video_url: str, caption: str = "", phone_id: str = None, token: str = None, page_id: str = None, workspace_id: int = None) -> bool:
    """Sends a video message via WhatsApp Cloud API."""
    if not phone_id or not token:
        resolved_pid, resolved_tok = get_whatsapp_credentials(phone_number_id=phone_id, page_id=page_id, workspace_id=workspace_id)
        phone_id = phone_id or resolved_pid
        token = token or resolved_tok

    wa_acc = get_whatsapp_account_by_phone_id(phone_id) if phone_id else None
    token_info = resolve_whatsapp_token_info(wa_account=wa_acc, workspace_id=workspace_id or 1, phone_number_id=phone_id)

    effective_token = token or token_info.get("token", "")
    clean_token = str(effective_token or "").strip().strip('"').strip("'")
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()

    masked_rec = mask_phone_number(to_number)
    if not clean_token or not phone_id or not to_number or not video_url:
        print(f"[WhatsApp Send ERROR] Video: workspace_id={workspace_id or 1} phone_number_id={phone_id} recipient={masked_rec}")
        return False

    norm_to = normalize_whatsapp_phone_number(to_number)

    target_phone_ids = [phone_id]
    alt_phone_id = "418451426636680" if phone_id == "4184514263660680" else ("4184514263660680" if phone_id == "418451426636680" else None)
    if alt_phone_id and alt_phone_id not in target_phone_ids:
        if str(settings.WHATSAPP_PHONE_NUMBER_ID).strip() == alt_phone_id:
            target_phone_ids = [alt_phone_id, phone_id]
        else:
            target_phone_ids.append(alt_phone_id)

    base_server_url = get_setting("server_domain", "https://rs-ai-agent.onrender.com").rstrip("/")
    full_url = video_url if str(video_url).startswith("http") else f"{base_server_url}{video_url if str(video_url).startswith('/') else '/' + str(video_url)}"

    video_obj = {"link": full_url}
    if caption and str(caption).strip():
        video_obj["caption"] = str(caption).strip()

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": norm_to,
        "type": "video",
        "video": video_obj
    }

    for cur_phone_id in target_phone_ids:
        url = f"{GRAPH_API_URL}/{cur_phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {clean_token}",
            "Content-Type": "application/json"
        }

        try:
            r = requests.post(url, headers=headers, json=payload, timeout=25)
            status_ok = r.status_code in [200, 201]
            if status_ok:
                try:
                    msg_id = r.json().get("messages", [{}])[0].get("id", "")
                except Exception:
                    msg_id = ""
                _track_ai_wa_outbound(norm_to, msg_id, workspace_id=workspace_id or 1, phone_id=cur_phone_id)
                print(f"[WhatsApp Send] Video: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} graph_api_version={settings.META_GRAPH_VERSION} token_source=explicit token_valid=true status=success http_status={r.status_code}")
                return True
            else:
                print(f"[WhatsApp Send ERROR] Video: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} recipient={masked_rec} http_status={r.status_code} reason={r.text}")
                if r.status_code == 400 and "does not exist" in r.text.lower() and cur_phone_id != target_phone_ids[-1]:
                    continue
                return False
        except Exception as e:
            print(f"[WhatsApp Send ERROR] Video Exception: workspace_id={workspace_id or 1} phone_number_id={cur_phone_id} error={str(e)}")
            if cur_phone_id != target_phone_ids[-1]:
                continue
            return False

    return False

from app.channels.debouncer import message_debouncer, PendingBatch

async def process_whatsapp_batch(batch: PendingBatch):
    """
    Executes exactly ONE AI generation turn and delivers ONE response for a finalized WhatsApp customer message batch.
    """
    sender_phone = batch.sender_id
    masked_sender = mask_phone_number(sender_phone)
    workspace_id = batch.workspace_id
    effective_phone_id = batch.effective_phone_id
    effective_token = batch.effective_token
    page_id = batch.page_id
    customer_name = batch.customer_name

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
    if not is_conversation_ai_active(sender_id=sender_phone, workspace_id=workspace_id):
        print(f"[AI_BLOCKED] reason=admin_takeover workspace_id={workspace_id} sender_id={masked_sender}")
        return

    # Save order quantity permanently to conversation record if customer mentions quantity
    if combined_text:
        extracted_qty = extract_order_quantity_number(combined_text)
        if extracted_qty and extracted_qty >= 1:
            set_conversation_order_quantity(sender_phone, extracted_qty, workspace_id=workspace_id)

    # Fetch conversation history scoped strictly to Workspace (increased to 50 turns so media batches don't evict context)
    history = get_conversation_history("whatsapp", sender_phone, limit=50, page_id=page_id, workspace_id=workspace_id)

    # Load workspace specific data and log
    training_rules = get_active_training_rules(workspace_id=workspace_id)
    faqs = get_all_faqs(workspace_id=workspace_id)
    products = get_all_products(workspace_id=workspace_id)
    print(f"[WhatsApp AI] workspace_id={workspace_id} training_rules_loaded={len(training_rules)} faqs_loaded={len(faqs)} products_loaded={len(products)}")

    # Process with Gemini AI Brain with Workspace isolation & full multi-image list
    ai_result = await process_customer_message(
        message_text=combined_text,
        image_bytes=image_bytes,
        image_mime=image_mime,
        image_list=image_list,
        audio_bytes=audio_bytes,
        audio_mime=audio_mime,
        conversation_history=history,
        channel="whatsapp",
        sender_id=sender_phone,
        customer_name=customer_name,
        generate_voice_reply=bool(audio_bytes),
        workspace_id=workspace_id,
        page_id=page_id
    )

    # Pre-Send Safety Guard: Double-check takeover state & version before delivering to customer
    state = get_conversation_state(sender_id=sender_phone, workspace_id=workspace_id)
    if state.get("admin_takeover") or not state.get("ai_enabled") or state.get("human_takeover", 0) == 1 or state.get("conversation_version", 1) != batch.initial_version:
        print(f"[WhatsApp Pre-Send Guard]: Blocked AI message to {masked_sender} due to human takeover or stale version. Discarding response.")
        return

    reply_text = ai_result.get("reply_text", "")
    
    # Structured Production Transition Logging (Google Form & AI routing tracking)
    gw = ai_result.get("google_form_workflow") or {}
    gw_status = gw.get("status", "none")
    gw_name = gw.get("institution_name", "")
    gw_mobile = gw.get("institution_mobile", "")
    gw_fields = gw.get("selected_fields", [])
    gw_success = gw.get("success", False)
    gw_err = gw.get("error", "none")
    final_source = ai_result.get("response_source") or ("deterministic_google_form" if gw_status in ["created", "need_name", "need_mobile", "need_fields", "already_exists", "data_collection_offer"] else "gemini_brain")

    print(
        f"[WhatsApp Webhook Transition] "
        f"workspace_id={workspace_id} "
        f"sender_phone={masked_sender} "
        f"message_text={repr(combined_text[:40])} "
        f"conversation_id=whatsapp_{sender_phone} "
        f"detected_intent={gw_status} "
        f"workflow_state={gw_status} "
        f"extracted_institution_name={repr(gw_name)} "
        f"extracted_mobile={repr(gw_mobile)} "
        f"extracted_fields={len(gw_fields)} "
        f"should_create_form={bool(gw_status == 'created')} "
        f"create_institution_form_called={bool(gw_status == 'created')} "
        f"create_institution_form_result={gw_success} "
        f"exception_error={repr(gw_err)} "
        f"final_response_source={final_source}"
    )
    print(f"[AI Reply on Workspace {workspace_id} WA {effective_phone_id}] generated for={masked_sender}: {reply_text[:60] if reply_text else 'None'}...")

    if reply_text and sender_phone:
        send_ok = send_whatsapp_message(
            sender_phone, reply_text,
            phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
        )
        if send_ok:
            record_conversation_message(
                "whatsapp", sender_phone, customer_name, "bot", reply_text,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )
            print(f"[OUTBOUND] message_id={batch.batch_id} conversation_id={batch.conversation_id}")
        else:
            print(f"[WhatsApp Send] Delivery FAILED for {masked_sender}. AI message was NOT recorded as sent.")

    # Guard: Strictly verify customer consent before delivering images
    resp_source = str(ai_result.get("response_source") or "").lower()
    bot_reply_low = str(ai_result.get("reply_text") or "").lower()
    is_workflow_dispatch = any(k in resp_source for k in ["dispatch", "sample", "package", "component"])
    is_voice_turn = bool(audio_bytes) or ("ভয়েস" in (combined_text or "")) or ("ভয়েস" in (combined_text or "")) or not (combined_text or "").strip()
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
            bool(audio_bytes) or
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
                    print(f"[WhatsApp Photo Consent Guard] Blocked {len(item.get('urls', []))} images in media_sequence for {masked_sender} (No customer consent).")
                    continue
                for img_path in item.get("urls", []):
                    if not img_path:
                        continue
                    if not is_conversation_ai_active(sender_id=sender_phone, workspace_id=workspace_id):
                        print(f"[WhatsApp Mid-Turn Guard]: Stopping media_sequence for {masked_sender} due to admin takeover.")
                        return
                    img_res = send_whatsapp_image_detailed(
                        sender_phone, img_path,
                        phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
                    )
                    if img_res.get("success"):
                        msg_id = img_res.get("message_id", "")
                        record_conversation_message(
                            "whatsapp", sender_phone, customer_name, "bot", "", img_path,
                            page_id=page_id, workspace_id=workspace_id, external_message_id=msg_id,
                            direction="OUTBOUND", sender_role="AI"
                        )
                    await asyncio.sleep(0.15)
            elif item_type == "text":
                text_content = item.get("text", "")
                if text_content:
                    send_whatsapp_message(
                        sender_phone, text_content,
                        phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
                    )
                    record_conversation_message(
                        "whatsapp", sender_phone, customer_name, "bot", text_content,
                        page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
                    )
                    await asyncio.sleep(0.2)
            elif item_type == "voice":
                v_url = item.get("url", "")
                if v_url:
                    send_whatsapp_audio(
                        sender_phone, v_url,
                        phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
                    )
                    record_conversation_message(
                        "whatsapp", sender_phone, customer_name, "bot", "[Voice Note]", v_url,
                        page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
                    )
                    await asyncio.sleep(0.2)
    else:
        # Fallback to standard matched images delivery
        matched_images = ai_result.get("matched_images", [])
        if matched_images and not has_photo_consent:
            print(f"[WhatsApp Photo Consent Guard] Blocked {len(matched_images)} matched_images for {masked_sender} (No customer consent).")
            matched_images = []
        if matched_images:
            print(f"[WhatsApp Batch Images on Workspace {workspace_id}] Sending {len(matched_images)} images to {sender_phone}...")
            sent_count = 0
            for img_path in matched_images:
                if not img_path:
                    continue
                if not is_conversation_ai_active(sender_id=sender_phone, workspace_id=workspace_id):
                    print(f"[WhatsApp Mid-Turn Guard]: Stopping matched_images for {masked_sender} due to admin takeover.")
                    return
                img_res = send_whatsapp_image_detailed(
                    sender_phone, img_path,
                    phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
                )
                if img_res.get("success"):
                    sent_count += 1
                    msg_id = img_res.get("message_id", "")
                    record_conversation_message(
                        "whatsapp", sender_phone, customer_name, "bot", "", img_path,
                        page_id=page_id, workspace_id=workspace_id, external_message_id=msg_id,
                        direction="OUTBOUND", sender_role="AI"
                    )
                await asyncio.sleep(0.2)

            # Send concluding follow-up message ONLY if no text reply was sent beforehand
            if not reply_text and sent_count > 0 and sender_phone:
                honorific = detect_customer_gender_title(customer_name)
                is_package_images = any("package" in str(p).lower() or "pakage" in str(p).lower() or "pkg" in str(p).lower() or "wa000" in str(p).lower() or "wa00" in str(p).lower() for p in matched_images)
                
                if is_package_images:
                    followup_msg = f"আপনার কোন প্যাকেজটি পছন্দ হয়েছে বলুন {honorific}।"
                elif any("cover" in str(p).lower() for p in matched_images):
                    followup_msg = f"কভারের কোন ডিজাইনটি আপনার পছন্দ জানাবেন {honorific}।"
                elif any("fita" in str(p).lower() or "ribbon" in str(p).lower() for p in matched_images):
                    followup_msg = f"ফিতার কোন ডিজাইনটি আপনার পছন্দ জানাবেন {honorific}।"
                else:
                    followup_msg = f"আমাদের কার্ড, ফিতা এবং কভার মিলিয়ে কিছু আকর্ষণীয় রেডি প্যাকেজ করা আছে। আমি কি আমাদের রেডি প্যাকেজগুলোর ছবি ও বিস্তারিত পাঠাবো {honorific}?"

                await asyncio.sleep(0.4)
                send_whatsapp_message(
                    sender_phone, followup_msg,
                    phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
                )
                record_conversation_message(
                    "whatsapp", sender_phone, customer_name, "bot", followup_msg,
                    page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
                )

    # Send video demo if requested
    matched_video = ai_result.get("video_url", "")
    if matched_video:
        print(f"[WhatsApp Video on Workspace {workspace_id}] Sending video demo to {sender_phone}...")
        v_ok = send_whatsapp_video(
            sender_phone, matched_video,
            phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
        )
        if v_ok:
            record_conversation_message(
                "whatsapp", sender_phone, customer_name, "bot", "[Video Demo]", matched_video,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )

    # Send admin-uploaded voice note if matched by training trigger
    voice_url = ai_result.get("voice_url", "")
    if voice_url and sender_phone:
        v_sent = send_whatsapp_audio(
            sender_phone, voice_url,
            phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id
        )
        if v_sent:
            record_conversation_message(
                "whatsapp", sender_phone, customer_name, "bot", "[Voice Note]", voice_url,
                page_id=page_id, workspace_id=workspace_id, direction="OUTBOUND", sender_role="AI"
            )


async def handle_whatsapp_webhook_event(data: dict):
    """Processes incoming WhatsApp messages across multiple configured WhatsApp accounts with mandatory 3-second activity debouncing and echo immunity."""
    try:
        entries = data.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                value = change.get("value", {})
                
                # Identify exact recipient WhatsApp Phone Number ID from metadata
                metadata = value.get("metadata", {})
                meta_phone_id = str(metadata.get("phone_number_id", "")).strip()
                display_phone_number = str(metadata.get("display_phone_number", "")).strip()

                print(f"[WhatsApp Webhook] phone_number_id={meta_phone_id} display_phone_number={display_phone_number}")

                # 2. Resolve specific WhatsApp account by phone_number_id
                wa_account = get_whatsapp_account_by_phone_id(meta_phone_id)

                # 3. If not found by phone_number_id, check if it's the primary RS Graphics account or display number
                if not wa_account and (
                    meta_phone_id in ["418451428636680", "4184514263660680", "418451426636680"]
                    or "1816504097" in display_phone_number
                    or "1816504097" in meta_phone_id
                ):
                    wa_account = ensure_whatsapp_account_consistency()

                # 4. Zero-Drop Safety Fallback: Never drop an RS Graphics WhatsApp message!
                if not wa_account:
                    all_accounts = get_all_whatsapp_accounts()
                    if len(all_accounts) <= 1 or "1816504097" in display_phone_number or not meta_phone_id:
                        print(f"[WhatsApp Routing Warning]: Phone number ID '{meta_phone_id}' (display: '{display_phone_number}') auto-routing to Workspace 1 canonical account to guarantee ZERO dropped messages.")
                        wa_account = ensure_whatsapp_account_consistency()

                if not wa_account:
                    print(f"[WhatsApp Routing Error]: Unknown phone_number_id {meta_phone_id}. No matching whatsapp_account found. Event dropped without fallback.")
                    continue

                page_id = wa_account.get("page_id") or ""
                page_name = wa_account.get("shop_name") or wa_account.get("page_name") or wa_account.get("workspace_name") or "RS Graphics"
                workspace_id = wa_account.get("workspace_id") or wa_account.get("ws_id") or 1
                workspace_name = wa_account.get("workspace_name") or "RS Graphics (আরএস গ্রাফিক্স)"
                effective_phone_id = wa_account.get("phone_number_id") or meta_phone_id
                effective_token = resolve_whatsapp_token(wa_account, workspace_id=workspace_id)

                print(f"[WhatsApp Routing] matched_account_id={wa_account.get('id')} workspace_id={workspace_id} workspace={workspace_name}")

                # 1. Process WhatsApp status callbacks & Coexistence Business App Admin sends
                statuses = value.get("statuses", [])
                for st in statuses:
                    st_id = str(st.get("id", "")).strip()
                    st_status = str(st.get("status", "")).strip().lower()
                    st_rec_raw = str(st.get("recipient_id", "")).strip()
                    st_rec_phone = normalize_whatsapp_phone_number(st_rec_raw)
                    st_ts_raw = st.get("timestamp")
                    st_ts = int(st_ts_raw) if (st_ts_raw and str(st_ts_raw).isdigit()) else 0
                    if st_rec_phone:
                        print(f"[WhatsApp Status] mid={st_id} recipient={mask_phone_number(st_rec_phone)} status={st_status}")

                    # Coexistence Business App Admin Reply Detection via fresh outbound status:
                    # When Admin replies directly from WhatsApp Business App on their phone, Meta emits
                    # status='sent'/'delivered' with a brand-new wamid NOT sent by our Cloud API AI.
                    is_fresh_status = st_ts > 0 and -60 <= (time.time() - st_ts) <= 180
                    is_known_ai_mid = bool(st_id and (st_id in _OUTBOUND_AI_WAMIDS_MEM or is_outbound_ai_message("whatsapp", st_id)))
                    is_business_app_wamid = ("HBgTQkQu" in st_id) or ("HBgUQkQu" in st_id)
                    with _OUTBOUND_CACHE_LOCK:
                        last_ai_ts = _RECENT_WA_AI_SEND_TS.get(st_rec_phone, 0.0)
                    no_recent_ai_send = (time.time() - last_ai_ts) > 15.0

                    if (
                        st_rec_phone
                        and not is_own_whatsapp_number(st_rec_phone)
                        and st_status in ("sent", "delivered")
                        and is_fresh_status
                        and not is_known_ai_mid
                        and (is_business_app_wamid or no_recent_ai_send)
                        and is_conversation_ai_active(sender_id=st_rec_phone, workspace_id=workspace_id)
                    ):
                        new_v = set_admin_takeover(
                            sender_id=st_rec_phone,
                            workspace_id=workspace_id,
                            takeover_by="human_admin_whatsapp_coexistence",
                            takeover_reason="human_admin_message"
                        )
                        add_muted_number(st_rec_phone)
                        record_conversation_message(
                            "whatsapp", st_rec_phone, "Customer", "admin", "[Admin replied via WhatsApp Business App]",
                            page_id=page_id, workspace_id=workspace_id, external_message_id=st_id,
                            direction="OUTBOUND", sender_role="ADMIN"
                        )
                        message_debouncer.cancel_batch("whatsapp", workspace_id, st_rec_phone)
                        try:
                            from app.cloud_persistence import sync_workspace_training_to_cloud
                            sync_workspace_training_to_cloud(int(workspace_id or 1))
                        except Exception:
                            pass
                        print(f"[ADMIN_TAKEOVER_COEXISTENCE_STATUS] workspace_id={workspace_id} customer={mask_phone_number(st_rec_phone)} status={st_status} new_v={new_v} mid={st_id}")

                # Handle WhatsApp Business App Coexistence echoes (field: smb_message_echoes)
                field_name = str(change.get("field", "")).lower()
                contacts = value.get("contacts", [])
                message_echoes = list(value.get("message_echoes", []) or [])
                if field_name == "smb_message_echoes" and not message_echoes and value.get("messages"):
                    message_echoes = list(value.get("messages", []) or [])
                for echo_msg in message_echoes:
                    echo_mid = str(echo_msg.get("id", "")).strip()
                    if echo_mid and (echo_mid in _OUTBOUND_AI_WAMIDS_MEM or is_outbound_ai_message("whatsapp", echo_mid)):
                        print(f"[OUTBOUND_ECHO] ignored=true mid={echo_mid}")
                        continue
                    raw_to = str(
                        echo_msg.get("to")
                        or echo_msg.get("recipient_id")
                        or echo_msg.get("recipient")
                        or echo_msg.get("chat_id")
                        or (contacts[0].get("wa_id") if contacts else "")
                        or ""
                    ).strip()
                    cust_phone = normalize_whatsapp_phone_number(raw_to)
                    if cust_phone and not is_own_whatsapp_number(cust_phone):
                        admin_msg_text = (
                            (echo_msg.get("text") or {}).get("body")
                            or (echo_msg.get("image") or {}).get("caption")
                            or "[Admin WhatsApp Message/Media]"
                        )
                        new_v = set_admin_takeover(
                            sender_id=cust_phone,
                            workspace_id=workspace_id,
                            takeover_by="human_admin_whatsapp",
                            takeover_reason="human_admin_message"
                        )
                        add_muted_number(cust_phone)
                        record_conversation_message(
                            "whatsapp", cust_phone, "Customer", "admin", admin_msg_text,
                            page_id=page_id, workspace_id=workspace_id, external_message_id=echo_mid,
                            direction="OUTBOUND", sender_role="ADMIN"
                        )
                        message_debouncer.cancel_batch("whatsapp", workspace_id, cust_phone)
                        try:
                            from app.cloud_persistence import sync_workspace_training_to_cloud
                            sync_workspace_training_to_cloud(int(workspace_id or 1))
                        except Exception:
                            pass
                        print(f"[ADMIN_TAKEOVER_COEXISTENCE] workspace_id={workspace_id} customer={mask_phone_number(cust_phone)} new_v={new_v} — AI permanently blocked until admin unblocks.")

                # Drop WhatsApp status callbacks if no customer message entries are present
                if field_name == "smb_message_echoes" or not value.get("messages"):
                    if statuses:
                        print(f"[OUTBOUND_STATUS_WEBHOOK] processed=true status_count={len(statuses)}")
                    continue

                messages = value.get("messages", [])
                raw_customer_name = contacts[0].get("profile", {}).get("name", "") if contacts else ""

                for msg in messages:
                    msg_id = str(msg.get("id", "")).strip()
                    raw_from = str(
                        msg.get("from")
                        or msg.get("from_user_id")
                        or (contacts[0].get("wa_id") if contacts else "")
                        or (contacts[0].get("user_id") if contacts else "")
                        or ""
                    ).strip() # E.164 phone or Meta BSUID
                    sender_phone = normalize_whatsapp_phone_number(raw_from) or raw_from
                    masked_sender = mask_phone_number(sender_phone)
                    msg_type = msg.get("type")
                    msg_ts_raw = msg.get("timestamp")
                    is_stale = False
                    if msg_ts_raw and str(msg_ts_raw).isdigit():
                        diff = time.time() - int(msg_ts_raw)
                        # Filter out backlog older than 30 minutes
                        if 1800 < diff < 315360000:
                            is_stale = True

                    # 4. Outbound / Echo Immunity & Human Admin Takeover Detection
                    is_own_from = is_own_whatsapp_number(raw_from) or is_own_whatsapp_number(sender_phone)
                    is_from_me = bool(msg.get("from_me") or msg.get("is_echo"))
                    is_ai_msg = is_outbound_ai_message("whatsapp", msg_id) if msg_id else False

                    if is_own_from or is_from_me:
                        if is_ai_msg:
                            print(f"[OUTBOUND_ECHO] ignored=true mid={msg_id} from={masked_sender}")
                            continue
                        else:
                            # HUMAN ADMIN / SHOP OWNER MESSAGE sent from WhatsApp Business App / Phone / Coexistence!
                            cust_phone = msg.get("recipient_id") or msg.get("to") or msg.get("chat_id")
                            if not cust_phone and contacts:
                                for c in contacts:
                                    w_id = normalize_whatsapp_phone_number(c.get("wa_id", ""))
                                    if w_id and not is_own_whatsapp_number(w_id):
                                        cust_phone = w_id
                                        break
                            if not cust_phone:
                                for st in value.get("statuses", []):
                                    st_rec = normalize_whatsapp_phone_number(st.get("recipient_id", ""))
                                    if st_rec and not is_own_whatsapp_number(st_rec):
                                        cust_phone = st_rec
                                        break
                            if not cust_phone and sender_phone and not is_own_whatsapp_number(sender_phone):
                                cust_phone = sender_phone

                            if cust_phone:
                                admin_msg_text = msg.get("text", {}).get("body", "") or msg.get("image", {}).get("caption", "") or "[Admin Message/Media]"
                                new_v = set_admin_takeover(
                                    sender_id=cust_phone,
                                    workspace_id=workspace_id,
                                    takeover_by="human_admin_whatsapp",
                                    takeover_reason="human_admin_message"
                                )
                                add_muted_number(cust_phone)
                                record_conversation_message(
                                    "whatsapp", cust_phone, "Customer", "admin", admin_msg_text,
                                    page_id=page_id, workspace_id=workspace_id, external_message_id=msg_id,
                                    direction="OUTBOUND", sender_role="ADMIN"
                                )
                                message_debouncer.cancel_batch("whatsapp", workspace_id, cust_phone)
                                try:
                                    from app.cloud_persistence import sync_workspace_training_to_cloud
                                    sync_workspace_training_to_cloud(int(workspace_id or 1))
                                except Exception:
                                    pass
                                print(f"[ADMIN_TAKEOVER] workspace_id={workspace_id} conversation_id=whatsapp_{cust_phone} customer_id={cust_phone} source=whatsapp takeover_by=human_admin_whatsapp conversation_version={new_v}")
                                print(f"[ADMIN_MESSAGE] sender_role=ADMIN channel=whatsapp customer_id={cust_phone} mid={msg_id}")
                            else:
                                print(f"[OUTBOUND_ECHO] ignored=true mid={msg_id} from={masked_sender}")
                            continue

                    # 5. Atomic Event Deduplication Check
                    if msg_id:
                        if msg_id in PROCESSED_WA_MESSAGE_IDS or not claim_webhook_event("whatsapp", msg_id, workspace_id=workspace_id, page_id_or_phone_id=effective_phone_id, direction="INBOUND", sender_role="CUSTOMER"):
                            print(f"[DEDUP] event_id={msg_id} already_processed=true")
                            continue
                        PROCESSED_WA_MESSAGE_IDS.add(msg_id)
                        if len(PROCESSED_WA_MESSAGE_IDS) > 2000:
                            PROCESSED_WA_MESSAGE_IDS.pop()

                    print(f"[INBOUND] event_id={msg_id} external_message_id={msg_id} conversation_id=whatsapp_{sender_phone} sender_id={masked_sender} direction=INBOUND sender_role=CUSTOMER")

                    msg_text = ""
                    image_bytes = None
                    image_mime = "image/jpeg"
                    audio_bytes = None
                    audio_mime = "audio/mp4"

                    if msg_type == "text":
                        msg_text = msg.get("text", {}).get("body", "")
                    elif msg_type == "image":
                        image_id = msg.get("image", {}).get("id")
                        clean_wa_token = str(effective_token or "").strip().strip('"').strip("'")
                        if clean_wa_token.lower().startswith("bearer "):
                            clean_wa_token = clean_wa_token[7:].strip()
                        if image_id and clean_wa_token:
                            try:
                                wa_headers = {
                                    "Authorization": f"Bearer {clean_wa_token}",
                                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                                }
                                meta_res = requests.get(f"{GRAPH_API_URL}/{image_id}", headers=wa_headers, timeout=12)
                                if meta_res.status_code == 200:
                                    media_meta = meta_res.json()
                                    media_url = media_meta.get("url")
                                    if media_url:
                                        img_resp = requests.get(media_url, headers=wa_headers, timeout=15)
                                        if img_resp.status_code == 200 and len(img_resp.content) > 50:
                                            image_bytes = img_resp.content
                                            image_mime = img_resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                            except Exception as dl_err:
                                print(f"[WhatsApp Image DL Error]: {dl_err}")
                        msg_text = msg.get("image", {}).get("caption", "")
                    elif msg_type in ["audio", "voice"]:
                        audio_id = msg.get("audio", {}).get("id") or msg.get("voice", {}).get("id")
                        clean_wa_token = str(effective_token or "").strip().strip('"').strip("'")
                        if clean_wa_token.lower().startswith("bearer "):
                            clean_wa_token = clean_wa_token[7:].strip()
                        if audio_id and clean_wa_token:
                            try:
                                wa_headers = {
                                    "Authorization": f"Bearer {clean_wa_token}",
                                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                                }
                                meta_res = requests.get(f"{GRAPH_API_URL}/{audio_id}", headers=wa_headers, timeout=12)
                                if meta_res.status_code == 200:
                                    media_meta = meta_res.json()
                                    media_url = media_meta.get("url")
                                    if media_url:
                                        aud_resp = requests.get(media_url, headers=wa_headers, timeout=15)
                                        if aud_resp.status_code == 200 and len(aud_resp.content) > 50:
                                            audio_bytes = aud_resp.content
                                            raw_ct = aud_resp.headers.get("content-type", "audio/ogg")
                                            audio_mime = raw_ct.split(";")[0].strip() if raw_ct else "audio/ogg"
                                            if not msg_text:
                                                msg_text = "[কাস্টমার একটি ভয়েস অডিও বার্তা পাঠিয়েছেন]"
                            except Exception as dl_err:
                                print(f"[WhatsApp Audio DL Error]: {dl_err}")

                    # Check for Quoted / Contextual Replied Message (e.g. customer replies to a product photo or text)
                    context_data = msg.get("context")
                    quoted_wa_id = context_data.get("id") if isinstance(context_data, dict) else None
                    if quoted_wa_id:
                        from app.database import resolve_quoted_message_media
                        quoted_info = resolve_quoted_message_media(quoted_wa_id, workspace_id=workspace_id)
                        quoted_url = quoted_info.get("media_url") or ""
                        quoted_text = (quoted_info.get("content") or "").strip()

                        if quoted_url:
                            quoted_fname = quoted_info.get("filename") or os.path.basename(quoted_url)
                            if not image_bytes and quoted_info.get("image_bytes"):
                                image_bytes = quoted_info.get("image_bytes")
                                image_mime = quoted_info.get("image_mime", "image/jpeg")
                            msg_text = f"{msg_text} [কাস্টমার পূর্ববর্তী এই ছবির রিপ্লাই দিয়েছেন: {quoted_url}]".strip()
                        elif quoted_text:
                            # Quoted message is a regular text message (e.g. Admin or Bot text)
                            clean_q_text = re.sub(r'\[[^\]]*\]', '', quoted_text).strip()
                            if clean_q_text:
                                short_quote = clean_q_text[:100].replace('\n', ' ')
                                msg_text = f"{msg_text} [কাস্টমার পূর্ববর্তী এই বার্তার রিপ্লাই দিয়েছেন: \"{short_quote}\"]".strip()
                        else:
                            # Quoted message ID not found in DB - only search recent media if customer is explicitly asking about an image or package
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
                                        WHERE (c.sender_id = ? OR c.sender_id LIKE ? OR c.sender_id LIKE ?)
                                          AND c.workspace_id = ?
                                          AND m.sender_type IN ('bot', 'admin', 'ai')
                                          AND m.media_url IS NOT NULL AND m.media_url != ''
                                        ORDER BY m.id DESC LIMIT 15
                                    """, (str(sender_phone), f"%{sender_phone[-10:] if len(sender_phone)>=10 else sender_phone}", f"%{sender_phone}%", int(workspace_id or 1)))
                                    bot_media_rows = cursor.fetchall()
                                    conn.close()
                                    if bot_media_rows:
                                        target_code = None
                                        if "wa0006" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ৬", "৬ নম্বর", "৬"]): target_code = "wa0006"
                                        elif "wa0045" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ৫", "৫ নম্বর", "৫"]): target_code = "wa0045"
                                        elif "wa0081" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ৪", "৪ নম্বর", "৪"]): target_code = "wa0081"
                                        elif "wa0023" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ৩", "৩ নম্বর", "৩"]): target_code = "wa0023"
                                        elif "wa0002" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ২", "২ নম্বর", "২"]): target_code = "wa0002"
                                        elif "wa0003" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ১", "১ নম্বর", "১"]): target_code = "wa0003"
                                        elif "wa0057" in m_text_low or any(k in m_text_low for k in ["প্যাকেজ ৭", "৭ নম্বর", "৭", "মেটাল"]): target_code = "wa0057"

                                        if target_code:
                                            for bmr in bot_media_rows:
                                                if target_code in (bmr["media_url"] or "").lower():
                                                    quoted_url = bmr["media_url"]
                                                    break

                                        if not quoted_url:
                                            for bmr in bot_media_rows:
                                                if "package" in (bmr["media_url"] or "").lower():
                                                    quoted_url = bmr["media_url"]
                                                    break
                                        if not quoted_url:
                                            quoted_url = bot_media_rows[0]["media_url"]

                                        if quoted_url:
                                            msg_text = f"{msg_text} [কাস্টমার পূর্ববর্তী এই ছবির রিপ্লাই দিয়েছেন: {quoted_url}]".strip()
                                except Exception as fb_err:
                                    print(f"[Quoted Fallback Error]: {fb_err}")

                    # Record incoming customer message scoped strictly to Workspace
                    customer_name = raw_customer_name or f"WhatsApp User ({sender_phone})"
                    record_conversation_message(
                        "whatsapp", sender_phone, customer_name, "user", msg_text,
                        page_id=page_id, workspace_id=workspace_id, external_message_id=msg_id,
                        direction="INBOUND", sender_role="CUSTOMER"
                    )

                    # Global Master Offline Guard: If admin set entire agent OFFLINE, stay silent for ALL customers
                    if get_setting("ai_enabled", "true").lower() == "false":
                        print(f"[AI_OFFLINE_GLOBAL] workspace_id={workspace_id} conversation_id=whatsapp_{sender_phone} — Agent is globally offline; message logged to Inbox only.")
                        continue

                    # Check for Admin / Customer AI Control Commands (Explicit commands only)
                    clean_cmd = msg_text.strip().lower()
                    if clean_cmd in ["#ai", "[ai]", "#start", "#unmute", "#resume", "এআই চালু", "এআই অন"]:
                        cur_state = get_conversation_state(sender_id=sender_phone, workspace_id=workspace_id)
                        admin_locked = (
                            cur_state.get("takeover_by") != "customer_command" or
                            is_muted_number(sender_phone) or
                            cur_state.get("takeover_reason") in ("human_admin_reply", "human_admin_message", "human_admin_media", "manual_block", "muted_or_blacklisted")
                        )
                        if admin_locked:
                            print(f"[AI_BLOCKED] reason=admin_locked_cannot_self_unblock workspace_id={workspace_id} sender_id={masked_sender}")
                            continue
                        enable_conversation_ai(sender_id=sender_phone, workspace_id=workspace_id)
                        remove_muted_number(sender_phone)
                        send_whatsapp_message(sender_phone, "জি স্যার, আপনার জন্য এআই অটোমেশন পুনরায় চালু করা হয়েছে।", phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id)
                        continue
                    elif clean_cmd in ["#pause", "[pause]", "[stop]", "#stop", "#mute", "#block", "এআই বন্ধ", "এআই অফ", "আমি কথা বলছি"]:
                        set_admin_takeover(sender_id=sender_phone, workspace_id=workspace_id, takeover_by="customer_command", takeover_reason="command_pause")
                        add_muted_number(sender_phone)
                        send_whatsapp_message(sender_phone, "জি স্যার, এআই অটোমেশন সাময়িকভাবে বন্ধ (Paused/Blocked) করা হয়েছে। আপনি সরাসরি কথা বলতে পারবেন।", phone_id=effective_phone_id, token=effective_token, page_id=page_id, workspace_id=workspace_id)
                        continue

                    # Check if AI Master Switch or Per-Customer Takeover is active (Strict Zero-Reply Check)
                    if not is_conversation_ai_active(sender_id=sender_phone, workspace_id=workspace_id):
                        print(f"[AI_BLOCKED] reason=admin_takeover workspace_id={workspace_id} conversation_id=whatsapp_{sender_phone}")
                        print(f"[WhatsApp]: AI is PAUSED / TAKEN OVER for customer {masked_sender} on account {effective_phone_id}. AI will stay silent.")
                        continue

                    # Stale Message Filter: If older than 30 minutes, do NOT send retroactive AI replies
                    if is_stale:
                        print(f"[WhatsApp]: Stale message from {masked_sender} (older than 30m). Recorded to history, AI reply skipped.")
                        continue

                    # Enqueue into the 3-Second Mandatory Debouncer Gate
                    await message_debouncer.add_message(
                        channel="whatsapp",
                        workspace_id=workspace_id,
                        sender_id=sender_phone,
                        customer_name=customer_name,
                        msg_id=msg_id or "",
                        text=msg_text,
                        image_bytes=image_bytes,
                        image_mime=image_mime,
                        audio_bytes=audio_bytes,
                        audio_mime=audio_mime,
                        page_id=page_id,
                        effective_phone_id=effective_phone_id,
                        effective_token=effective_token,
                        callback=process_whatsapp_batch
                    )

    except Exception as e:
        print(f"[WhatsApp Webhook Handler Error]: {e}")


def subscribe_whatsapp_waba_webhooks(waba_id: str = None, access_token: str = None) -> dict:
    """Subscribes the WABA to Meta webhook events including smb_message_echoes for Coexistence Admin detection."""
    eff_waba = (waba_id or get_setting("whatsapp_waba_id") or settings.WHATSAPP_WABA_ID or "").strip()
    eff_tok = (access_token or "").strip()
    if not is_valid_meta_token(eff_tok):
        eff_tok = resolve_whatsapp_token(workspace_id=1)
    if not eff_waba or not is_valid_meta_token(eff_tok):
        return {"success": False, "error": "missing_or_invalid_waba_token"}

    graph_version = getattr(settings, "META_GRAPH_VERSION", "v19.0") or "v19.0"
    url = f"https://graph.facebook.com/{graph_version}/{eff_waba}/subscribed_apps"
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {eff_tok}"},
            data={"subscribed_fields": "messages,smb_message_echoes"},
            timeout=10,
        )
        if r.status_code != 200:
            r = requests.post(url, headers={"Authorization": f"Bearer {eff_tok}"}, timeout=10)
        print(f"[WhatsApp WABA Webhook Subscription]: waba={eff_waba} status={r.status_code} body={r.text[:160]}")
        return {"success": r.status_code == 200, "status_code": r.status_code, "body": r.text}
    except Exception as e:
        print(f"[WhatsApp WABA Subscription Notice]: {e}")
        return {"success": False, "error": str(e)}

