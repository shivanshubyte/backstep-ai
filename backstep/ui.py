"""The timeline in a browser. Local only."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .core import Backstep, BackstepError


def serve(bs: Backstep, port: int):
    page = Path(__file__).with_name("web") / "timeline.html"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def ours(self):     # other websites can reach localhost too: only our own page, under a local name, may talk to us
            return self.headers.get("Host", "").rsplit(":", 1)[0] in ("localhost", "127.0.0.1")

        def do_GET(self):
            if not self.ours():
                return self.reply(403, {"error": "Open this page as localhost."})
            if self.path == "/":
                return self.reply(200, page.read_bytes(), "text/html")
            if self.path == "/api/history":
                return self.reply(200, {"project": bs.root.name, "actions": bs.history(200)})
            self.reply(404, {"error": "Not found"})

        def do_POST(self):
            if not self.ours() or self.headers.get("X-Backstep") != "1" or self.path != "/api/undo":
                return self.reply(403, {"error": "Not allowed"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                fn, target = (bs.undo_to, body["to"]) if "to" in body else (bs.undo, body["ids"])
                self.reply(200, fn(target, mode=body.get("mode", "safe")))
            except BackstepError as e:
                self.reply(409, {"ok": False, "error": str(e), "conflicts": []})

    print(f"Timeline: http://localhost:{port}   (Ctrl+C to stop)")
    try:
        ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
