"""A tiny web page for hosts that require an open port (a Render or Koyeb *web* service).

Started only when the PORT environment variable is set. It answers every GET / HEAD with "ok" and the time of
the bot's last loop pass, and nothing else (no balances, no positions): the address is public.
A background worker (Render, Koyeb) needs none of this; PORT is not set there and nothing is started.
"""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_last_pass = {"t": None}


def beat():
    """Called by the bot's main loop on every pass."""
    _last_pass["t"] = time.time()


class _Handler(BaseHTTPRequestHandler):
    def _reply(self, body=True):
        t = _last_pass["t"]
        age = "starting" if t is None else f"last check {int(time.time() - t)}s ago"
        data = f"ok - trading bot running, {age}\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.wfile.write(data)

    def do_GET(self):
        self._reply()

    def do_HEAD(self):
        self._reply(body=False)

    def log_message(self, *args):          # keep the bot's log (and Telegram) free of web hits
        pass


def start(port):
    srv = ThreadingHTTPServer(("0.0.0.0", int(port)), _Handler)
    threading.Thread(target=srv.serve_forever, name="health", daemon=True).start()
    return srv
