import os
import json
import base64
import hashlib
import threading
from pathlib import Path
from typing import Optional
from collections import deque
from datetime import datetime, timezone
import requests
from app.config import settings
from app.database import get_db_connection

_OUTBOUND_CLOUD_LOCK = threading.Lock()
_OUTBOUND_CLOUD_MIDS = deque(maxlen=250)
_OUTBOUND_CLOUD_SYNC_PENDING = False

FIRESTORE_PROJECT = os.getenv("FIREBASE_PROJECT_ID", "nikash-app")
FIRESTORE_API_KEY = os.getenv("FIREBASE_API_KEY", "AIzaSyDOPVHBkn08r5dfQfykwZGOPdfLVRowaIE")
FIRESTORE_BASE = f"https://firestore.googleapis.com/v1/projects/{FIRESTORE_PROJECT}/databases/(default)/documents/nikash_settings"


def _blob_doc_id(rel_path: str) -> str:
    h = hashlib.sha256(rel_path.strip().encode("utf-8")).hexdigest()[:24]
    return f"ai_blob_{h}"


def _fs_get_doc(doc_id: str) -> dict:
    try:
        url = f"{FIRESTORE_BASE}/{doc_id}?key={FIRESTORE_API_KEY}"
        r = requests.get(url, timeout=6)
        if r.status_code != 200:
            return {}
        fields = r.json().get("fields", {})
        out = {}
        for k, v in fields.items():
            if "stringValue" in v:
                out[k] = v["stringValue"]
            elif "integerValue" in v:
                out[k] = int(v["integerValue"])
        return out
    except Exception as e:
        print(f"[CloudPersistence GET Warning] {doc_id}: {e}")
        return {}


def _fs_set_doc(doc_id: str, string_fields: dict) -> bool:
    try:
        url = f"{FIRESTORE_BASE}/{doc_id}?key={FIRESTORE_API_KEY}"
        payload = {
            "fields": {
                k: {"stringValue": str(v if v is not None else "")}
                for k, v in string_fields.items()
            }
        }
        r = requests.patch(url, json=payload, timeout=8)
        return r.status_code in (200, 201)
    except Exception as e:
        print(f"[CloudPersistence SET Warning] {doc_id}: {e}")
        return False


def save_media_blob_to_cloud(rel_path: str, raw_bytes: bytes):
    """Stores small/medium uploaded images, voice notes, or videos in Firestore so they survive Render restarts."""
    if not rel_path or not raw_bytes:
        return
    if len(raw_bytes) > 650_000:
        return

    def _bg():
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        _fs_set_doc(_blob_doc_id(rel_path), {
            "path": rel_path,
            "b64": b64,
            "updatedAt": datetime.now(timezone.utc).isoformat()
        })

    threading.Thread(target=_bg, daemon=True).start()


def ensure_media_file_restored(rel_or_url: str) -> Optional[Path]:
    """If a /static/uploads/... file is missing on disk after Render restart, restores it from Firestore blob backup."""
    if not rel_or_url:
        return None
    s = str(rel_or_url).strip()
    if s.startswith("http"):
        if "/static/uploads/" in s:
            s = "/static/uploads/" + s.split("/static/uploads/", 1)[1]
        else:
            return None
    if not s.startswith("/"):
        s = "/" + s

    target_path = settings.BASE_DIR / s.lstrip("/")
    if target_path.exists() and target_path.is_file():
        return target_path

    doc = _fs_get_doc(_blob_doc_id(s))
    b64 = doc.get("b64", "")
    if b64:
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(base64.b64decode(b64))
            print(f"[CloudPersistence] Restored media file from cloud: {s}")
            return target_path
        except Exception as e:
            print(f"[CloudPersistence] Restore file failed for {s}: {e}")
    return None


