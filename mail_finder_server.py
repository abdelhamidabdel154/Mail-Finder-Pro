#!/usr/bin/env python3
"""
Mail Finder Pro - Backend Server
IMAP search across multiple Gmail accounts with SSE streaming
"""

import json
import threading
import queue
import imaplib
import email
import email.header
import email.utils
import time
import re
import uuid
import ssl
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from email.header import decode_header

# ── In-memory store ──────────────────────────────────────────────────────────
accounts = {}          # {id: {id, email, password, label, status, error}}
search_sessions = {}   # {session_id: {queue, stop_event, thread}}

# ── IMAP helpers ─────────────────────────────────────────────────────────────


def normalize_credentials(email, password):
    """Normalize mailbox credentials so IMAP logins work with pasted app passwords."""
    if not isinstance(email, str):
        email = ""
    if not isinstance(password, str):
        password = ""
    normalized_email = email.strip()
    normalized_password = password.strip()
    normalized_password = "".join(ch for ch in normalized_password if not ch.isspace())
    return normalized_email, normalized_password


FOLDER_MAP = {
    "inbox":      ["INBOX"],
    "spam":       ["[Gmail]/Spam", "Spam", "Junk"],
    "promotions": ["[Gmail]/Promotions", "[Gmail]/Categories/Promotions"],
    "social":     ["[Gmail]/Social", "[Gmail]/Categories/Social"],
    "sent":       ["[Gmail]/Sent Mail", "Sent"],
    "all":        ["[Gmail]/All Mail"],
}

def decode_str(s):
    if not s:
        return ""
    parts = decode_header(s)
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            try:
                decoded.append(part.decode(charset or "utf-8", errors="replace"))
            except Exception:
                decoded.append(part.decode("utf-8", errors="replace"))
        else:
            decoded.append(str(part))
    return "".join(decoded)

def connect_imap(acc):
    ctx = ssl.create_default_context()
    M = imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=ctx)
    email_addr, password = normalize_credentials(acc.get("email", ""), acc.get("password", ""))
    M.login(email_addr, password)
    return M


def delete_message_from_mailbox(acc, message_uid, folder_name, imap_client=None):
    """Delete a message from the mailbox via IMAP UID STORE + EXPUNGE."""
    try:
        client = imap_client or connect_imap(acc)
        client.select(folder_name, readonly=False)
        client.uid("STORE", str(message_uid), "+FLAGS", "(\\Deleted)")
        client.expunge()
        if imap_client is None:
            client.logout()
        return True, None
    except Exception as e:
        return False, str(e)


def test_account(acc):
    try:
        M = connect_imap(acc)
        M.logout()
        return True, None
    except imaplib.IMAP4.error as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)

def list_folders(acc):
    try:
        M = connect_imap(acc)
        typ, data = M.list()
        folders = []
        for item in data:
            if item:
                parts = item.decode().split(' "/" ')
                if len(parts) >= 2:
                    folders.append(parts[-1].strip().strip('"'))
        M.logout()
        return folders
    except Exception:
        return []

def parse_auth_headers(msg):
    """Extract SPF/DKIM/DMARC from Authentication-Results header."""
    result = {"spf": "none", "dkim": "none", "dmarc": "none", "raw": ""}
    auth_results = msg.get("Authentication-Results", "") or msg.get("ARC-Authentication-Results", "")
    if not auth_results:
        return result
    result["raw"] = auth_results[:500]
    spf_m = re.search(r'spf=(\w+)', auth_results, re.I)
    dkim_m = re.search(r'dkim=(\w+)', auth_results, re.I)
    dmarc_m = re.search(r'dmarc=(\w+)', auth_results, re.I)
    if spf_m:   result["spf"]   = spf_m.group(1).lower()
    if dkim_m:  result["dkim"]  = dkim_m.group(1).lower()
    if dmarc_m: result["dmarc"] = dmarc_m.group(1).lower()
    return result

