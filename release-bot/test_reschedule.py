"""Tests for changing the rollout in progress (reschedule.py, Bot.reschedule, Bot.reschedule_turn)."""

from __future__ import annotations

import ast
import datetime as dt
import io
import json
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any, Callable, ContextManager
from unittest import mock

import airflow
import release_bot
import reschedule
import rollouts
import think
from release_bot import EXPECTED_MEMBER, OPEN_MESSAGING, Bot
from test_base import gh_for, run
from test_pause import LOGIN_PAGE
from test_release_bot import FakeCanisters, loop_answers
from test_rollouts import AIRFLOW, IO67A, NNS, SHEFU

UTC = dt.timezone.utc
TUE_15 = dt.datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
REV = "d3a3e2bbf45554f2bd8164b877df31f9ff758740"
OLD = "rc--2026-12-03_11-52"
NEW = f"{OLD}_rescheduled_at_2026-12-08_15-00"
PAE4O = "pae4o-o6dxf-xki7q-ezclx-znyd6-fnk6w-vkv5z-5lfwh-xym2i-otrrw-fqe"
QJ5WI = "qj5wi-pyua5-sua37-74fbc-yr3we-tgfdp-evua6-7e5ky-sv6r5-ofbti-oae"
CSYJ4 = "csyj4-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aae"
EQ6EN = "eq6en-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aae"
UZR34 = "uzr34-akd3s-xrdag-3ql62-ocgoh-ld2ao-tamcv-54e7j-krwgb-2gm4z-oqe"
PZP6E = "pzp6e-ekpqk-3c5x7-2h6so-njoeq-mt45d-h3h6c-q3mxf-vpeq5-fk5o7-yae"
MAINNET = [IO67A, SHEFU, PAE4O, QJ5WI, CSYJ4, EQ6EN, UZR34, PZP6E, NNS]


def sub(sid: str, state: str = "pending", rev: str = REV) -> dict[str, Any]:
    return {"subnet_id": sid, "git_revision": rev, "state": state, "comment": "", "display_url": AIRFLOW}


def batch(start: str, *subnets: dict[str, Any], started: bool = False) -> dict[str, Any]:
    return {"planned_start_time": start, "actual_start_time": start if started else None, "end_time": None,
            "subnets": list(subnets)}


def this_week(name: str = OLD, **over: Any) -> dict[str, Any]:
    """Like Tuesday afternoon's rollout: batch 1 (Monday) and 5 (uzr34, today) done, 7 tomorrow with pae4o,
    8 tomorrow too, 14 Thursday with pzp6e, 30 the NNS next Monday."""
    r = {"name": name, "display_url": AIRFLOW, "note": None, "state": "upgrading_subnets",
         "dispatch_time": "2026-12-06T18:00:40Z", "update_count": 1,
         "conf": {"git_revision": REV, "plan": "...", "simulate": False},
         "batches": {"1": batch("2026-12-07T09:00:00Z", sub(IO67A, "complete"), started=True),
                     "5": batch("2026-12-08T11:00:00Z", sub(UZR34, "complete"), started=True),
                     "7": batch("2026-12-09T07:00:00Z", sub(PAE4O, "waiting"), sub(CSYJ4, "waiting")),
                     "8": batch("2026-12-09T09:00:00Z", sub(EQ6EN), sub(SHEFU, rev="a" * 40)),
                     "14": batch("2026-12-10T13:00:00Z", sub(PZP6E)),
                     "30": batch("2026-12-14T07:00:00Z", sub(NNS))}}
    return r | over


def parse_plan_yaml(text: str) -> dict[str, Any]:
    """Read back the block YAML plan_text writes (the bot's image has no YAML library; this reads its one shape)."""
    out: dict[str, Any] = {}
    day: dict[str, Any] = {}
    slot: dict[str, Any] = {}
    for line in text.splitlines():
        indent, body = len(line) - len(line.lstrip()), line.strip()
        if indent == 0:
            day = out.setdefault(json.loads(body[:-1]), {})
        elif indent == 2:
            slot = day.setdefault(json.loads(body[:-1]), {"subnets": []})
        elif body.startswith("batch: "):
            slot["batch"] = int(body.split(": ", 1)[1])
        elif body.startswith("- subnet: "):
            slot["subnets"].append({"subnet": json.loads(body.split(": ", 1)[1])})
        elif body.startswith("git_revision: "):
            slot["subnets"][-1]["git_revision"] = json.loads(body.split(": ", 1)[1])
    return {d: {t: {"batch": v["batch"], "subnets": v["subnets"]} for t, v in slots.items()} for d, slots in out.items()}


