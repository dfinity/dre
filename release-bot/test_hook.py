"""Tests for the webhook wake-up (hook.py) and the loop's use of it."""

from __future__ import annotations

import hashlib
import hmac
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import hook
import release_bot
from release_bot import EXPECTED_MEMBER, Bot
from test_release_bot import FakeCanisters, FakeClock, loop_answers

SECRET = "whsec_0123456789abcdef"
NOW_S = 1_796_300_000.0
NOW_NS = str(int(NOW_S) * 1_000_000_000)


def sign(body: bytes, ts: str = NOW_NS, secret: str = SECRET) -> str:
    return "v1=" + hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


class VerifyTest(unittest.TestCase):
    BODY = b'{"service":"open-messaging","events":[]}'

    def test_a_signed_fresh_delivery_verifies(self) -> None:
        self.assertTrue(hook.verify(SECRET, NOW_NS, sign(self.BODY), self.BODY, NOW_S))

    def test_wrong_secret_body_or_format_fails(self) -> None:
        self.assertFalse(hook.verify(SECRET, NOW_NS, sign(self.BODY, secret="other"), self.BODY, NOW_S))
        self.assertFalse(hook.verify(SECRET, NOW_NS, sign(self.BODY), self.BODY + b" ", NOW_S))
        self.assertFalse(hook.verify(SECRET, NOW_NS, sign(self.BODY)[3:], self.BODY, NOW_S))  # no "v1="
        self.assertFalse(hook.verify(SECRET, "not-a-number", sign(self.BODY), self.BODY, NOW_S))

    def test_a_stale_or_future_delivery_fails(self) -> None:
        old = str(int(NOW_S - 400) * 1_000_000_000)
        self.assertFalse(hook.verify(SECRET, old, sign(self.BODY, ts=old), self.BODY, NOW_S))
        ahead = str(int(NOW_S + 400) * 1_000_000_000)
        self.assertFalse(hook.verify(SECRET, ahead, sign(self.BODY, ts=ahead), self.BODY, NOW_S))

    def test_malformed_headers_fail_without_raising(self) -> None:
        self.assertFalse(hook.verify(SECRET, NOW_NS, "v1=\u00e9", self.BODY, NOW_S))
        self.assertFalse(hook.verify(SECRET, NOW_NS, "v1=" + "\u00e9" * 64, self.BODY, NOW_S))
        self.assertFalse(hook.verify(SECRET, "9" * 400, sign(self.BODY, ts="9" * 400), self.BODY, NOW_S))
        self.assertFalse(hook.verify(SECRET, " 1_796 ", sign(self.BODY), self.BODY, NOW_S))
        self.assertIsNone(hook.ts_seconds("-5"))

    def test_timestamps_in_seconds_or_milliseconds_also_read(self) -> None:
        self.assertEqual(hook.ts_seconds(str(int(NOW_S))), NOW_S)
        self.assertEqual(hook.ts_seconds(str(int(NOW_S * 1000))), NOW_S)
        self.assertEqual(hook.ts_seconds(NOW_NS), NOW_S)


