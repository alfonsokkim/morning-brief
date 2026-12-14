#!/usr/bin/env python3
"""Applications dashboard for Morning Brief.

Serves http://localhost:8766: every listing being applied to, the questions
the drafting agent found and the answers it wrote. Edit answers in place, then
press Submit to have an Aside agent sign in and send the application.
Also edits your private profile, preferences and voice profile.

Launch with:  python3 dashboard.py  (or double-click Dashboard.command)
Stdlib only. Binds to localhost only: it shows personal details.
"""

import json
import re
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import applier as ap

PORT = 8766
CONFIG_PATH = ap.BASE / "config.json"
PAGE_PATH = ap.BASE / "dashboard.html"


def state():
    with ap.db() as con:
        apps = [dict(r) for r in con.execute(
            "SELECT a.*, "
            " (SELECT COUNT(*) FROM questions q WHERE q.app_id=a.id) AS n_questions,"
            " (SELECT COUNT(*) FROM questions q WHERE q.app_id=a.id AND q.needs_input=1) AS n_needs"
            " FROM apps a ORDER BY a.updated_at DESC")]
        tracked = {a["id"] for a in apps}
        last_check = ap.meta_get(con, "last_email_check", "")
        pending_edits = con.execute("SELECT COUNT(*) FROM edits WHERE folded=0").fetchone()[0]
    new = [
        {k: j.get(k, "") for k in ("id", "company", "title", "location", "url", "posted", "seniority")}
        for j in ap.history_jobs().values()
        if j.get("status") == "active" and j["id"] not in tracked
    ]
    new.sort(key=lambda j: j["posted"], reverse=True)
    cfg = ap.load_cfg()
    return {
        "apps": apps, "new": new, "worker": ap.worker_running(),
        "last_email_check": last_check, "pending_edits": pending_edits,
        "settings": {k: cfg.get(k, d) for k, d in (
            ("auto_draft", False), ("auto_draft_limit", 10), ("check_email", False), ("aside_account", ""))},
    }


def app_detail(app_id):
    with ap.db() as con:
        app = ap.get_app(con, app_id)
        if not app:
            return None
        app["questions"] = ap.get_questions(con, app_id)
        app["events"] = [dict(r) for r in con.execute(
            "SELECT * FROM events WHERE app_id=? ORDER BY id DESC", (app_id,))]
    return app


def profile():
    return {
        "profile": ap.read(ap.PROFILE_PATH), "preferences": ap.read(ap.PREFS_PATH),
        "voice": ap.read(ap.VOICE_PATH), "account": ap.load_account(),
        "known": ap.load_known(), "resume": ap.RESUME_PATH.exists(),
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, obj, code=200, ctype="application/json"):
        body = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def _local_only(self):
        # refuse cross-site requests: only this page may call the API
        origin = self.headers.get("Origin")
        return origin is None or origin == f"http://localhost:{PORT}" or origin == f"http://127.0.0.1:{PORT}"

    def _host_ok(self):
        # blocks DNS-rebinding: the page must be reached as localhost
        return self.headers.get("Host") in (f"localhost:{PORT}", f"127.0.0.1:{PORT}")

    def do_GET(self):
        if not self._host_ok():
            return self._send({"error": "forbidden"}, 403)
        if self.path == "/":
            return self._send(PAGE_PATH.read_text(), ctype="text/html")
        if self.path == "/api/state":
            return self._send(state())
        if self.path == "/api/profile":
            return self._send(profile())
        m = re.fullmatch(r"/api/app/(\d+)", self.path)
        if m:
            d = app_detail(m.group(1))
            return self._send(d) if d else self._send({"error": "not found"}, 404)
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        if not (self._host_ok() and self._local_only()):
            return self._send({"error": "forbidden"}, 403)
        body = self._body()
        m = re.fullmatch(r"/api/app/(\d+)/(\w+)", self.path)
        if m:
            return self._app_action(m.group(1), m.group(2), body)
        if self.path == "/api/check-email":
            with ap.db() as con:
                ap.meta_set(con, "email_check_requested", "1")
            ap.spawn_worker()
            return self._send({"ok": True})
        if self.path == "/api/profile":
            for key, path in (("profile", ap.PROFILE_PATH), ("preferences", ap.PREFS_PATH),
                              ("voice", ap.VOICE_PATH)):
                if key in body:
                    path.write_text(body[key])
            if "account" in body:
                ap.ACCOUNT_PATH.write_text(json.dumps(body["account"], indent=2) + "\n")
            if "known" in body:
                ap.KNOWN_PATH.write_text(json.dumps(body["known"], indent=2, ensure_ascii=False) + "\n")
            return self._send({"ok": True})
        if self.path == "/api/settings":
            cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
            for k in ("auto_draft", "auto_draft_limit", "check_email", "aside_account"):
                if k in body:
                    cfg[k] = body[k]
            CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")
            return self._send({"ok": True})
        if self.path == "/api/fold-voice":
            return self._send({"updated": ap.fold_voice(force=True)})
        self._send({"error": "not found"}, 404)

    def _app_action(self, app_id, action, body):
        with ap.db() as con:
            app = ap.get_app(con, app_id)
            if action == "draft":
                job = ap.history_jobs().get(app_id) or app
                if not job:
                    return self._send({"error": "unknown listing"}, 404)
                if app and app["status"] in ("drafted", "submit_failed", "draft_failed"):
                    ap.set_status(con, app_id, "queued")
                    ap.add_event(con, app_id, "queued", "Redraft requested")
                else:
                    ap.enqueue(con, job)
                ap.spawn_worker()
                return self._send({"ok": True})
            if not app:
                return self._send({"error": "not found"}, 404)
            if action == "answer":
                ok = ap.save_answer(app_id, int(body["qid"]), str(body.get("answer", "")))
                return self._send({"ok": ok})
            if action == "submit":
                missing = [q["question"] for q in ap.get_questions(con, app_id)
                           if q["required"] and not (q["answer"] or "").strip()]
                if missing and not body.get("force"):
                    return self._send({"error": "missing", "missing": missing}, 409)
                ap.set_status(con, app_id, "submit_queued", error="")
                ap.add_event(con, app_id, "submit_queued", "Submit requested")
                ap.spawn_worker()
                return self._send({"ok": True})
            if action == "status":
                st = body.get("status")
                if st not in ap.PIPELINE + ap.SIDE:
                    return self._send({"error": "bad status"}, 400)
                ap.set_status(con, app_id, st, **({"applied_at": ap.now()} if st == "applied" and not app["applied_at"] else {}))
                ap.add_event(con, app_id, "status", f"Marked {st} by hand")
                return self._send({"ok": True})
        self._send({"error": "unknown action"}, 404)

    def log_message(self, *args):
        pass


def main():
    url = f"http://localhost:{PORT}"
    ap.PRIVATE.mkdir(exist_ok=True)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Dashboard already running: {url}")
        if "--no-open" not in sys.argv:
            webbrowser.open(url)
        return
    print(f"Dashboard: {url}  (Ctrl+C to stop)")
    if "--no-open" not in sys.argv:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
