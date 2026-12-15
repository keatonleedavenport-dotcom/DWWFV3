#!/usr/bin/env python3
"""DWWF Scorecard-Mania! standalone server.

Zero dependencies: Python 3.9+ standard library only.
Stores everything in one SQLite file. Players need no account; the host signs in
with the ADMIN_PASSWORD to add matches, enter results and archive events.

Environment variables:
  ADMIN_PASSWORD  host password (if unset, one is generated and saved in DATA_DIR)
  DATA_DIR        where the database lives (default ./data). Must be persistent.
  PORT            port to listen on (default 8000)
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE / "data"))
PORT = int(os.environ.get("PORT", "8000"))
INDEX = BASE / "public" / "index.html"

DATA_DIR.mkdir(parents=True, exist_ok=True)

# ---------- secrets ----------
def _persisted(name, make):
    p = DATA_DIR / name
    if p.exists():
        return p.read_text().strip()
    v = make()
    p.write_text(v + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return v

SECRET = _persisted("secret.key", lambda: secrets.token_hex(32)).encode()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
if not ADMIN_PASSWORD:
    ADMIN_PASSWORD = _persisted("admin_password.txt", lambda: secrets.token_urlsafe(9))
    print(f"[dwwf] No ADMIN_PASSWORD set. Host password (saved in {DATA_DIR}/admin_password.txt): {ADMIN_PASSWORD}")

# ---------- storage ----------
COLLECTIONS = ("matches", "picks", "archive", "settings")
ADMIN_ONLY = {"matches", "archive", "settings"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
MAX_DOC = 256 * 1024
MAX_IMAGE = 5 * 1024 * 1024

LOCK = threading.RLock()
DB = sqlite3.connect(DATA_DIR / "dwwf.sqlite3", check_same_thread=False)
DB.execute("PRAGMA journal_mode=WAL")
DB.execute("CREATE TABLE IF NOT EXISTS docs (coll TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (coll, id))")
DB.execute("CREATE TABLE IF NOT EXISTS blobs (id TEXT PRIMARY KEY, type TEXT NOT NULL, data BLOB NOT NULL)")
DB.commit()

STATE = {c: {} for c in COLLECTIONS}
for coll, did, data in DB.execute("SELECT coll, id, data FROM docs"):
    if coll in STATE:
        STATE[coll][did] = json.loads(data)
VERSION = str(int(time.time() * 1000))


def bump():
    global VERSION
    v = int(time.time() * 1000)
    if str(v) <= VERSION:
        v = int(VERSION) + 1
    VERSION = str(v)


def put_doc(coll, did, data):
    with LOCK:
        STATE[coll][did] = data
        DB.execute("INSERT OR REPLACE INTO docs (coll, id, data) VALUES (?,?,?)", (coll, did, json.dumps(data)))
        DB.commit()
        bump()


def delete_doc(coll, did):
    with LOCK:
        STATE[coll].pop(did, None)
        DB.execute("DELETE FROM docs WHERE coll=? AND id=?", (coll, did))
        if coll == "matches":  # drop the match's picks too
            for pid in [k for k, v in STATE["picks"].items() if v.get("matchId") == did]:
                STATE["picks"].pop(pid, None)
                DB.execute("DELETE FROM docs WHERE coll='picks' AND id=?", (pid,))
        DB.commit()
        bump()


# ---------- auth ----------
def make_token():
    exp = str(int(time.time()) + 30 * 86400)
    sig = hmac.new(SECRET, exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def valid_token(tok):
    try:
        exp, sig = tok.split(".", 1)
        good = hmac.new(SECRET, exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:
        return False


# ---------- rate limits ----------
HITS = defaultdict(deque)


def limited(key, limit, window):
    now = time.time()
    q = HITS[key]
    while q and q[0] < now - window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


# ---------- pick validation ----------
PICK_KEYS = {"matchId", "name", "choice", "fall", "interference", "makes", "takes", "blood", "table"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.strip().lower()).strip("-")[:40]


class Reject(Exception):
    def __init__(self, status, msg):
        self.status, self.msg = status, msg


def validate_pick(did, d):
    if not isinstance(d, dict) or set(d) - PICK_KEYS:
        raise Reject(400, "bad pick")
    mid, name = d.get("matchId"), d.get("name")
    if not isinstance(mid, str) or not isinstance(name, str):
        raise Reject(400, "bad pick")
    name = name.strip()
    if not 1 <= len(name) <= 30 or not slug(name):
        raise Reject(400, "bad name")
    if did != f"{mid}_{slug(name)}":
        raise Reject(400, "bad id")
    m = STATE["matches"].get(mid)
    if not m or m.get("archived"):
        raise Reject(404, "no such match")
    if m.get("locked") or m.get("winner"):
        raise Reject(409, "picks are closed")
    out = {"matchId": mid, "name": name}
    for k, v in d.items():
        if k in ("matchId", "name"):
            continue
        if v is not None and not isinstance(v, bool) and not (isinstance(v, str) and len(v) <= 60):
            raise Reject(400, "bad value")
        out[k] = v
    ch = out.get("choice")
    if isinstance(ch, str) and ch not in (m.get("options") or []):
        raise Reject(400, "bad choice")
    return out


# ---------- http ----------
IMG_SIG = [(b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif")]


def sniff_image(b):
    for sig, t in IMG_SIG:
        if b.startswith(sig):
            return t
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "dwwf"
    sys_version = ""

    def log_message(self, fmt, *a):
        pass

    # helpers
    def ip(self):
        xf = self.headers.get("X-Forwarded-For")
        return xf.split(",")[0].strip() if xf else self.client_address[0]

    def send(self, status, body=b"", ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, obj):
        self.send(status, json.dumps(obj).encode(), extra={"Cache-Control": "no-store"})

    def body(self, limit):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise Reject(400, "bad length")
        if n > limit:
            raise Reject(413, "too large")
        return self.rfile.read(n)

    def json_body(self):
        try:
            return json.loads(self.body(MAX_DOC) or b"null")
        except ValueError:
            raise Reject(400, "bad json")

    def is_admin(self):
        h = self.headers.get("Authorization", "")
        return h.startswith("Bearer ") and valid_token(h[7:])

    # routing
    def handle_any(self):
        try:
            self.route()
        except Reject as e:
            self.json(e.status, {"error": e.msg})
        except Exception:
            self.json(500, {"error": "server error"})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = handle_any

    def route(self):
        u = urlparse(self.path)
        p, m = u.path, self.command
        if m in ("GET", "HEAD") and p in ("/", "/index.html"):
            return self.send(200, INDEX.read_bytes(), "text/html; charset=utf-8", {"Cache-Control": "no-cache"})
        if m in ("GET", "HEAD") and p == "/healthz":
            return self.json(200, {"ok": True})
        if m in ("GET", "HEAD") and p.startswith("/uploads/"):
            bid = p[9:]
            if not re.fullmatch(r"[0-9a-f]{32}", bid):
                raise Reject(404, "not found")
            with LOCK:
                row = DB.execute("SELECT type, data FROM blobs WHERE id=?", (bid,)).fetchone()
            if not row:
                raise Reject(404, "not found")
            return self.send(200, row[1], row[0], {"Cache-Control": "public, max-age=31536000, immutable"})
        if p == "/api/state" and m == "GET":
            since = parse_qs(u.query).get("since", [""])[0]
            with LOCK:
                if since == VERSION:
                    return self.json(200, {"unchanged": True, "version": VERSION})
                return self.json(200, {"version": VERSION, "data": STATE})
        if p == "/api/me" and m == "GET":
            return self.json(200, {"admin": self.is_admin()})
        if p == "/api/login" and m == "POST":
            if limited("login:" + self.ip(), 8, 600):
                raise Reject(429, "too many attempts")
            d = self.json_body()
            pw = d.get("password") if isinstance(d, dict) else None
            if not isinstance(pw, str) or not hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode()):
                raise Reject(401, "wrong password")
            return self.json(200, {"token": make_token()})
        if p == "/api/upload" and m == "POST":
            if not self.is_admin():
                raise Reject(401, "host only")
            data = self.body(MAX_IMAGE)
            t = sniff_image(data)
            if not t:
                raise Reject(415, "PNG, JPEG, GIF or WebP only")
            bid = secrets.token_hex(16)
            with LOCK:
                DB.execute("INSERT INTO blobs (id, type, data) VALUES (?,?,?)", (bid, t, data))
                DB.commit()
            return self.json(200, {"id": bid})
        mt = re.fullmatch(r"/api/doc/([a-z]+)/([A-Za-z0-9_-]{1,120})", p)
        if mt and m in ("PUT", "PATCH", "DELETE"):
            return self.doc_write(m, mt.group(1), mt.group(2))
        raise Reject(404, "not found")

    def doc_write(self, method, coll, did):
        if coll not in COLLECTIONS or not ID_RE.match(did):
            raise Reject(404, "not found")
        admin = self.is_admin()
        if coll == "picks" and method == "PUT":
            if limited("pick:" + self.ip(), 90, 60):
                raise Reject(429, "slow down")
            d = validate_pick(did, self.json_body())
            put_doc("picks", did, d)
            return self.json(200, {"ok": True})
        if not admin:
            raise Reject(401, "host only")
        if method == "DELETE":
            delete_doc(coll, did)
            return self.json(200, {"ok": True})
        d = self.json_body()
        if not isinstance(d, dict):
            raise Reject(400, "bad body")
        if method == "PATCH":
            with LOCK:
                cur = STATE[coll].get(did)
                if cur is None:
                    raise Reject(404, "no such document")
                d = {**cur, **d}
        if len(json.dumps(d)) > MAX_DOC:
            raise Reject(413, "too large")
        put_doc(coll, did, d)
        return self.json(200, {"ok": True})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"[dwwf] listening on port {PORT}, data in {DATA_DIR}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
