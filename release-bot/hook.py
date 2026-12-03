"""Open Messaging's outgoing webhook, used only as a wake-up call.

Open Messaging POSTs each new #eng-release message to this listener, signed
HMAC-SHA256 over "<x-msg-timestamp>.<body>" with a per-hook secret
(header `x-msg-signature: v1=<hex>`). A delivery that verifies only wakes the
bot's loop early; the bot then reads its mentions itself, as on any turn. The
body is never parsed, kept or logged, so a request carries no authority: the
worst a forged or replayed one can do is make the bot look sooner.

It serves one route, POST /hook, and answers everything else with an error.
A slow or stalled client can't pin it: each connection has a deadline, and
connections beyond MAX_CONNECTIONS are closed at once.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

PATH = "/hook"
# Open Messaging sends at most 20 events of about 700 bytes each.
MAX_BODY = 64 * 1024
# How far the delivery's timestamp may be from our clock.
MAX_SKEW_S = 300
# How long a client has for each read, and for the whole body.
READ_TIMEOUT_S = 10
# Connections handled at once; more are closed without an answer.
MAX_CONNECTIONS = 16

TS_RE = re.compile(r"[0-9]{1,20}")
SIG_RE = re.compile(r"v1=([0-9a-fA-F]{64})")


def ts_seconds(raw: str) -> float | None:
    """The timestamp header in seconds. Open Messaging sends the IC's clock, in nanoseconds."""
    if not TS_RE.fullmatch(raw):
        return None
    value = int(raw)
    if value > 10**15:
        return value / 1e9
    if value > 10**12:
        return value / 1e3
    return float(value)


def verify(secret: str, ts_header: str, sig_header: str, body: bytes, now: float) -> bool:
    """Is this a fresh delivery signed with our secret? False, never an error, for any input."""
    ts = ts_seconds(ts_header)
    if ts is None or abs(now - ts) > MAX_SKEW_S:
        return False
    m = SIG_RE.fullmatch(sig_header.strip())
    if not m:
        return False
    want = hmac.new(secret.encode(), ts_header.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), m.group(1).lower().encode())


class Server(ThreadingHTTPServer):
    """A threading server that handles at most `limit` connections at once."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], limit: int) -> None:
        super().__init__(address, handler)
        self.slots = threading.BoundedSemaphore(limit)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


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
            timeout = READ_TIMEOUT_S  # for each read, the request line and headers included

            def reply(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

            def read_body(self, length: int) -> bytes | None:
                """The body, or None if it doesn't all arrive within READ_TIMEOUT_S."""
                deadline = time.monotonic() + READ_TIMEOUT_S
                chunks: list[bytes] = []
                got = 0
                while got < length:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return None
                    try:
                        self.connection.settimeout(left)
                        chunk = self.rfile.read1(length - got)
                    except OSError:  # TimeoutError included
                        return None
                    if not chunk:
                        return None
                    chunks.append(chunk)
                    got += len(chunk)
                return b"".join(chunks)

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
                body = self.read_body(length)
                if body is None:
                    self.reply(408)
                    return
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
                # Status lines only: never headers or bodies, and no client text but
                # the method. A request that timed out has no command or path yet.
                command = getattr(self, "command", None)
                command = command if command in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD") else "-"
                path = PATH if getattr(self, "path", None) == PATH else "other"
                status = args[1] if len(args) > 1 and format.startswith('"%s"') else "error"
                hook.log(f"hook: {command} {path} -> {status}")

        return Handler

    def serve(self, port: int, host: str = "0.0.0.0", limit: int = MAX_CONNECTIONS) -> Server:
        """Start listening in a background thread. Returns the server (its port, for tests)."""
        server = Server((host, port), self.handler(), limit)
        threading.Thread(target=server.serve_forever, name="hook", daemon=True).start()
        self.log(f"hook: listening on {host}:{server.server_address[1]}{PATH}")
        return server