class WeekTest(unittest.TestCase):
    def test_days_as_the_new_run_will_read_them(self) -> None:
        days = reschedule.week_days(TUE_15)
        self.assertEqual(days["Monday"], dt.date(2026, 12, 7))
        self.assertEqual(days["Wednesday"], dt.date(2026, 12, 9))
        self.assertEqual(days["Monday next week"], dt.date(2026, 12, 14))
        self.assertEqual(reschedule.day_name(dt.date(2026, 12, 9), TUE_15), "Wednesday")
        self.assertEqual(reschedule.day_name(dt.date(2026, 12, 14), TUE_15), "Monday next week")

    def test_on_a_weekend_every_day_is_next_weeks(self) -> None:
        sat = dt.datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
        self.assertEqual(reschedule.day_name(dt.date(2026, 12, 14), sat), "Monday")
        with self.assertRaises(reschedule.Refused):
            reschedule.day_name(dt.date(2026, 12, 10), sat)  # this Thursday can't be named on Saturday


class PlanTest(unittest.TestCase):
    def test_what_remains_leaves_out_what_is_done(self) -> None:
        left = reschedule.remaining(this_week())
        self.assertEqual(sorted(left), [7, 8, 14, 30])
        self.assertEqual(left[8][1], [(EQ6EN, REV), (SHEFU, "a" * 40)])  # each subnet keeps its revision

    def test_a_batch_on_its_way_is_refused(self) -> None:
        r = this_week()
        r["batches"]["7"]["subnets"][0]["state"] = "proposing"
        with self.assertRaisesRegex(reschedule.Refused, "Batch 7 is being upgraded right now"):
            reschedule.remaining(r)

    def test_move_add_and_the_plan_it_makes(self) -> None:
        left = reschedule.remaining(this_week())
        out = reschedule.apply(left, [(QJ5WI, REV, 7), (EQ6EN, REV, 7)])
        self.assertEqual(out[7][1], [(PAE4O, REV), (CSYJ4, REV), (QJ5WI, REV), (EQ6EN, REV)])
        self.assertEqual(out[8][1], [(SHEFU, "a" * 40)])
        plan = reschedule.plan(out, TUE_15)
        self.assertEqual(list(plan), ["Wednesday", "Thursday", "Monday next week"])
        self.assertEqual(plan["Wednesday"]["07:00"]["batch"], 7)
        self.assertEqual(plan["Wednesday"]["07:00"]["subnets"][2], {"subnet": QJ5WI, "git_revision": REV})
        self.assertEqual(plan["Monday next week"]["07:00"], {"batch": 30, "subnets": [{"subnet": NNS, "git_revision": REV}]})
        text = reschedule.plan_text(plan)
        # The DAG renders params as native objects: the plan must not read as a Python literal, or `schedule`
        # gets a dict instead of YAML text (the first live try failed so).
        with self.assertRaises((ValueError, SyntaxError)):
            ast.literal_eval(text)
        self.assertTrue(text.startswith('"Wednesday":\n  "07:00":\n    batch: 7\n    subnets:\n'
                                        f'      - subnet: "{PAE4O}"\n        git_revision: "{REV}"\n'))
        self.assertEqual(parse_plan_yaml(text), plan)

    def test_a_batch_left_empty_goes(self) -> None:
        r = this_week()
        r["batches"]["8"]["subnets"] = [sub(EQ6EN)]
        out = reschedule.apply(reschedule.remaining(r), [(EQ6EN, REV, 7)])
        self.assertNotIn(8, out)

    def test_only_into_a_batch_still_to_come(self) -> None:
        with self.assertRaisesRegex(reschedule.Refused, "Batch 5 has already started or isn't in the plan; "
                                                        "batches still to come: 7, 8, 14, 30."):
            reschedule.apply(reschedule.remaining(this_week()), [(QJ5WI, REV, 5)])

    def test_pzp6e_stays_a_day_after_uzr34(self) -> None:
        r = this_week()
        r["batches"]["5"] = batch("2026-12-10T07:00:00Z", sub(UZR34))  # not done yet in this one
        with self.assertRaisesRegex(reschedule.Refused, "pzp6e within a day of uzr34"):
            reschedule.apply(reschedule.remaining(r), [(UZR34, REV, 14)])  # same batch as pzp6e

    def test_the_new_runs_schedule_is_checked(self) -> None:
        out = reschedule.apply(reschedule.remaining(this_week()), [(QJ5WI, REV, 7)])
        want = reschedule.expected(out)
        good = this_week(NEW)
        good["batches"] = {"7": batch("2026-12-09T07:00:00Z", sub(PAE4O), sub(CSYJ4), sub(QJ5WI)),
                           "8": batch("2026-12-09T09:00:00Z", sub(EQ6EN), sub(SHEFU, rev="a" * 40)),
                           "14": batch("2026-12-10T13:00:00Z", sub(PZP6E)),
                           "30": batch("2026-12-14T07:00:00Z", sub(NNS))}
        self.assertIsNone(reschedule.mismatch(good, want))
        shifted = json.loads(json.dumps(good))
        shifted["batches"]["7"]["planned_start_time"] = "2026-12-16T07:00:00Z"  # a week off
        self.assertEqual(reschedule.mismatch(shifted, want),
                         "batch 7 is planned for Wed 16 Dec 07:00 UTC, not Wed 09 Dec 07:00 UTC")
        other_rev = json.loads(json.dumps(good))
        other_rev["batches"]["8"]["subnets"][1]["git_revision"] = REV  # SHEFU should stay on its own revision
        self.assertEqual(reschedule.mismatch(other_rev, want), "batch 8 has a subnet on another GuestOS revision than asked")
        missing = json.loads(json.dumps(good))
        del missing["batches"]["30"]
        self.assertEqual(reschedule.mismatch(missing, want), "its batches are 7, 8, 14, not 7, 8, 14, 30")


