"""Tests for pausing the rollout (airflow.py, rollouts.pause_reason, Bot.pause_turn)."""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any
from unittest import mock

import airflow
import release_bot
import rollouts
from release_bot import EXPECTED_MEMBER, OPEN_MESSAGING, Bot
from test_base import gh_for, run
from test_release_bot import FakeCanisters, loop_answers
from test_rollouts import IO67A, NNS, SHEFU, SUNDAY, rollout, subnet

UTC = dt.timezone.utc
MONDAY_10 = dt.datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
LOGIN_PAGE = b'<form><input id="csrf_token" name="csrf_token" type="hidden" value="tok-123"></form>'


def upgraded_rollout() -> dict[str, Any]:
    """This week's rollout with batch 1 (io67a) upgraded from Monday 09:00 and batch 2 still to come."""
    r = rollout("upgrading_subnets", b1=[subnet(IO67A, "complete")], b2=[subnet(SHEFU), subnet(NNS)])
    r["batches"]["1"]["actual_start_time"] = "2026-12-07T09:00:05Z"
    return r


class FakeAirflow:
    """Airflow's webserver: the login page and form, and the DAG API behind the session."""

    def __init__(self, paused: bool = False, api_status: int = 200, expire_once: bool = False) -> None:
        self.paused = paused
        self.api_status = api_status
        self.expire_once = expire_once
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, req: Any, timeout: float = 0) -> Any:
        path = req.full_url.removeprefix(airflow.BASE)
        body = req.data
        self.calls.append((req.get_method(), path, body))
        if path == "/login/":
            if req.get_method() == "POST" and req.get_header("Referer") != airflow.BASE + "/login/":
                # Airflow's CSRF check over HTTPS: no Referer from the same site, HTTP 400.
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, None)  # type: ignore[arg-type]
            return io.BytesIO(LOGIN_PAGE if req.get_method() == "GET" else b"<html>home</html>")
        if self.expire_once:
            self.expire_once = False
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)  # type: ignore[arg-type]
        if self.api_status != 200:
            raise urllib.error.HTTPError(req.full_url, self.api_status, "nope", {}, None)  # type: ignore[arg-type]
        if req.get_method() == "PATCH":
            self.paused = json.loads(body)["is_paused"]
        return io.BytesIO(json.dumps({"dag_id": airflow.SUBNETS_DAG, "is_paused": self.paused}).encode())


class CredentialsTest(unittest.TestCase):
    def read(self, text: str) -> tuple[str, str] | None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "credentials"
            path.write_text(text)
            return airflow.read_credentials(str(path))

    def test_the_layouts_dre_may_use(self) -> None:
        for text in ("bot:s3cret\n", "bot\ns3cret\n", "username=bot\npassword=s3cret\n",
                     json.dumps({"username": "bot", "password": "s3cret"}), "bot:s3cret:with:colons",
                     "https://bot:s3cret@airflow.dm1-dre1.dfinity.network/\n"):
            got = self.read(text)
            self.assertEqual(got[0] if got else None, "bot", text)
        self.assertEqual(self.read("bot:s3cret:with:colons"), ("bot", "s3cret:with:colons"))
        # The rollout dashboard's airflow-url, percent-encoding undone.
        self.assertEqual(self.read("https://rollout-dashboard:p%40ss%3Aw0rd@airflow.dm1-dre1.dfinity.network/"),
                         ("rollout-dashboard", "p@ss:w0rd"))

    def test_nothing_usable_is_none(self) -> None:
        for text in ("", "only-a-name", "a\nb\nc", json.dumps({"username": "bot"}), ":nopass",
                     "https://airflow.dm1-dre1.dfinity.network/"):
            self.assertIsNone(self.read(text), text)
        self.assertIsNone(airflow.read_credentials("/nonexistent/credentials"))