def materialize_data_uri_to_file(value: str, subdir: str = "media", prefix: str = "upload") -> str:
    """Converts a data:image/... or data:audio/... URI into a served /static/uploads/... file backed up to Firestore."""
    if not value or not isinstance(value, str):
        return ""
    val = value.strip()
    if not val.startswith("data:"):
        return val
    try:
        header, b64_data = val.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").lower()
        ext = ".jpg"
        if "png" in mime:
            ext = ".png"
        elif "webp" in mime:
            ext = ".webp"
        elif "mpeg" in mime or "mp3" in mime:
            ext = ".mp3"
        elif "ogg" in mime:
            ext = ".ogg"
        elif "wav" in mime:
            ext = ".wav"
        elif "mp4" in mime:
            ext = ".mp4"
        elif "webm" in mime:
            ext = ".webm"
        raw = base64.b64decode(b64_data)
        h = hashlib.sha256(raw).hexdigest()[:12]
        out_dir = settings.UPLOADS_DIR / subdir if subdir else settings.UPLOADS_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{prefix}_{h}{ext}"
        out_path = out_dir / fname
        out_path.write_bytes(raw)
        rel_path = f"/static/uploads/{subdir}/{fname}" if subdir else f"/static/uploads/{fname}"
        save_media_blob_to_cloud(rel_path, raw)
        return rel_path
    except Exception as e:
        print(f"[CloudPersistence] Data URI decode error: {e}")
        return ""