class ParseTest(unittest.TestCase):
    def test_reschedule_needs_subnets_and_a_batch(self) -> None:
        self.assertEqual(think.parse_choice({"action": "reschedule", "subnets": ["QJ5WI"], "batch": 7}),
                         {"action": "reschedule", "subnets": ["qj5wi"], "batch": 7})
        for bad in ({"subnets": ["qj5wi"]}, {"subnets": ["qj5wi"], "batch": "7"}, {"subnets": ["qj5wi"], "batch": 31},
                    {"subnets": ["qj5wi"], "batch": True}, {"subnets": [], "batch": 7}):
            self.assertEqual(think.parse_choice({"action": "reschedule", **bad}), {"action": "none", "reply": ""}, bad)
        self.assertNotIn("upgrade_subnets", think.ACTIONS)


class FakeAirflow:
    """Airflow: login, the rollout DAG, its runs (state, conf), a run's schedule task, triggering and run state."""

    def __init__(self) -> None:
        self.paused = False
        old_conf = {"git_revision": REV, "plan": "...", "simulate": False}
        self.runs: dict[str, dict[str, Any]] = {OLD: {"state": "running", "conf": old_conf}}
        self.schedule = "success"
        self.calls: list[tuple[str, str]] = []

    def __call__(self, req: Any, timeout: float = 0) -> Any:
        path = urllib.parse.unquote(req.full_url.removeprefix(airflow.BASE))
        method = req.get_method()
        self.calls.append((method, path))
        if path == "/login/":
            return io.BytesIO(LOGIN_PAGE if method == "GET" else b"<html>home</html>")
        dag = f"/api/v1/dags/{airflow.SUBNETS_DAG}"
        if path == dag:
            return io.BytesIO(json.dumps({"is_paused": self.paused}).encode())
        if path == f"{dag}/dagRuns" and method == "POST":
            body = json.loads(req.data)
            if body["dag_run_id"] in self.runs:
                raise urllib.error.HTTPError(req.full_url, 409, "exists", {}, None)  # type: ignore[arg-type]
            self.runs[body["dag_run_id"]] = {"state": "queued", "conf": body["conf"]}
            return io.BytesIO(json.dumps({"dag_run_id": body["dag_run_id"]}).encode())
        m = re.fullmatch(rf"{dag}/dagRuns/([^/]+)(/taskInstances/schedule)?", path)
        assert m, path
        run_id = m.group(1)
        if m.group(2):
            return io.BytesIO(json.dumps({"state": self.schedule}).encode())
        if method == "PATCH":
            self.runs[run_id]["state"] = json.loads(req.data)["state"]
        return io.BytesIO(json.dumps({"dag_run_id": run_id, **self.runs[run_id]}).encode())


