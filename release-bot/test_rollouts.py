"""Tests for the rollout watch (rollouts.py) and the bot saying what changed in a rollout."""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock

import lookups
import release_bot
import rollouts
from release_bot import EXPECTED_MEMBER, OPEN_MESSAGING, Bot
from test_base import gh_for, run
from test_release_bot import FakeCanisters, loop_answers

UTC = dt.timezone.utc
SUNDAY = dt.datetime(2026, 12, 6, 18, 0, 40, tzinfo=UTC)
NNS = "tdb26-jop6k-aogll-7ltgs-eruif-6kk7m-qpktf-gdiqx-mxtrf-vb5e6-eqe"
IO67A = "io67a-2jmkw-zup3h-snbwi-g6a5n-rm5dn-b6png-lvdpl-nqnto-yih6l-gqe"
SHEFU = "shefu-t3kr5-t5q3w-mqmdq-jabyv-vyvtf-cyyey-3kmo4-toyln-emubw-4qe"
AIRFLOW = "https://airflow.dm1-dre1.dfinity.network/dags/rollout_ic_os_to_mainnet_subnets/grid?dag_run_id=rc--2026-12-03_11-52"


def subnet(sid: str, state: str = "pending", comment: str = "") -> dict[str, Any]:
    return {"subnet_id": sid, "git_revision": "d3a3e2bbf45554f2bd8164b877df31f9ff758740", "state": state,
            "comment": comment, "display_url": f"{AIRFLOW}&task_id=x"}