class ServerTest(unittest.TestCase):
    """The listener over real HTTP on localhost."""

    def setUp(self) -> None:
        self.wake = threading.Event()
        self.logs: list[str] = []
        self.server = hook.Hook(SECRET, self.wake, now=lambda: NOW_S, log=self.logs.append).serve(0, "127.0.0.1")
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def send(self, path: str = hook.PATH, body: bytes = b"{}", method: str = "POST",
             headers: dict[str, str] | None = None) -> int:
        req = urllib.request.Request(self.base + path, data=body if method == "POST" else None,
                                     method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return int(resp.status)
        except urllib.error.HTTPError as exc:
            exc.close()
            return int(exc.code)

    def test_a_signed_delivery_wakes_the_bot(self) -> None:
        body = b'{"service":"open-messaging","events":[{"excerpt":"secret plans"}]}'
        status = self.send(body=body, headers={"x-msg-timestamp": NOW_NS, "x-msg-signature": sign(body)})
        self.assertEqual(status, 204)
        self.assertTrue(self.wake.is_set())
        self.assertFalse(any("secret plans" in line for line in self.logs))  # bodies are never logged

    def test_anything_else_is_refused_and_wakes_nothing(self) -> None:
        body = b"{}"
        self.assertEqual(self.send(body=body, headers={"x-msg-timestamp": NOW_NS, "x-msg-signature": "v1=00"}), 401)
        self.assertEqual(self.send(body=body), 401)  # no signature at all
        self.assertEqual(self.send(path="/other", body=body,
                                   headers={"x-msg-timestamp": NOW_NS, "x-msg-signature": sign(body)}), 404)
        self.assertEqual(self.send(method="GET"), 405)
        big = b"x" * (hook.MAX_BODY + 1)
        self.assertEqual(self.send(body=big, headers={"x-msg-timestamp": NOW_NS, "x-msg-signature": sign(big)}), 413)
        self.assertFalse(self.wake.is_set())

    def test_malformed_signatures_get_401_over_http(self) -> None:
        body = b"{}"
        self.assertEqual(self.send(body=body, headers={"x-msg-timestamp": NOW_NS, "x-msg-signature": "v1=\u00e9"}), 401)
        self.assertEqual(self.send(body=body, headers={"x-msg-timestamp": "9" * 400, "x-msg-signature": sign(body)}), 401)
        self.assertFalse(self.wake.is_set())

    def test_the_hook_needs_a_secret(self) -> None:
        with self.assertRaises(ValueError):
            hook.Hook("", threading.Event())


def raw(port: int, data: bytes, wait: float = 5) -> bytes:
    """Send `data` on a fresh connection and return what comes back before it closes."""
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as s:
        s.sendall(data)
        out = b""
        try:
            while chunk := s.recv(4096):
                out += chunk
        except ConnectionResetError:
            pass
        return out


class SlowClientTest(unittest.TestCase):
    """A stalled or slow client can't hold the listener."""

    def serve(self, limit: int = hook.MAX_CONNECTIONS) -> int:
        patcher = mock.patch.object(hook, "READ_TIMEOUT_S", 0.5)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wake = threading.Event()
        server = hook.Hook(SECRET, self.wake, now=lambda: NOW_S, log=lambda _m: None).serve(0, "127.0.0.1", limit)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return int(server.server_address[1])

    def test_a_body_that_never_arrives_times_out(self) -> None:
        port = self.serve()
        started = time.monotonic()
        out = raw(port, b"POST /hook HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{")
        self.assertTrue(out.startswith(b"HTTP/1.0 408"), out[:40])
        self.assertLess(time.monotonic() - started, 3)
        self.assertFalse(self.wake.is_set())

    def test_connections_over_the_limit_are_closed(self) -> None:
        port = self.serve(limit=1)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as held:
            held.sendall(b"POST /hook HTTP/1.1\r\n")  # holds the one slot, unfinished
            time.sleep(0.1)
            self.assertEqual(raw(port, b"GET /hook HTTP/1.1\r\n\r\n"), b"")  # closed, no answer
        time.sleep(0.8)  # the held connection times out and frees its slot
        self.assertTrue(raw(port, b"GET /hook HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.0 405"))


class LoopWakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        patcher = mock.patch.object(release_bot, "REPLY", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_wake_inside_the_gap_is_answered_when_the_gap_ends(self) -> None:
        clock = FakeClock()
        sleeps: list[float] = []
        looks: list[float] = []
        fake = FakeCanisters(loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"}))
        bot = Bot(call=fake, clock=clock.now, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json")

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.sleep(seconds)
            if len(sleeps) == 1:
                bot.wake.set()  # a delivery arrives during the first wait
            if looks:
                raise KeyboardInterrupt

        def has_news() -> bool:
            looks.append(clock.t)
            return False

        bot.sleep = sleep
        bot.has_news = has_news  # type: ignore[method-assign]
        with self.assertRaises(KeyboardInterrupt):
            bot.run()
        # Turn at 0; the wake lands inside the 75 s gap: no look before the gap
        # ends, and one the moment it does, which is also when it would look anyway.
        self.assertLess(sleeps[0], release_bot.MIN_TURN_GAP_S)
        self.assertEqual(looks, [release_bot.MIN_TURN_GAP_S])

    def test_a_real_wake_cuts_the_wait_short(self) -> None:
        bot = Bot(call=FakeCanisters({}), state_file=self.dir / "state.json")
        threading.Timer(0.05, bot.wake.set).start()
        started = time.monotonic()
        self.assertTrue(bot.pause(5))
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(bot.pause(0.01))  # cleared after use

    def test_a_delivery_right_after_the_check_is_kept(self) -> None:
        class LateEvent(threading.Event):
            def is_set(self) -> bool:
                seen = super().is_set()
                if not seen:
                    self.set()  # a delivery lands just after the check
                return seen

        bot = Bot(call=FakeCanisters({}), state_file=self.dir / "state.json")
        bot.wake = LateEvent()
        bot.sleep = lambda _s: None
        self.assertFalse(bot.pause(1))
        self.assertTrue(bot.pause(1))  # still pending, not cleared away


if __name__ == "__main__":
    unittest.main()