class RescheduleHarness(unittest.TestCase):
    """Tuesday afternoon with this week's rollout in progress: fake Airflow, dashboard and replica metrics."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.creds = self.dir / "credentials"
        self.creds.write_text("bot:s3cret\n")
        switches: list[tuple[str, Any]] = [("THREAD", False), ("REPLY", True), ("ROLLOUTS", False), ("RESCHEDULE", True),
                                           ("OPERATORS", frozenset({"M-8000342"}))]
        for name, value in switches:
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        creds = mock.patch.object(airflow, "CREDENTIALS_FILE", str(self.creds))
        creds.start()
        self.addCleanup(creds.stop)
        self.answers = loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"})
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": True, "id": "MSG-P", "message": ""}
        self.rollouts = [this_week()]
        self.airflow = FakeAirflow()
        self.now = TUE_15
        (self.dir / "state.json").write_text("{}")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def opener(self, req: Any, timeout: float = 0) -> io.BytesIO:
        if req.full_url == rollouts.API:
            return io.BytesIO(json.dumps(self.rollouts).encode())
        query = urllib.parse.parse_qs(req.data.decode())["query"][0]
        prefix = re.search(r'ic_subnet=~"([a-z0-9-]+)\.\*"', query)
        assert prefix, query
        rows = [{"metric": {"ic_subnet": s}, "value": [1, "13"]} for s in MAINNET if s.startswith(prefix.group(1))]
        return io.BytesIO(json.dumps({"status": "success", "data": {"resultType": "vector", "result": rows}}).encode())

    def bot(self) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh_for(run()), now=lambda: self.now,
                  opener=self.opener, airflow_open=self.airflow)
        bot.load_state()
        return bot, fake

    def ask(self, *subnets: str, batch_no: int = 7) -> str:
        bot, _ = self.bot()
        text = bot.reschedule({"action": "reschedule", "subnets": list(subnets), "batch": batch_no},
                              {"id": "MSG-9", "replyTo": "MSG-1"}, {})
        bot.save_state()
        return text

    def state(self) -> dict[str, Any]:
        return dict(json.loads((self.dir / "state.json").read_text()))

    def new_run_view(self, extra: str = QJ5WI) -> dict[str, Any]:
        r = this_week(NEW, dispatch_time="2026-12-08T15:00:30Z")
        r["batches"] = {"7": batch("2026-12-09T07:00:00Z", sub(PAE4O), sub(CSYJ4), sub(extra)),
                        "8": batch("2026-12-09T09:00:00Z", sub(EQ6EN), sub(SHEFU, rev="a" * 40)),
                        "14": batch("2026-12-10T13:00:00Z", sub(PZP6E)),
                        "30": batch("2026-12-14T07:00:00Z", sub(NNS))}
        return r

    @staticmethod
    def posts(fake: FakeCanisters) -> list[str]:
        return [args for _, m, args in fake.calls if m == "postMessage"]


class BotRescheduleTest(RescheduleHarness):
    def test_adding_qj5wi_to_batch_7_replaces_the_run_once_its_plan_checks_out(self) -> None:
        text = self.ask("qj5wi")
        self.assertIn(f"Changing this week's rollout: qj5wi added to batch 7. I started {NEW} with the plan from "
                      f"batch 7 on (Wed 09 Dec 07:00 UTC); once Airflow shows it planned right, I stop {OLD}", text)
        conf = self.airflow.runs[NEW]["conf"]
        self.assertEqual((conf["git_revision"], conf["simulate"]), (REV, False))  # the old run's params
        plan = parse_plan_yaml(conf["plan"])
        self.assertEqual(plan["Wednesday"]["07:00"], {"batch": 7, "subnets": [
            {"subnet": PAE4O, "git_revision": REV}, {"subnet": CSYJ4, "git_revision": REV},
            {"subnet": QJ5WI, "git_revision": REV}]})
        self.assertNotIn("Monday", plan)  # batches done are left out
        self.assertEqual(self.airflow.runs[OLD]["state"], "running")  # untouched until the new plan checks out
        self.assertEqual(self.state()["reschedule"]["phase"], "checking")
        # The new run's schedule ran; the dashboard shows it as planned.
        self.rollouts = [this_week(), self.new_run_view()]
        bot, fake = self.bot()
        self.assertTrue(bot.has_news())
        note = bot.turn()
        self.assertEqual(self.airflow.runs[OLD]["state"], "failed")
        self.assertEqual(self.airflow.runs[NEW]["state"], "queued")
        self.assertIn(f"Done: qj5wi added to batch 7. {NEW} now runs the rollout", self.posts(fake)[0])
        self.assertIn('"MSG-1", vec {}', self.posts(fake)[0])  # in the request's thread
        self.assertIn("Rollout change: done.", note)
        self.assertIn("state:failed", self.state()["rollouts"][OLD]["said"])  # the watch won't call it trouble
        bot2, _ = self.bot()
        self.assertFalse(bot2.has_news())

    def test_moving_a_subnet_from_a_later_batch(self) -> None:
        self.assertIn("eq6en moved from batch 8 to batch 7", self.ask("eq6en"))
        plan = parse_plan_yaml(self.airflow.runs[NEW]["conf"]["plan"])
        self.assertEqual([s["subnet"] for s in plan["Wednesday"]["09:00"]["subnets"]], [SHEFU])
        self.assertEqual(plan["Wednesday"]["09:00"]["subnets"][0]["git_revision"], "a" * 40)

    def test_a_plan_that_comes_out_wrong_cancels_the_new_run(self) -> None:
        self.ask("qj5wi")
        self.rollouts = [this_week(), self.new_run_view(extra=EQ6EN)]  # not what was asked
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual((self.airflow.runs[NEW]["state"], self.airflow.runs[OLD]["state"]), ("failed", "running"))
        self.assertIn(f"I didn't change the rollout: the new run isn't planned as asked (batch 7 doesn't hold the "
                      f"subnets it should). I stopped {NEW}, and {OLD} goes on as it was.", self.posts(fake)[0])

    def test_a_refused_plan_or_a_slow_one_cancels_too(self) -> None:
        def refused() -> None:
            self.airflow.schedule = "failed"

        def slow() -> None:
            self.airflow.schedule = "running"
            self.now = TUE_15 + dt.timedelta(minutes=25)

        for setup, words in ((refused, "refused by Airflow (schedule failed)"), (slow, "didn't come out in time")):
            with self.subTest(words=words):
                (self.dir / "state.json").write_text("{}")
                self.airflow, self.now = FakeAirflow(), TUE_15
                self.ask("qj5wi")
                setup()
                bot, fake = self.bot()
                bot.turn()
                self.assertIn(words, self.posts(fake)[0])
                self.assertEqual(self.airflow.runs[OLD]["state"], "running")

    def test_a_batch_of_the_old_run_starting_meanwhile_cancels(self) -> None:
        self.ask("qj5wi")
        old = this_week()
        old["batches"]["7"]["subnets"][0]["state"] = "proposing"
        self.rollouts = [old, self.new_run_view()]
        bot, fake = self.bot()
        bot.turn()
        self.assertIn("a batch of the old run started meanwhile", self.posts(fake)[0])
        self.assertEqual(self.airflow.runs[OLD]["state"], "running")

    def test_a_trigger_error_after_the_run_started_is_still_watched(self) -> None:
        real = self.airflow.__call__

        def flaky(req: Any, timeout: float = 0) -> Any:
            out = real(req, timeout)
            if req.get_method() == "POST" and req.full_url.endswith("/dagRuns"):
                raise urllib.error.URLError("timed out")  # the run was created, the answer lost
            return out

        self.airflow.__call__ = flaky  # type: ignore[method-assign]
        bot, _ = self.bot()
        bot.airflow_open = flaky
        text = bot.reschedule({"action": "reschedule", "subnets": ["qj5wi"], "batch": 7}, {"id": "MSG-9"}, {})
        self.assertIn("gave an error (Airflow POST /api/v1/dags/rollout_ic_os_to_mainnet_subnets/dagRuns: URLError), "
                      "but it may have started: I'm checking it", text)
        self.assertEqual(bot.state["reschedule"]["phase"], "checking")

    def test_while_waiting_it_only_waits(self) -> None:
        self.ask("qj5wi")
        self.airflow.schedule = "running"
        bot, fake = self.bot()
        self.assertIn("Rollout change: waiting for the new run's plan.", bot.turn())
        self.assertEqual(self.posts(fake), [])

    def test_what_it_refuses(self) -> None:
        cases = [
            ("tdb26", 7, "I don't move the NNS subnet"),
            ("pzp6e", 7, "I don't move pzp6e"),
            ("io67a", 7, "io67a is already upgraded (batch 1)."),
            ("pae4o", 7, "pae4o is already in batch 7."),
            ("zzzzz", 7, "I can't find a subnet zzzzz on IC mainnet."),
            ("qj5wi", 5, "Batch 5 has already started or isn't in the plan"),
        ]
        for name, batch_no, words in cases:
            with self.subTest(words=words):
                self.assertIn(words, self.ask(name, batch_no=batch_no))
        self.assertEqual(list(self.airflow.runs), [OLD])

    def test_when_it_wont_change_the_rollout(self) -> None:
        mid = this_week()
        mid["batches"]["7"]["subnets"][0]["state"] = "waiting_for_adoption"
        cases: list[tuple[Callable[[], ContextManager[Any]], str]] = [
            (lambda: mock.patch.object(release_bot, "RESCHEDULE", False), "switched off for me"),
            (lambda: mock.patch.object(self, "rollouts", [mid]), "Batch 7 is being upgraded right now"),
            (lambda: mock.patch.object(self, "now", dt.datetime(2026, 12, 9, 6, 50, tzinfo=UTC)),
             "The next batch starts at Wed 09 Dec 07:00 UTC, too soon"),
            (lambda: mock.patch.object(self, "rollouts", [this_week(), this_week("manual__x")]), "Two rollouts are in progress"),
            (lambda: mock.patch.object(self.airflow, "paused", True), "The rollout is paused in Airflow"),
            (lambda: mock.patch.dict(self.airflow.runs[OLD], {"state": "queued"}), "is queued, not running"),
            (lambda: mock.patch.dict(self.state_file_patch(), {}), "I'm already changing the rollout"),
        ]
        for patch, words in cases:
            with self.subTest(words=words), patch():
                self.assertIn(words, self.ask("qj5wi"))
                self.assertNotIn(NEW, self.airflow.runs)
            (self.dir / "state.json").write_text("{}")

    def state_file_patch(self) -> dict[str, Any]:
        (self.dir / "state.json").write_text(json.dumps({"reschedule": {"phase": "checking", "what": "x"}}))
        return {}

    def test_the_instruction_reaches_it(self) -> None:
        self.answers[(release_bot.OPEN_AGENTS, "agentThink")] = lambda _a: {
            "ok": True, "message": "", "body": json.dumps({"content": [{"type": "text", "text": json.dumps(
                {"action": "reschedule", "subnets": ["qj5wi"], "batch": 7})}]})}
        bot, _ = self.bot()
        text = bot.instruction({"id": "MSG-9", "author": "M-8000342", "text": "add qj5wi to tomorrow's batch",
                                "replyTo": "MSG-1"}, {})
        self.assertIn("qj5wi added to batch 7", text)


if __name__ == "__main__":
    unittest.main()
