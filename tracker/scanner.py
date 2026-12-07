"""IMAP scanning of connected inboxes, plus a nightly background scan."""
import base64
import hashlib
import imaplib
import os
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

from . import db, ledger
from .parser import parse_message

IMAP_PRESETS = {
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "msn.com": "outlook.office365.com",
    "yahoo.com": "imap.mail.yahoo.com",
    "icloud.com": "imap.mail.me.com",
    "me.com": "imap.mail.me.com",
    "aol.com": "imap.aol.com",
}

# Subject words that order / shipping / delivery / cancel emails use.
SUBJECT_TERMS = ["order", "shipped", "delivered", "arrived", "on its way", "on the way",
                 "out for delivery", "pickup", "pick up", "cancel", "arrives", "purchase", "package"]

SCAN_DAYS = int(os.environ.get("SCAN_DAYS", "120"))
NIGHTLY_HOUR = int(os.environ.get("NIGHTLY_SCAN_HOUR", "3"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "America/New_York"))
_scan_lock = threading.Lock()


def _fernet():
    secret = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def encrypt(s):
    return _fernet().encrypt(s.encode()).decode()


def decrypt(s):
    return _fernet().decrypt(s.encode()).decode()


def guess_host(email_addr):
    dom = email_addr.split("@")[-1].lower()
    return IMAP_PRESETS.get(dom, "imap." + dom)


def _or_search(terms):
    # IMAP OR is binary: OR a (OR b (OR c d))
    if len(terms) == 1:
        return f'SUBJECT "{terms[0]}"'
    return f'OR SUBJECT "{terms[0]}" ({_or_search(terms[1:])})'


def test_login(host, port, email_addr, password):
    M = imaplib.IMAP4_SSL(host, int(port), timeout=30)
    try:
        M.login(email_addr, password)
    finally:
        try:
            M.logout()
        except Exception:
            pass


def scan_account(acc, days=None, log=None):
    log = log if log is not None else []
    pw = decrypt(acc["password_enc"])
    M = imaplib.IMAP4_SSL(acc["imap_host"], int(acc["imap_port"]), timeout=60)
    found = applied = 0
    try:
        M.login(acc["email"], pw)
        folder = acc["folder"] or "INBOX"
        typ, _ = M.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Can't open folder {folder}")
        if days is None:
            if acc["last_scan_at"]:
                since_dt = datetime.fromisoformat(acc["last_scan_at"]) - timedelta(days=3)
            else:
                since_dt = datetime.now(timezone.utc) - timedelta(days=SCAN_DAYS)
        else:
            since_dt = datetime.now(timezone.utc) - timedelta(days=int(days))
        since = since_dt.strftime("%d-%b-%Y")
        typ, data = M.uid("SEARCH", None, f"(SINCE {since} ({_or_search(SUBJECT_TERMS)}))")
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        events = []
        for uid in uids:
            key = f"{acc['id']}:{folder}:{uid.decode()}"
            if db.one("SELECT 1 AS x FROM processed_messages WHERE message_key = ?", (key,)):
                continue
            typ, msgdata = M.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next((p[1] for p in msgdata if isinstance(p, tuple)), None) if typ == "OK" else None
            if not raw:
                continue
            try:
                ev = parse_message(raw)
            except Exception as e:  # one bad email shouldn't stop the scan
                log.append(f"parse error uid {uid.decode()}: {e}")
                ev = None
            if ev and ev.get("message_id") and db.one(
                "SELECT 1 AS x FROM processed_messages WHERE message_key = ?", ("mid:" + ev["message_id"],)
            ):
                ev = None  # same email already seen via another account/folder
            events.append((key, ev))
        # oldest first so confirmations land before shipping/delivery updates
        events.sort(key=lambda kv: (kv[1] or {}).get("order_date") or "")
        for key, ev in events:
            db.ex(
                "INSERT INTO processed_messages (message_key, account_id, kind, retailer, order_number, subject, processed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, acc["id"], ev and ev["kind"], ev and ev["retailer"], ev and ev["order_number"], ev and ev["subject"][:300], ledger.now()),
            )
            if ev:
                found += 1
                if ev.get("message_id"):
                    db.ex(
                        "INSERT INTO processed_messages (message_key, account_id, kind, processed_at) VALUES (?, ?, ?, ?)",
                        ("mid:" + ev["message_id"], acc["id"], "dup-guard", ledger.now()),
                    )
                ledger.apply_event(ev, account_email=acc["email"])
                applied += 1
            db.commit()
        db.ex("UPDATE accounts SET last_scan_at = ?, last_error = NULL WHERE id = ?", (ledger.now(), acc["id"]))
        db.commit()
        log.append(f"{acc['email']}: checked {len(uids)} emails, {applied} order updates")
    except Exception as e:
        db.rollback()
        db.ex("UPDATE accounts SET last_error = ? WHERE id = ?", (str(e)[:500], acc["id"]))
        db.commit()
        log.append(f"{acc['email']}: ERROR {e}")
        traceback.print_exc()
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return found


def scan_all(days=None):
    if not _scan_lock.acquire(blocking=False):
        return ["A scan is already running"]
    try:
        log = []
        for acc in db.q("SELECT * FROM accounts ORDER BY id"):
            scan_account(acc, days=days, log=log)
        db.kv_set("last_scan_at", ledger.now())
        db.commit()
        return log
    finally:
        _scan_lock.release()


def _nightly_loop():
    while True:
        try:
            local = datetime.now(TZ)
            today = local.date().isoformat()
            if local.hour >= NIGHTLY_HOUR and db.kv_get("nightly_done") != today:
                db.kv_set("nightly_done", today)
                db.commit()
                scan_all()
        except Exception:
            traceback.print_exc()
        time.sleep(600)


def start_nightly():
    if os.environ.get("DISABLE_NIGHTLY") == "1":
        return
    t = threading.Thread(target=_nightly_loop, daemon=True, name="nightly-scan")
    t.start()