class AirflowTest(unittest.TestCase):
    def test_logs_in_with_the_csrf_token_then_pauses(self) -> None:
        fake = FakeAirflow()
        af = airflow.Airflow("bot", "s3cret", open_=fake)
        self.assertFalse(af.dag()["is_paused"])
        self.assertTrue(af.pause())
        methods = [(m, p) for m, p, _ in fake.calls]
        self.assertEqual(methods, [("GET", "/login/"), ("POST", "/login/"),
                                   ("GET", f"/api/v1/dags/{airflow.SUBNETS_DAG}"),
                                   ("PATCH", f"/api/v1/dags/{airflow.SUBNETS_DAG}?update_mask=is_paused")])
        form = urllib.parse.parse_qs(fake.calls[1][2].decode())
        self.assertEqual(form, {"csrf_token": ["tok-123"], "username": ["bot"], "password": ["s3cret"]})
        self.assertEqual(json.loads(fake.calls[3][2]), {"is_paused": True})

    def test_an_expired_session_logs_in_again_once(self) -> None:
        fake = FakeAirflow(expire_once=True)
        airflow.Airflow("bot", "s3cret", open_=fake).dag()
        self.assertEqual([p for _, p, _ in fake.calls].count("/login/"), 4)  # logged in twice

    def test_failures_name_the_call_not_the_answer(self) -> None:
        with self.assertRaises(airflow.AirflowError) as ctx:
            airflow.Airflow("bot", "s3cret", open_=FakeAirflow(api_status=403)).pause()
        self.assertEqual(str(ctx.exception), f"Airflow PATCH /api/v1/dags/{airflow.SUBNETS_DAG}: HTTP 403")

        def html_only(req: Any, timeout: float = 0) -> io.BytesIO:
            return io.BytesIO(LOGIN_PAGE)
        with self.assertRaises(airflow.AirflowError) as ctx:
            airflow.Airflow("bot", "s3cret", open_=html_only).dag()
        self.assertIn("not logged in", str(ctx.exception))


class PauseReasonTest(unittest.TestCase):
    def test_a_new_alert_on_an_upgraded_subnet_firing_ten_minutes(self) -> None:
        reason = rollouts.pause_reason([upgraded_rollout()], [("IC_Subnet_SlowFinalization", IO67A, 12 * 60)], MONDAY_10)
        assert reason is not None
        key, why, link = reason
        self.assertEqual(key, f"pause:rc--2026-12-03_11-52:{IO67A}:IC_Subnet_SlowFinalization")
        self.assertEqual(why, "IC_Subnet_SlowFinalization has been firing for 12 minutes on subnet io67a, which the "
                              "rollout of rc--2026-12-03_11-52 upgraded in batch 1; it started after that upgrade.")
        self.assertIn("airflow.dm1-dre1", link)

    def test_a_new_alert_counts_while_an_old_one_keeps_firing(self) -> None:
        r = upgraded_rollout()
        r["batches"]["2"]["actual_start_time"] = "2026-12-07T09:30:00Z"
        r["batches"]["2"]["subnets"] = [subnet(SHEFU, "complete"), subnet(NNS)]
        alerts = [("IC_Subnet_SlowFinalization", IO67A, 50 * 60), ("IC_Subnet_Stalled", SHEFU, 15 * 60)]
        first = rollouts.pause_reason([r], alerts, MONDAY_10)
        assert first is not None
        self.assertIn(IO67A, first[0])  # the oldest
        second = rollouts.pause_reason([r], alerts, MONDAY_10, {first[0]})
        assert second is not None
        self.assertEqual(second[0], f"pause:rc--2026-12-03_11-52:{SHEFU}:IC_Subnet_Stalled")
        self.assertIsNone(rollouts.pause_reason([r], alerts, MONDAY_10, {first[0], second[0]}))

    def test_what_doesnt_pause(self) -> None:
        r = [upgraded_rollout()]
        for alerts in ([("IC_Subnet_Stalled", IO67A, 30 * 86400)],        # older than the upgrade
                       [("IC_Subnet_SlowFinalization", IO67A, 9 * 60)],     # not 10 minutes yet
                       [("PrometheusTargetMissing", IO67A, 3600)],         # the gate ignores it
                       [("IC_Subnet_SlowFinalization", SHEFU, 3600)],      # not upgraded yet
                       []):
            self.assertIsNone(rollouts.pause_reason(r, alerts, MONDAY_10), alerts)
        done = upgraded_rollout()
        done["state"] = "complete"
        self.assertIsNone(rollouts.pause_reason([done], [("IC_Subnet_SlowFinalization", IO67A, 3600)], MONDAY_10))


class BotPauseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.creds = self.dir / "credentials"
        self.creds.write_text("bot:s3cret\n")
        for name, value in (("ROLLOUTS", True), ("REPLY", True), ("THREAD", False), ("PAUSE", True)):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        creds_patcher = mock.patch.object(airflow, "CREDENTIALS_FILE", str(self.creds))
        creds_patcher.start()
        self.addCleanup(creds_patcher.stop)
        self.answers = loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"})
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": True, "id": "MSG-P", "message": ""}
        self.alert_age = 12 * 60
        self.airflow = FakeAirflow()
        (self.dir / "state.json").write_text(json.dumps({"rollouts": {"rc--2026-12-03_11-52": {
            "state": "upgrading_subnets", "held": {}, "said": ["started"]}}}))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def opener(self, req: Any, timeout: float = 0) -> io.BytesIO:
        if req.full_url == rollouts.API:
            return io.BytesIO(json.dumps([upgraded_rollout()]).encode())
        query = urllib.parse.parse_qs(req.data.decode())["query"][0]
        metric = {"alertname": "IC_Subnet_SlowFinalization", "ic_subnet": IO67A, "severity": "page"}
        value = str(self.alert_age) if query.startswith("time()") else "1"
        return io.BytesIO(json.dumps({"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": metric, "value": [1, value]}]}}).encode())

    def bot(self) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh_for(run()), now=lambda: MONDAY_10,
                  opener=self.opener, airflow_open=self.airflow)
        bot.load_state()
        return bot, fake

    @staticmethod
    def posts(fake: FakeCanisters) -> list[str]:
        return [args for _, m, args in fake.calls if m == "postMessage"]

    def test_pauses_once_and_says_why(self) -> None:
        bot, fake = self.bot()
        self.assertTrue(bot.has_news())
        bot.iteration(heartbeat=False)
        self.assertTrue(self.airflow.paused)
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn("IC_Subnet_SlowFinalization has been firing for 12 minutes on subnet io67a", posts[0])
        self.assertIn("I paused the rollout: nothing new starts until DRE resumes it in Airflow", posts[0])
        self.assertIn(', "", vec {}', posts[0])
        self.assertNotIn("s3cret", json.dumps(fake.calls))
        bot2, fake2 = self.bot()
        self.assertFalse(bot2.has_news())  # acted on: not again for this alert
        bot2.iteration(heartbeat=False)
        self.assertEqual(self.posts(fake2), [])
        self.assertEqual([m for m, _, _ in self.airflow.calls].count("PATCH"), 1)

    def test_every_alert_acted_on_is_kept_while_its_rollout_is_recent(self) -> None:
        name = "rc--2026-12-03_11-52"
        many = [f"pause:{name}:s{i:04d}-aaaaa:IC_Subnet_SlowFinalization" for i in range(60)]
        old = "pause:manual__2026-10-01T09:00:00+00:00:io67a-x:IC_Subnet_Stalled"  # a rollout long gone
        state = json.loads((self.dir / "state.json").read_text())
        state["pauses"] = [*many, old]  # the first release's layout: one list
        (self.dir / "state.json").write_text(json.dumps(state))
        bot, fake = self.bot()
        bot.iteration(heartbeat=False)
        self.assertIn("I paused the rollout", self.posts(fake)[0])
        pauses = json.loads((self.dir / "state.json").read_text())["pauses"]
        self.assertEqual(list(pauses), [name])  # the old rollout's keys are gone
        self.assertEqual(pauses[name][:60], many)  # all 60 kept, none evicted
        self.assertEqual(pauses[name][60], f"pause:{name}:{IO67A}:IC_Subnet_SlowFinalization")
        self.assertEqual(rollouts.pause_key_rollout(old), "manual__2026-10-01T09:00:00+00:00")

    def test_already_paused_by_dre(self) -> None:
        self.airflow = FakeAirflow(paused=True)
        bot, fake = self.bot()
        bot.iteration(heartbeat=False)
        self.assertIn("The rollout is already paused in Airflow", self.posts(fake)[0])
        self.assertNotIn("PATCH", [m for m, _, _ in self.airflow.calls])

    def test_without_access_or_switched_off_it_says_it_cant(self) -> None:
        for setup, words in ((lambda: self.creds.unlink(), "I have no Airflow access yet"),
                             (lambda: mock.patch.object(release_bot, "PAUSE", False).start(), "pausing is switched off")):
            (self.dir / "state.json").write_text(json.dumps({"rollouts": {"rc--2026-12-03_11-52": {
                "state": "upgrading_subnets", "held": {}, "said": ["started"]}}}))
            setup()
            bot, fake = self.bot()
            bot.iteration(heartbeat=False)
            self.assertIn(f"I can't pause the rollout myself ({words}); DRE please take a look", self.posts(fake)[0])
            self.assertEqual(self.airflow.calls, [])
        mock.patch.stopall()

    def test_a_failed_pause_asks_dre(self) -> None:
        self.airflow = FakeAirflow(api_status=403)
        bot, fake = self.bot()
        bot.iteration(heartbeat=False)
        self.assertIn(f"I tried to pause the rollout, but it failed (Airflow GET /api/v1/dags/{airflow.SUBNETS_DAG}: "
                      "HTTP 403). DRE please pause it", self.posts(fake)[0])

    def test_a_young_alert_waits(self) -> None:
        self.alert_age = 5 * 60
        bot, fake = self.bot()
        self.assertFalse(bot.has_news())
        bot.iteration(heartbeat=False)
        self.assertEqual((self.posts(fake), self.airflow.calls), ([], []))


if __name__ == "__main__":
    unittest.main()