def rollout(state: str = "waiting", dispatched: dt.datetime = SUNDAY, name: str = "rc--2026-12-03_11-52",
            b1: list[dict[str, Any]] | None = None, b2: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A rollout as the dashboard's /api/v1/rollouts lists it: two batches, Monday and Tuesday."""
    return {"name": name, "display_url": AIRFLOW, "note": None, "state": state,
            "dispatch_time": dispatched.isoformat().replace("+00:00", "Z"), "update_count": 1,
            "conf": {"git_revision": "d3a3e2bbf45554f2bd8164b877df31f9ff758740", "plan": "", "simulate": False},
            "batches": {"1": {"planned_start_time": "2026-12-07T09:00:00Z", "actual_start_time": None,
                              "end_time": None, "subnets": b1 or [subnet(IO67A)]},
                        "2": {"planned_start_time": "2026-12-08T07:00:00Z", "actual_start_time": None,
                              "end_time": None, "subnets": b2 or [subnet(SHEFU), subnet(NNS)]}}}


def dashboard(data: Any, urls: list[str] | None = None) -> Any:
    def opener(req: Any, timeout: float = 0) -> io.BytesIO:
        if urls is not None:
            urls.append(req.full_url)
        return io.BytesIO(json.dumps(data() if callable(data) else data).encode())
    return opener


class EventsTest(unittest.TestCase):
    def test_a_new_rollout_is_announced_once(self) -> None:
        said, seen = rollouts.events([rollout()], {}, SUNDAY + dt.timedelta(minutes=2))
        self.assertEqual([k for k, _ in said], ["started"])
        self.assertIn("The rollout of rc--2026-12-03_11-52 has started: GuestOS d3a3e2bb to 3 subnets in 2 batches, "
                      "the first on Mon 07 Dec 09:00 UTC.", said[0][1])
        again, _ = rollouts.events([rollout("upgrading_subnets")], seen, SUNDAY + dt.timedelta(minutes=3))
        self.assertEqual(again, [])

    def test_an_old_rollout_seen_for_the_first_time_is_not_announced(self) -> None:
        said, seen = rollouts.events([rollout("upgrading_subnets")], {}, SUNDAY + dt.timedelta(days=2))
        self.assertEqual(said, [])
        self.assertEqual(seen["rc--2026-12-03_11-52"]["state"], "upgrading_subnets")

    def test_a_subnet_held_by_alerts_is_said_after_20_minutes_and_its_clearing_too(self) -> None:
        held = rollout("upgrading_subnets", b1=[subnet(IO67A, "waiting_for_alerts_gone",
                                                       "Task batch_1.wait_until_no_alerts.0 in state Running")])
        t0 = SUNDAY + dt.timedelta(days=1)
        said, seen = rollouts.events([held], {}, t0)
        self.assertEqual(said, [])  # first look: the clock starts
        said, seen = rollouts.events([held], seen, t0 + dt.timedelta(minutes=19))
        self.assertEqual(said, [])
        said, seen = rollouts.events([held], seen, t0 + dt.timedelta(minutes=21))
        self.assertEqual([k for k, _ in said], [f"held:{IO67A}:1"])
        self.assertIn("subnet io67a (batch 1) was upgraded, but alerts on it haven't cleared for 21 minutes", said[0][1])
        said, seen = rollouts.events([held], seen, t0 + dt.timedelta(minutes=40))
        self.assertEqual(said, [])  # once
        done = rollout("upgrading_subnets", b1=[subnet(IO67A, "complete")])
        said, seen = rollouts.events([done], seen, t0 + dt.timedelta(minutes=45))
        self.assertEqual([k for k, _ in said], [f"cleared:{IO67A}:1"])
        self.assertEqual(seen["rc--2026-12-03_11-52"]["held"], {})

    def test_a_hold_that_clears_as_the_rollout_completes_is_closed(self) -> None:
        held = rollout("upgrading_subnets", b1=[subnet(IO67A, "waiting_for_alerts_gone")])
        t0 = SUNDAY + dt.timedelta(days=1)
        _, seen = rollouts.events([held], {}, t0)
        said, seen = rollouts.events([held], seen, t0 + dt.timedelta(minutes=25))
        self.assertEqual([k for k, _ in said], [f"held:{IO67A}:1"])
        done = rollout("complete", b1=[subnet(IO67A, "complete")], b2=[subnet(SHEFU, "complete"), subnet(NNS, "complete")])
        said, seen = rollouts.events([done], seen, t0 + dt.timedelta(minutes=30))
        self.assertEqual([t for _, t in said], [
            "The rollout of rc--2026-12-03_11-52 is complete: 3 subnets on GuestOS d3a3e2bb.",
            f"Subnet io67a (batch 1) of rc--2026-12-03_11-52 is upgraded and its alerts have cleared."])
        self.assertEqual(seen["rc--2026-12-03_11-52"]["held"], {})

    def test_a_short_hold_that_clears_is_never_said(self) -> None:
        t0 = SUNDAY + dt.timedelta(days=1)
        held = rollout("upgrading_subnets", b1=[subnet(IO67A, "waiting_for_alerts_gone")])
        _, seen = rollouts.events([held], {}, t0)
        said, _ = rollouts.events([rollout("upgrading_subnets", b1=[subnet(IO67A, "complete")])], seen,
                                  t0 + dt.timedelta(minutes=5))
        self.assertEqual(said, [])

    def test_an_error_is_said_once_even_on_first_sight(self) -> None:
        failing = rollout("problem", b1=[subnet(IO67A, "error", "Task batch_1.create_proposal_if_none_exists.0 in state Failed")])
        said, seen = rollouts.events([failing], {}, SUNDAY + dt.timedelta(days=1))
        self.assertEqual([k for k, _ in said], [f"error:{IO67A}:Task batch_1.create_proposal_if_none_exists.0 in state Failed"])
        self.assertIn("hit an error on subnet io67a (batch 1): Task batch_1.create_proposal_if_none_exists.0 in state "
                      "Failed. DRE please take a look", said[0][1])
        again, _ = rollouts.events([failing], seen, SUNDAY + dt.timedelta(days=1, minutes=1))
        self.assertEqual(again, [])

    def test_state_changes_are_said(self) -> None:
        _, seen = rollouts.events([rollout("upgrading_subnets")], {}, SUNDAY + dt.timedelta(days=1))
        said, seen2 = rollouts.events([rollout("failed")], seen, SUNDAY + dt.timedelta(days=1, minutes=1))
        self.assertEqual([k for k, _ in said], ["state:failed"])
        self.assertIn("failed or was stopped. DRE please take a look", said[0][1])
        done = rollout("complete", b1=[subnet(IO67A, "complete")], b2=[subnet(SHEFU, "complete"), subnet(NNS, "complete")])
        said, _ = rollouts.events([done], seen, SUNDAY + dt.timedelta(days=8))
        self.assertEqual([t for _, t in said], ["The rollout of rc--2026-12-03_11-52 is complete: 3 subnets on GuestOS d3a3e2bb."])

    def test_an_error_is_never_said_twice_however_much_else_happens(self) -> None:
        many = [subnet(f"s{i:04d}-aaaaa", "waiting_for_alerts_gone") for i in range(30)]
        t0 = SUNDAY + dt.timedelta(days=1)
        failing = rollout("upgrading_subnets", b1=[subnet(IO67A, "error", "Task x in state Failed")], b2=many)
        said, seen = rollouts.events([failing], {}, t0)
        self.assertEqual(len(said), 1)  # the error
        said, seen = rollouts.events([failing], seen, t0 + dt.timedelta(minutes=25))
        self.assertEqual(len(said), 30)  # 30 holds
        cleared = rollout("upgrading_subnets", b1=[subnet(IO67A, "error", "Task x in state Failed")],
                          b2=[{**s, "state": "complete"} for s in many])
        said, seen = rollouts.events([cleared], seen, t0 + dt.timedelta(minutes=30))
        self.assertEqual(len(said), 30)  # 30 clearings, 61 keys in all
        said, _ = rollouts.events([cleared], seen, t0 + dt.timedelta(minutes=31))
        self.assertEqual(said, [])  # the error, still on the dashboard, isn't said again

    def test_a_failed_rollout_seen_first_is_left_alone(self) -> None:
        said, _ = rollouts.events([rollout("failed", b1=[subnet(IO67A, "error", "x")])], {}, SUNDAY + dt.timedelta(days=1))
        self.assertEqual(said, [])

    def test_old_rollouts_are_ignored(self) -> None:
        said, seen = rollouts.events([rollout("problem", dispatched=SUNDAY - dt.timedelta(days=30),
                                              b1=[subnet(IO67A, "error", "x")])], {}, SUNDAY)
        self.assertEqual((said, seen), ([], {}))


class FetchTest(unittest.TestCase):
    def test_the_dashboard_list_is_read(self) -> None:
        urls: list[str] = []
        self.assertEqual(len(rollouts.fetch(dashboard([rollout(), {"no": "name"}], urls))), 1)
        self.assertEqual(urls, [rollouts.API])

    def test_failures_name_how_without_response_text(self) -> None:
        def down(req: Any, timeout: float = 0) -> io.BytesIO:
            raise urllib.error.URLError("secret detail")

        for opener, expected in ((down, "rollout dashboard: URLError"),
                                 (dashboard({"error": "x"}), "rollout dashboard: not a list of rollouts")):
            with self.assertRaises(rollouts.Unavailable) as ctx:
                rollouts.fetch(opener)
            self.assertEqual(str(ctx.exception), expected)
            self.assertEqual(release_bot.error_reason(ctx.exception), expected)

    def test_the_lookup_summarizes_the_latest_rollouts(self) -> None:
        held = rollout("upgrading_subnets", b1=[subnet(IO67A, "waiting_for_alerts_gone", "Task batch_1.wait_until_no_alerts.0 in state Running")])
        old = rollout("complete", name="rc--2026-11-27_03-20", dispatched=SUNDAY - dt.timedelta(days=7),
                      b1=[subnet(IO67A, "complete")], b2=[subnet(SHEFU, "complete"), subnet(NNS, "complete")])
        look = lookups.Lookups(gh_for(run()), opener=dashboard([held, old]), now=lambda: SUNDAY + dt.timedelta(days=1))
        out, failed = look.run("rollouts", {})
        self.assertFalse(failed)
        active, done = json.loads(out)["rollouts"]
        self.assertEqual((active["state"], active["guestos"], active["batches"], active["batches_complete"]),
                         ("upgrading_subnets", "d3a3e2bb", 2, 0))
        self.assertEqual(active["unfinished"][0], {"batch": 1, "planned": "Mon 07 Dec 09:00 UTC",
                                                   "subnets": {"waiting_for_alerts_gone": ["io67a"]},
                                                   "airflow": "Task batch_1.wait_until_no_alerts.0 in state Running"})
        self.assertEqual(active["unfinished"][1]["subnets"], {"pending": ["shefu", "tdb26"]})
        self.assertEqual((done["state"], done["batches_complete"]), ("complete", 2))
        self.assertNotIn("unfinished", done)  # a finished rollout is only counted


class BotRolloutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name, value in (("ROLLOUTS", True), ("REPLY", True), ("THREAD", False)):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.answers = loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"})
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": True, "id": "MSG-P", "message": ""}
        self.data: list[dict[str, Any]] = [rollout()]
        self.urls: list[str] = []
        self.now = SUNDAY + dt.timedelta(minutes=2)
        self.clock = 1000.0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def bot(self) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh_for(run()), now=lambda: self.now,
                  clock=lambda: self.clock, opener=dashboard(lambda: copy.deepcopy(self.data), self.urls))
        bot.load_state()
        return bot, fake

    @staticmethod
    def posts(fake: FakeCanisters) -> list[str]:
        return [args for _, m, args in fake.calls if m == "postMessage"]

    def test_news_is_looked_for_once_a_minute_and_said_by_the_turn(self) -> None:
        bot, fake = self.bot()
        self.assertTrue(bot.has_news())
        self.assertEqual(len(self.urls), 1)
        self.clock += 30
        bot.has_news()
        self.assertEqual(len(self.urls), 1)  # not again within the minute
        bot.iteration(heartbeat=False)
        journal = [a for _, m, a in fake.calls if m == "journalAppend"][0]
        self.assertIn("Rollouts: 1 said.", journal)
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn("The rollout of rc--2026-12-03_11-52 has started", posts[0])
        self.assertIn(', "", vec {}', posts[0])  # a message of its own in the channel
        bot2, fake2 = self.bot()
        self.clock += 60
        self.assertFalse(bot2.has_news())  # said: nothing new
        bot2.iteration(heartbeat=False)
        self.assertEqual(self.posts(fake2), [])

    def test_a_hold_names_the_alerts_holding_it(self) -> None:
        self.data = [rollout("upgrading_subnets", dispatched=SUNDAY - dt.timedelta(days=1),
                             b1=[subnet(IO67A, "waiting_for_alerts_gone", "Task batch_1.wait_until_no_alerts.0 in state Running")])]
        gate: list[str] = []

        def opener(req: Any, timeout: float = 0) -> io.BytesIO:
            if req.full_url == rollouts.API:
                return io.BytesIO(json.dumps(self.data).encode())
            gate.append(req.data.decode())
            return io.BytesIO(json.dumps({"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {"alertname": "IC_Subnet_SlowFinalization", "ic_subnet": IO67A}, "value": [1, "3"]}]}}).encode())

        bot, fake = self.bot()
        bot.opener = opener
        bot.iteration(heartbeat=False)  # first look: the clock starts
        self.now += dt.timedelta(minutes=25)
        bot2, fake2 = self.bot()
        bot2.opener = opener
        bot2.iteration(heartbeat=False)
        posts = self.posts(fake2)
        self.assertEqual(len(posts), 1)
        self.assertIn("is held: subnet io67a (batch 1)", posts[0])
        self.assertIn("Alerts holding it: IC_Subnet_SlowFinalization.", posts[0])
        self.assertIn("ic_subnet%3D%22" + IO67A, gate[0])  # the gate's own query, for that subnet
        self.assertIn("severity%3D%22page%22", gate[0])

    def test_a_hold_found_between_turns_keeps_its_clock(self) -> None:
        self.data = [rollout("upgrading_subnets", dispatched=SUNDAY - dt.timedelta(days=1),
                             b1=[subnet(IO67A, "waiting_for_alerts_gone")])]
        bot, _ = self.bot()
        self.assertFalse(bot.has_news())  # nothing to say yet, but the hold's start is kept
        self.assertIn(IO67A, json.loads((self.dir / "state.json").read_text())["rollouts"]["rc--2026-12-03_11-52"]["held"])
        for minutes in (5, 10, 15):
            self.now += dt.timedelta(minutes=5)
            self.clock += 300
            self.assertFalse(bot.has_news())
        self.now += dt.timedelta(minutes=6)
        self.clock += 360
        self.assertTrue(bot.has_news())  # 21 minutes after it was first seen, not 1

    def test_off_by_default(self) -> None:
        with mock.patch.object(release_bot, "ROLLOUTS", False):
            bot, fake = self.bot()
            self.assertFalse(bot.has_news())
            bot.iteration(heartbeat=False)
        self.assertEqual((self.urls, self.posts(fake)), ([], []))

    def test_an_unreachable_dashboard_is_counted_as_trouble(self) -> None:
        def down(req: Any, timeout: float = 0) -> io.BytesIO:
            raise urllib.error.URLError("no route")

        for _ in range(2):
            bot, fake = self.bot()
            bot.opener = down
            bot.iteration(heartbeat=False)
        posts = self.posts(fake)
        self.assertIn("errors in my rollout watch (the rollout dashboard): 2 failures in a row", posts[0])
        self.assertIn("the last one: rollout dashboard: URLError", posts[0])


if __name__ == "__main__":
    unittest.main()