def sync_workspace_training_to_cloud(workspace_id: int = 1):
    """Pushes active workspace training rules, FAQs, saved_media, and products snapshot to Firestore asynchronously."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return

    ws_id = int(workspace_id or 1)

    def _bg():
        conn = None
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            rules = [dict(r) for r in cur.execute(
                "SELECT title, rule_type, question_or_trigger, response_or_rule, category, is_active FROM ai_training_rules WHERE workspace_id = ? ORDER BY id ASC",
                (ws_id,)
            ).fetchall()]
            faqs = [dict(r) for r in cur.execute(
                "SELECT question, answer, category FROM faqs WHERE workspace_id = ? ORDER BY id ASC",
                (ws_id,)
            ).fetchall()]
            media = [dict(r) for r in cur.execute(
                "SELECT title, media_type, file_url, description, duration_seconds FROM saved_media WHERE workspace_id = ? ORDER BY id ASC",
                (ws_id,)
            ).fetchall()]
            products = [dict(r) for r in cur.execute(
                "SELECT name, code, price, discount_price, stock, category, description, tags, image_url, gallery_images FROM products WHERE workspace_id = ? AND is_active = 1 ORDER BY id ASC",
                (ws_id,)
            ).fetchall()]
            global_ai_row = cur.execute("SELECT value FROM settings WHERE key = 'ai_enabled'").fetchone()
            global_ai_val = str(global_ai_row[0]).strip().lower() if global_ai_row and global_ai_row[0] is not None else "true"
            blacklist_row = cur.execute("SELECT value FROM settings WHERE key = 'blacklisted_ai_numbers'").fetchone()
            blacklist_val = str(blacklist_row[0] or "") if blacklist_row else ""
            blocked_rows = cur.execute(
                "SELECT DISTINCT sender_id FROM conversations WHERE human_takeover = 1 OR admin_takeover = 1 OR ai_enabled = 0"
            ).fetchall()
            blocked_senders = [str(br[0]).strip() for br in blocked_rows if br and br[0]]

            _fs_set_doc(f"ai_agent_training_ws_{ws_id}", {
                "rules_json": json.dumps(rules, ensure_ascii=False),
                "faqs_json": json.dumps(faqs, ensure_ascii=False),
                "media_json": json.dumps(media, ensure_ascii=False),
                "products_json": json.dumps(products, ensure_ascii=False),
                "global_ai_enabled": global_ai_val,
                "blacklisted_ai_numbers": blacklist_val,
                "blocked_senders_json": json.dumps(blocked_senders, ensure_ascii=False),
                "updatedAt": datetime.now(timezone.utc).isoformat()
            })
        except Exception as e:
            print(f"[CloudPersistence Sync Warning]: {e}")
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=_bg, daemon=True).start()


def restore_workspace_training_from_cloud(workspace_id: int = 1):
    """Restores training rules, FAQs, saved media, and products from Firestore into SQLite on Render startup."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    ws_id = int(workspace_id or 1)
    doc = _fs_get_doc(f"ai_agent_training_ws_{ws_id}")
    if not doc:
        return

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # 1. Restore rules if cloud snapshot has rules
        rules_raw = doc.get("rules_json", "")
        if rules_raw:
            rules = json.loads(rules_raw)
            if isinstance(rules, list) and len(rules) > 0:
                existing_titles = set(
                    (r[0] or "").strip() for r in cur.execute("SELECT title FROM ai_training_rules WHERE workspace_id = ?", (ws_id,)).fetchall()
                )
                for r in rules:
                    t = (r.get("title") or "").strip()
                    body = (r.get("response_or_rule") or "").strip()
                    if t and body and t not in existing_titles:
                        cur.execute("""
                            INSERT INTO ai_training_rules (title, rule_type, question_or_trigger, response_or_rule, category, is_active, workspace_id)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (
                            t, r.get("rule_type", "instruction"), r.get("question_or_trigger", ""),
                            body, r.get("category", "General"), int(r.get("is_active", 1)), ws_id
                        ))
                        existing_titles.add(t)

        # 2. Restore FAQs
        faqs_raw = doc.get("faqs_json", "")
        if faqs_raw:
            faqs = json.loads(faqs_raw)
            if isinstance(faqs, list) and len(faqs) > 0:
                existing_qs = set(
                    (r[0] or "").strip() for r in cur.execute("SELECT question FROM faqs WHERE workspace_id = ?", (ws_id,)).fetchall()
                )
                for f in faqs:
                    q = (f.get("question") or "").strip()
                    a = (f.get("answer") or "").strip()
                    if q and a and q not in existing_qs:
                        cur.execute("INSERT INTO faqs (question, answer, category, workspace_id) VALUES (?, ?, ?, ?)",
                                    (q, a, f.get("category", "General"), ws_id))
                        existing_qs.add(q)

        # 3. Restore Saved Media & materialize missing files
        media_raw = doc.get("media_json", "")
        if media_raw:
            media_list = json.loads(media_raw)
            if isinstance(media_list, list):
                existing_urls = set(
                    (r[0] or "").strip() for r in cur.execute("SELECT file_url FROM saved_media WHERE workspace_id = ?", (ws_id,)).fetchall()
                )
                for m in media_list:
                    f_url = (m.get("file_url") or "").strip()
                    if not f_url:
                        continue
                    ensure_media_file_restored(f_url)
                    if f_url not in existing_urls:
                        cur.execute("""
                            INSERT INTO saved_media (title, media_type, file_url, description, duration_seconds, workspace_id)
                            VALUES (?, ?, ?, ?, ?, ?)
                        """, (
                            m.get("title", "Saved Media"), m.get("media_type", "image"), f_url,
                            m.get("description", ""), int(m.get("duration_seconds", 0) or 0), ws_id
                        ))
                        existing_urls.add(f_url)

        # 4. Restore Products & materialize product images
        prods_raw = doc.get("products_json", "")
        if prods_raw:
            prods = json.loads(prods_raw)
            if isinstance(prods, list):
                for p in prods:
                    code = (p.get("code") or "").strip()
                    name = (p.get("name") or "").strip()
                    if not name or not code:
                        continue
                    img_url = p.get("image_url") or ""
                    if img_url:
                        ensure_media_file_restored(img_url)
                    g_imgs = p.get("gallery_images") or "[]"
                    try:
                        parsed_g = json.loads(g_imgs) if isinstance(g_imgs, str) else g_imgs
                        if isinstance(parsed_g, list):
                            for gi in parsed_g:
                                u = gi.get("url") if isinstance(gi, dict) else str(gi)
                                if u:
                                    ensure_media_file_restored(u)
                    except Exception:
                        pass
                    row = cur.execute("SELECT id FROM products WHERE code = ?", (code,)).fetchone()
                    if not row:
                        cur.execute("""
                            INSERT INTO products (workspace_id, name, code, price, discount_price, stock, category, description, tags, image_url, gallery_images, is_active)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """, (
                            ws_id, name, code, float(p.get("price") or 0), p.get("discount_price"),
                            int(p.get("stock") or 10), p.get("category", "General"), p.get("description", ""),
                            p.get("tags", ""), img_url, g_imgs if isinstance(g_imgs, str) else json.dumps(g_imgs)
                        ))
                    else:
                        cur.execute("""
                            UPDATE products SET name=?, price=?, discount_price=?, stock=?, category=?, description=?, tags=?,
                            image_url=COALESCE(NULLIF(?, ''), image_url),
                            gallery_images=COALESCE(NULLIF(?, '[]'), gallery_images)
                            WHERE id=?
                        """, (
                            name, float(p.get("price") or 0), p.get("discount_price"),
                            int(p.get("stock") or 10), p.get("category", "General"), p.get("description", ""),
                            p.get("tags", ""), img_url, g_imgs if isinstance(g_imgs, str) else json.dumps(g_imgs), row[0]
                        ))

        # 5. Restore Global Agent Offline / Online Master Switch & Blocked Customers
        if "global_ai_enabled" in doc and doc.get("global_ai_enabled") is not None:
            g_val = "false" if str(doc.get("global_ai_enabled")).strip().lower() == "false" else "true"
            cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ai_enabled', ?)", (g_val,))
            try:
                cur.execute("UPDATE workspaces SET ai_enabled = ? WHERE id = ?", (0 if g_val == "false" else 1, ws_id))
            except Exception:
                pass

        if "blacklisted_ai_numbers" in doc and doc.get("blacklisted_ai_numbers") is not None:
            bl_val = str(doc.get("blacklisted_ai_numbers") or "")
            cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('blacklisted_ai_numbers', ?)", (bl_val,))

        b_senders_raw = doc.get("blocked_senders_json", "")
        if b_senders_raw:
            try:
                b_senders = json.loads(b_senders_raw)
                if isinstance(b_senders, list):
                    for sid in b_senders:
                        clean_sid = str(sid or "").strip()
                        if not clean_sid:
                            continue
                        cur.execute("""
                            UPDATE conversations
                            SET human_takeover = 1, admin_takeover = 1, ai_enabled = 0,
                                takeover_by = COALESCE(takeover_by, 'admin_ui'),
                                takeover_reason = COALESCE(takeover_reason, 'manual_block')
                            WHERE sender_id = ? AND (workspace_id = ? OR workspace_id IS NULL)
                        """, (clean_sid, ws_id))
            except Exception:
                pass

        conn.commit()
        print(f"[CloudPersistence] Restored workspace {ws_id} training, FAQs, media, products & block/offline states from Firestore.")
    except Exception as e:
        print(f"[CloudPersistence Restore Warning]: {e}")
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    # Also restore recent AI outbound message IDs so Render restarts never confuse AI's own replies with human admin replies
    try:
        outbound_doc = _fs_get_doc(f"ai_outbound_cache_ws_{ws_id}")
        mids_raw = outbound_doc.get("mids_json", "")
        if mids_raw:
            items = json.loads(mids_raw)
            if isinstance(items, list) and items:
                conn_m = get_db_connection()
                try:
                    cur_m = conn_m.cursor()
                    with _OUTBOUND_CLOUD_LOCK:
                        for it in items[-250:]:
                            ch = str(it.get("c") or "facebook")
                            mid = str(it.get("id") or "").strip()
                            if mid:
                                cur_m.execute("""
                                    INSERT OR IGNORE INTO processed_webhook_events (channel, event_id, workspace_id, direction, sender_role)
                                    VALUES (?, ?, ?, 'OUTBOUND', 'AI')
                                """, (ch, mid, ws_id))
                                if not any(x.get("id") == mid for x in _OUTBOUND_CLOUD_MIDS):
                                    _OUTBOUND_CLOUD_MIDS.append({"c": ch, "id": mid})
                    conn_m.commit()
                    print(f"[CloudPersistence] Restored {len(items)} outbound AI message IDs for workspace {ws_id}.")
                finally:
                    conn_m.close()
    except Exception as e:
        print(f"[CloudPersistence Outbound Cache Warning]: {e}")


def record_outbound_ai_to_cloud(channel: str, message_id: str, workspace_id: int = 1):
    """Persists recent AI-sent message IDs in Firestore asynchronously (debounced 2s) across ephemeral Render restarts."""
    if os.getenv("PYTEST_CURRENT_TEST") or not message_id:
        return
    clean_mid = str(message_id).strip()
    clean_ch = str(channel or "facebook").strip().lower()
    ws_id = int(workspace_id or 1)

    with _OUTBOUND_CLOUD_LOCK:
        if any(x.get("id") == clean_mid for x in _OUTBOUND_CLOUD_MIDS):
            return
        _OUTBOUND_CLOUD_MIDS.append({"c": clean_ch, "id": clean_mid})
        global _OUTBOUND_CLOUD_SYNC_PENDING
        if _OUTBOUND_CLOUD_SYNC_PENDING:
            return
        _OUTBOUND_CLOUD_SYNC_PENDING = True

    def _flush():
        global _OUTBOUND_CLOUD_SYNC_PENDING
        import time as _t
        _t.sleep(2.0)
        with _OUTBOUND_CLOUD_LOCK:
            snapshot = list(_OUTBOUND_CLOUD_MIDS)
            _OUTBOUND_CLOUD_SYNC_PENDING = False
        _fs_set_doc(f"ai_outbound_cache_ws_{ws_id}", {
            "mids_json": json.dumps(snapshot, ensure_ascii=False),
            "updatedAt": datetime.now(timezone.utc).isoformat()
        })

    threading.Thread(target=_flush, daemon=True).start()
