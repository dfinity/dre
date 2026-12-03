"""Open Messaging's outgoing webhook, used only as a wake-up call.

Open Messaging POSTs each new #eng-release message to this listener, signed
HMAC-SHA256 over "<x-msg-timestamp>.<body>" with a per-hook secret
(header `x-msg-signature: v1=<hex>`). A delivery that verifies only wakes the
bot's loop early; the bot then reads its mentions itself, as on any turn. The
body is never parsed, kept or logged, so a request carries no authority: the
worst a forged or replayed one can do is make the bot look sooner.

It serves one route, POST /hook, and answers everything else with an error.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

PATH = "/hook"
# Open Messaging sends at most 20 events of about 700 bytes each.
MAX_BODY = 64 * 1024
# How far the delivery's timestamp may be from our clock.
MAX_SKEW_S = 300


def ts_seconds(raw: str) -> float | None:
    """The timestamp header in seconds. Open Messaging sends the IC's clock, in nanoseconds."""
    try:
        value = int(raw)
    except ValueError:
        return None
    if value > 10**15:
        return value / 1e9
    if value > 10**12:
        return value / 1e3
    return float(value)


def verify(secret: str, ts_header: str, sig_header: str, body: bytes, now: float) -> bool:
    """Is this a fresh delivery signed with our secret?"""
    ts = ts_seconds(ts_header)
    if ts is None or abs(now - ts) > MAX_SKEW_S:
        return False
    if not sig_header.startswith("v1="):
        return False
    want = hmac.new(secret.encode(), ts_header.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, sig_header[3:].strip().lower())


class Hook:
    """The listener: verifies deliveries and sets `wake`."""

    def __init__(self, secret: str, wake: threading.Event,
                 now: Callable[[], float] = time.time,
                 log: Callable[[str], None] = print) -> None:
        if not secret:
            raise ValueError("the hook needs its signing secret")
        self.secret = secret
        self.wake = wake
        self.now = now
        self.log = log

    def handler(self) -> type[BaseHTTPRequestHandler]:
        hook = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "release-bot-hook"
            sys_version = ""

            def reply(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802 (the stdlib's name)
                if self.path != PATH:
                    self.reply(404)
                    return
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    self.reply(411)
                    return
                if length < 0 or length > MAX_BODY:
                    self.reply(413)
                    return
                body = self.rfile.read(length)
                ok = verify(hook.secret, self.headers.get("x-msg-timestamp", ""),
                            self.headers.get("x-msg-signature", ""), body, hook.now())
                if not ok:
                    self.reply(401)
                    return
                hook.wake.set()
                self.reply(204)

            def do_GET(self) -> None:  # noqa: N802
                self.reply(405 if self.path == PATH else 404)

            do_PUT = do_DELETE = do_PATCH = do_HEAD = do_GET  # noqa: N815

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                # Status lines only: never headers or bodies.
                hook.log(f"hook: {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")

        return Handler

    def serve(self, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
        """Start listening in a background thread. Returns the server (its port, for tests)."""
        server = ThreadingHTTPServer((host, port), self.handler())
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, name="hook", daemon=True).start()
        self.log(f"hook: listening on {host}:{server.server_address[1]}{PATH}")
        return server