def get_body_preview(msg, max_len=300):
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = str(part.get("Content-Disposition", ""))
            if ct == "text/plain" and "attachment" not in cd:
                try:
                    body = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace")
                    break
                except Exception:
                    pass
    else:
        try:
            body = msg.get_payload(decode=True).decode(
                msg.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            pass
    body = re.sub(r'\s+', ' ', body).strip()
    return body[:max_len] + ("…" if len(body) > max_len else "")

def build_imap_query(params):
    """Build IMAP SEARCH criteria from search params."""
    criteria = []
    subject  = params.get("subject", "").strip()
    from_    = params.get("from", "").strip()
    keywords = params.get("keywords", "").strip()
    since    = params.get("since", "").strip()     # e.g. "30" = last 30 min
    before   = params.get("before", "").strip()    # date string
    after    = params.get("after", "").strip()     # date string

    if subject:
        criteria += ["SUBJECT", f'"{subject}"']
    if from_:
        criteria += ["FROM", f'"{from_}"']
    if keywords:
        criteria += ["TEXT", f'"{keywords}"']
    if since:
        try:
            minutes = int(since)
            dt = datetime.utcnow() - timedelta(minutes=minutes)
            imap_date = dt.strftime("%d-%b-%Y")
            criteria += ["SINCE", imap_date]
        except ValueError:
            pass
    if after:
        try:
            dt = datetime.strptime(after, "%Y-%m-%d")
            criteria += ["SINCE", dt.strftime("%d-%b-%Y")]
        except ValueError:
            pass
    if before:
        try:
            dt = datetime.strptime(before, "%Y-%m-%d")
            criteria += ["BEFORE", dt.strftime("%d-%b-%Y")]
        except ValueError:
            pass
    if not criteria:
        criteria = ["ALL"]
    return " ".join(criteria) if criteria else "ALL"

def search_folder(M, folder_name, imap_query, stop_event, result_queue, acc, folder_label):
    try:
        typ, _ = M.select(f'"{folder_name}"', readonly=True)
        if typ != "OK":
            return
        typ, data = M.uid("SEARCH", None, imap_query)
        if typ != "OK" or not data[0]:
            return
        ids = data[0].split()
        # Fetch newest first, limit to 50 per folder
        ids = ids[::-1][:50]
        for uid in ids:
            if stop_event.is_set():
                return
            try:
                uid_value = uid.decode() if isinstance(uid, bytes) else str(uid)
                typ, msg_data = M.uid("FETCH", uid_value, "(RFC822)")
                if typ != "OK":
                    continue
                raw = msg_data[0][1]
                msg = email.message_from_bytes(raw)
                date_str = msg.get("Date", "")
                try:
                    ts = email.utils.parsedate_to_datetime(date_str).isoformat()
                except Exception:
                    ts = ""
                auth = parse_auth_headers(msg)
                result = {
                    "id": str(uuid.uuid4()),
                    "account_id": acc["id"],
                    "account_email": acc["email"],
                    "account_label": acc.get("label", acc["email"]),
                    "folder": folder_label,
                    "folder_raw": folder_name,
                    "subject": decode_str(msg.get("Subject", "(no subject)")),
                    "from": decode_str(msg.get("From", "")),
                    "to": decode_str(msg.get("To", "")),
                    "date": ts,
                    "date_raw": date_str,
                    "preview": get_body_preview(msg),
                    "spf": auth["spf"],
                    "dkim": auth["dkim"],
                    "dmarc": auth["dmarc"],
                    "auth_raw": auth["raw"],
                    "message_id": msg.get("Message-ID", ""),
                    "message_uid": uid_value,
                }
                result_queue.put(("result", result))
            except Exception:
                pass
    except Exception:
        pass

def run_search(session_id, params, stop_event, result_queue):
    """Run parallel search across all accounts and requested folders."""
    folder_filter = params.get("folder", "all")  # inbox|spam|promotions|social|all
    imap_query    = build_imap_query(params)

    # Determine which Gmail folders to search
    if folder_filter == "all":
        target_folders = [
            ("[Gmail]/All Mail", "All Mail"),
        ]
    elif folder_filter in FOLDER_MAP:
        target_folders = [(f, folder_filter.title()) for f in FOLDER_MAP[folder_filter]]
    else:
        target_folders = [("INBOX", "Inbox")]

    threads = []
    active_accs = [a for a in accounts.values() if a.get("status") == "connected"]

    if not active_accs:
        result_queue.put(("error", "No connected accounts. Please add a Gmail account first."))
        result_queue.put(("done", None))
        return

    result_queue.put(("info", f"Searching {len(active_accs)} account(s) in parallel…"))

    def search_account(acc):
        try:
            M = connect_imap(acc)
            result_queue.put(("account_start", {"email": acc["email"], "label": acc.get("label", acc["email"])}))

            # Try each candidate folder name
            found_folder = False
            if folder_filter == "all":
                # Try All Mail first, fall back to INBOX
                for folder_name, folder_label in [("[Gmail]/All Mail", "All Mail"), ("INBOX", "Inbox")]:
                    if stop_event.is_set():
                        break
                    search_folder(M, folder_name, imap_query, stop_event, result_queue, acc, folder_label)
                    found_folder = True
                    break
            else:
                for folder_name in FOLDER_MAP.get(folder_filter, ["INBOX"]):
                    if stop_event.is_set():
                        break
                    typ, _ = M.select(f'"{folder_name}"', readonly=True)
                    if typ == "OK":
                        search_folder(M, folder_name, imap_query, stop_event, result_queue, acc, folder_filter.title())
                        found_folder = True
                        break
                if not found_folder:
                    search_folder(M, "INBOX", imap_query, stop_event, result_queue, acc, "Inbox")

            M.logout()
            result_queue.put(("account_done", {"email": acc["email"]}))
        except Exception as e:
            result_queue.put(("account_error", {"email": acc["email"], "error": str(e)}))

    for acc in active_accs:
        if stop_event.is_set():
            break
        t = threading.Thread(target=search_account, args=(acc,), daemon=True)
        threads.append(t)
        t.start()

    for t in threads:
        t.join(timeout=60)

    result_queue.put(("done", None))

def run_monitor(session_id, params, stop_event, result_queue):
    """Monitor mode: poll for new emails every 15s for duration minutes."""
    duration_min = int(params.get("duration", 5))
    end_time = time.time() + duration_min * 60
    seen_ids = set()
    count = 0

    result_queue.put(("monitor_start", {"duration": duration_min}))
    imap_query = build_imap_query(params)

    active_accs = [a for a in accounts.values() if a.get("status") == "connected"]
    if not active_accs:
        result_queue.put(("error", "No connected accounts."))
        result_queue.put(("done", None))
        return

    while time.time() < end_time and not stop_event.is_set():
        remaining = int(end_time - time.time())
        result_queue.put(("monitor_tick", {"remaining": remaining, "captured": count}))

        def check_account(acc):
            nonlocal count
            try:
                M = connect_imap(acc)
                # Always search INBOX for monitor mode
                typ, _ = M.select("INBOX", readonly=True)
                if typ != "OK":
                    M.logout()
                    return
                # Search last 10 minutes to catch new mail
                since_dt = datetime.utcnow() - timedelta(minutes=10)
                q = f'SINCE "{since_dt.strftime("%d-%b-%Y")}"'
                if params.get("subject"):
                    q += f' SUBJECT "{params["subject"]}"'
                if params.get("keywords"):
                    q += f' TEXT "{params["keywords"]}"'

                typ, data = M.uid("SEARCH", None, q)
                if typ == "OK" and data[0]:
                    ids = data[0].split()
                    for uid in ids[-20:]:
                        uid_value = uid.decode() if isinstance(uid, bytes) else str(uid)
                        key = f'{acc["id"]}:{uid_value}'
                        if key in seen_ids:
                            continue
                        seen_ids.add(key)
                        try:
                            typ2, msg_data = M.uid("FETCH", uid_value, "(RFC822)")
                            if typ2 != "OK":
                                continue
                            msg = email.message_from_bytes(msg_data[0][1])
                            date_str = msg.get("Date", "")
                            try:
                                ts = email.utils.parsedate_to_datetime(date_str).isoformat()
                            except Exception:
                                ts = ""
                            auth = parse_auth_headers(msg)
                            result = {
                                "id": str(uuid.uuid4()),
                                "account_id": acc["id"],
                                "account_email": acc["email"],
                                "account_label": acc.get("label", acc["email"]),
                                "folder": "Inbox",
                                "subject": decode_str(msg.get("Subject", "(no subject)")),
                                "from": decode_str(msg.get("From", "")),
                                "to": decode_str(msg.get("To", "")),
                                "date": ts,
                                "preview": get_body_preview(msg),
                                "spf": auth["spf"],
                                "dkim": auth["dkim"],
                                "dmarc": auth["dmarc"],
                                "message_uid": uid_value,
                                "is_new": True,
                            }
                            count += 1
                            result_queue.put(("result", result))
                        except Exception:
                            pass
                M.logout()
            except Exception as e:
                result_queue.put(("account_error", {"email": acc["email"], "error": str(e)}))

        check_threads = []
        for acc in active_accs:
            t = threading.Thread(target=check_account, args=(acc,), daemon=True)
            check_threads.append(t)
            t.start()
        for t in check_threads:
            t.join(timeout=30)

        if not stop_event.is_set():
            time.sleep(15)

    result_queue.put(("monitor_done", {"captured": count}))
    result_queue.put(("done", None))

# ── HTTP Handler ─────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # suppress default logging

    def send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_cors()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path   = parsed.path
        qs     = parse_qs(parsed.query)

        if path == "/":
            self._serve_frontend()
        elif path == "/api/accounts":
            self._json(list(accounts.values()))
        elif path == "/api/messages/delete":
            self._delete_message(qs)
        elif path == "/api/search/stream":
            self._sse_search(qs, mode="search")
        elif path == "/api/monitor/stream":
            self._sse_search(qs, mode="monitor")
        elif path == "/api/status":
            self._json({"ok": True, "accounts": len(accounts)})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        path   = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body   = json.loads(self.rfile.read(length)) if length else {}

        if path == "/api/accounts":
            self._add_account(body)
        elif path == "/api/messages/delete":
            self._delete_message(body)
        elif path == "/api/accounts/test":
            self._test_account(body)
        elif path.startswith("/api/accounts/") and path.endswith("/delete"):
            acc_id = path.split("/")[3]
            if acc_id in accounts:
                del accounts[acc_id]
            self._json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path   = parsed.path
        if path.startswith("/api/accounts/"):
            acc_id = path.split("/")[3]
            if acc_id in accounts:
                del accounts[acc_id]
            self._json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    def _delete_message(self, body):
        try:
            account_id = body.get("account_id") or body.get("account")
            message_uid = body.get("message_uid")
            folder_name = body.get("folder") or "INBOX"
            account = accounts.get(account_id)
            if not account or message_uid is None:
                self._json({"ok": False, "error": "Missing account or message reference"}, status=400)
                return
            ok, err = delete_message_from_mailbox(account, message_uid, folder_name)
            if ok:
                self._json({"ok": True})
            else:
                self._json({"ok": False, "error": err}, status=500)
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, status=500)

    def _json(self, data, status=200):
        try:
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_cors()
            self.send_header("Content-Length", len(body))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _add_account(self, body):
        acc_id = str(uuid.uuid4())
        email, password = normalize_credentials(body.get("email", ""), body.get("password", ""))
        acc = {
            "id": acc_id,
            "email": email,
            "password": password,
            "label": body.get("label", "").strip() or email,
            "status": "testing",
            "error": None,
        }
        accounts[acc_id] = acc
        # Test in background
        def do_test():
            ok, err = test_account(acc)
            accounts[acc_id]["status"] = "connected" if ok else "error"
            accounts[acc_id]["error"] = err
        threading.Thread(target=do_test, daemon=True).start()
        self._json(acc)

    def _test_account(self, body):
        email, password = normalize_credentials(body.get("email", ""), body.get("password", ""))
        acc = {
            "id": "test",
            "email": email,
            "password": password,
        }
        ok, err = test_account(acc)
        self._json({"ok": ok, "error": err})

    def _sse_search(self, qs, mode="search"):
        params = {k: v[0] for k, v in qs.items()}
        result_queue = queue.Queue()
        stop_event   = threading.Event()
        session_id   = str(uuid.uuid4())

        if mode == "monitor":
            t = threading.Thread(target=run_monitor, args=(session_id, params, stop_event, result_queue), daemon=True)
        else:
            t = threading.Thread(target=run_search, args=(session_id, params, stop_event, result_queue), daemon=True)
        t.start()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_cors()
        self.end_headers()

        try:
            while True:
                try:
                    event_type, data = result_queue.get(timeout=30)
                except queue.Empty:
                    # Send heartbeat
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue

                payload = json.dumps({"type": event_type, "data": data})
                msg = f"data: {payload}\n\n".encode()
                self.wfile.write(msg)
                self.wfile.flush()

                if event_type == "done":
                    break
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stop_event.set()

    def _serve_frontend(self):
        try:
            frontend_path = Path(__file__).with_name("mail_finder_frontend.html")
            with frontend_path.open("rb") as f:
                html = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", len(html))
            self.end_headers()
            self.wfile.write(html)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Frontend not found")


if __name__ == "__main__":
    PORT = 7842
    server = HTTPServer(("0.0.0.0", PORT), Handler)
    print(f"✉️  Mail Finder Pro running at http://localhost:{PORT}")
    print("   Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
