#!/usr/bin/env python3
"""El Zorro unknown-Iranian-app reports (2026-11-22, owner-approved design).

The app POSTs {"v":1,"app":<vc>,"items":[{"p":pkg,"l":label,"vc":n,"s":[signs]}]} - no user,
no device id. This keeps ONLY an aggregate per package (count of reports, signs, last label,
first/last seen) in one JSON file; the client IP is never stored. Bound to 127.0.0.1, reached
through nginx `location /zoro-apps/report`. Review with:  python3 collector.py --top 50
"""
import json, os, re, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB = os.environ.get("ZORO_APPS_DB", "/var/lib/zoro-apps/apps.json")
PKG = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
SIGNS = {"LABEL_PERSIAN", "PACKAGE_IR", "CERT_IR"}
MAX_BODY = 64 * 1024
lock = threading.Lock()


def load():
    try:
        with open(DB, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save(db):
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    tmp = DB + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB)


def ingest(payload, db, now):
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or len(items) > 50:
        return 0
    n = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        p = str(it.get("p", ""))[:200]
        if not PKG.match(p):
            continue
        signs = sorted({s for s in it.get("s", []) if s in SIGNS})
        if not signs:
            continue
        row = db.setdefault(p, {"reports": 0, "signs": [], "first": now})
        row["reports"] += 1
        row["signs"] = sorted(set(row["signs"]) | set(signs))
        row["label"] = str(it.get("l", ""))[:80]
        row["last"] = now
        n += 1
    return n


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path.rstrip("/") != "/zoro-apps/report":
            return self.send_error(404)
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0 or size > MAX_BODY:
            return self.send_error(413)
        try:
            payload = json.loads(self.rfile.read(size).decode("utf-8"))
        except Exception:
            return self.send_error(400)
        with lock:
            db = load()
            n = ingest(payload, db, int(time.time()))
            if n:
                save(db)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):  # no IPs in logs
        pass


if __name__ == "__main__":
    if "--top" in sys.argv:
        k = int(sys.argv[sys.argv.index("--top") + 1])
        for p, r in sorted(load().items(), key=lambda kv: -kv[1]["reports"])[:k]:
            print(f'{r["reports"]:5d}  {p:50s} {",".join(r["signs"]):35s} {r.get("label","")}')
    else:
        ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", "8790"))), H).serve_forever()
