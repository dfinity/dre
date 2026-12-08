"""Tests for the thread a mention is in reaching the AI, and for upgrading subnets outside the
rollout's batches (think.upgrade_subnets, airflow.Airflow.trigger, Bot.upgrade_subnets)."""

from __future__ import annotations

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
import rollouts
import think
from release_bot import EXPECTED_MEMBER, OPEN_AGENTS, OPEN_MESSAGING, Bot
from test_base import ai, gh_for, run
from test_pause import LOGIN_PAGE
from test_release_bot import FakeCanisters, loop_answers, person_mention
from test_rollouts import IO67A, NNS, SHEFU, rollout, subnet

UTC = dt.timezone.utc
MONDAY_10 = dt.datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
REV = "d3a3e2bbf45554f2bd8164b877df31f9ff758740"
OPERATOR = "M-8000342"
STEFAN = "M-8000777"
PAE4O = "pae4o-o6dxf-xki7q-ezclx-znyd6-fnk6w-vkv5z-5lfwh-xym2i-otrrw-fqe"
QJ5WI = "qj5wi-pyua5-sua37-74fbc-yr3we-tgfdp-evua6-7e5ky-sv6r5-ofbti-oae"
UZR34 = "uzr34-akd3s-xrdag-3ql62-ocgoh-ld2ao-tamcv-54e7j-krwgb-2gm4z-oqe"
PZP6E = "pzp6e-ekpqk-3c5x7-2h6so-njoeq-mt45d-h3h6c-q3mxf-vpeq5-fk5o7-yae"
MAINNET = [IO67A, NNS, SHEFU, PAE4O, QJ5WI, UZR34, PZP6E]


def this_week() -> dict[str, Any]:
    """This week's rollout: batch 1 (io67a) upgraded, batch 2 (pae4o, NNS) on Tuesday 07:00. qj5wi isn't in it."""
    r = rollout("upgrading_subnets", b1=[subnet(IO67A, "complete")], b2=[subnet(PAE4O, "waiting"), subnet(NNS)])
    r["batches"]["1"]["actual_start_time"] = "2026-12-07T09:00:05Z"
    return r


class FakeAirflow:
    """Airflow's webserver: login, the two DAGs, and starting runs of the one-subnet DAG."""

    def __init__(self, paused: tuple[str, ...] = (), post_status: int = 200) -> None:
        self.paused = set(paused)
        self.post_status = post_status
        self.runs: dict[str, dict[str, Any]] = {}  # queued: none finishes during a test
        self.done: list[str] = []  # runs that finished earlier today
        self.calls: list[tuple[str, str]] = []

    def __call__(self, req: Any, timeout: float = 0) -> Any:
        path = req.full_url.removeprefix(airflow.BASE)
        self.calls.append((req.get_method(), path))
        if path == "/login/":
            return io.BytesIO(LOGIN_PAGE if req.get_method() == "GET" else b"<html>home</html>")
        m = re.fullmatch(r"/api/v1/dags/([a-z_]+)(/dagRuns)?(\?.*)?", path)
        assert m, path
        dag_id = m.group(1)
        if m.group(2) and req.get_method() == "GET":  # every run here is still queued
            q = urllib.parse.parse_qs(m.group(3)[1:])
            limit, offset = int(q["limit"][0]), int(q["offset"][0])
            rows: list[dict[str, Any]]
            if "execution_date_gte" in q:  # today's runs, finished ones too
                rows = [{"dag_run_id": k} for k in [*self.done, *self.runs]]
            else:
                assert q["state"] == ["queued", "running"], path
                rows = [{"dag_run_id": k, "conf": v} for k, v in self.runs.items()]
            return io.BytesIO(json.dumps({"dag_runs": rows[offset:offset + limit], "total_entries": len(rows)}).encode())
        if m.group(2):
            if self.post_status != 200:
                raise urllib.error.HTTPError(req.full_url, self.post_status, "nope", {}, None)  # type: ignore[arg-type]
            body = json.loads(req.data)
            if body["dag_run_id"] in self.runs:
                raise urllib.error.HTTPError(req.full_url, 409, "exists", {}, None)  # type: ignore[arg-type]
            self.runs[body["dag_run_id"]] = body["conf"]
            return io.BytesIO(json.dumps({"dag_id": dag_id, "dag_run_id": body["dag_run_id"]}).encode())
        return io.BytesIO(json.dumps({"dag_id": dag_id, "is_paused": dag_id in self.paused}).encode())


class ThreadPromptTest(unittest.TestCase):
    def test_the_thread_comes_before_the_message_oldest_first_and_cut(self) -> None:
        text = think.with_thread("check this", [("M-1", "can we move pae4o?"), ("M-2", "x" * 1000)])
        self.assertTrue(text.startswith("Earlier in this thread, oldest first:\n[M-1] can we move pae4o?\n[M-2] x"))
        self.assertTrue(text.endswith("\n\nThe message to you:\ncheck this"))
        self.assertLess(len(text), 600)
        many = think.with_thread("go", [(f"M-{i}", f"m{i}") for i in range(20)])
        self.assertNotIn("[M-11] m11", many)
        self.assertIn("[M-12] m12", many)
        self.assertEqual(think.with_thread("alone", []), "alone")

    def test_both_prompts_say_how_to_handle_a_change_no_action_makes(self) -> None:
        for raw in (think.instruction_prompt("check this", "Facts.", []), think.system_prompt("Facts.", [])):
            prompt = " ".join(raw.split())
            self.assertIn("never answer a request for a change with only a status report", prompt)
            self.assertIn("the request is in the earlier messages", prompt)
            self.assertIn("- upgrade_subnets:", prompt)


class ParseUpgradeTest(unittest.TestCase):
    def test_subnets_and_start(self) -> None:
        got = think.parse_choice({"action": "upgrade_subnets", "subnets": ["pae4o", "QJ5WI", "pae4o"],
                                  "start": "2026-12-08T07:00:00Z"})
        self.assertEqual(got, {"action": "upgrade_subnets", "subnets": ["pae4o", "qj5wi"],
                               "start": "2026-12-08T07:00:00+00:00"})
        self.assertEqual(think.parse_choice({"action": "upgrade_subnets", "subnets": [PAE4O], "start": "soon"}),
                         {"action": "upgrade_subnets", "subnets": [PAE4O], "start": think.INVALID_START})
        for blank in (" ", None):
            self.assertEqual(think.parse_choice({"action": "upgrade_subnets", "subnets": [PAE4O], "start": blank}),
                             {"action": "upgrade_subnets", "subnets": [PAE4O]})
        for odd in (1796721248, ["2026-12-08T07:00:00Z"], True):
            self.assertEqual(think.parse_choice({"action": "upgrade_subnets", "subnets": [PAE4O], "start": odd})["start"],
                             think.INVALID_START)
        self.assertEqual(think.parse_choice({"action": "upgrade_subnets", "subnets": ["qj5wi"],
                                             "start": "2026-12-08T09:00:00+02:00"})["start"], "2026-12-08T07:00:00+00:00")

    def test_anything_else_is_no_action(self) -> None:
        for subnets in (None, [], "pae4o", ["pae4o", "qj5wi", "io67a", "shefu"], ["pae4o; rm"], ["pae"], [""]):
            self.assertEqual(think.parse_choice({"action": "upgrade_subnets", "subnets": subnets}),
                             {"action": "none", "reply": ""}, subnets)


class AirflowTriggerTest(unittest.TestCase):
    def test_a_run_starts_once(self) -> None:
        fake = FakeAirflow()
        af = airflow.Airflow("bot", "s3cret", open_=fake)
        self.assertTrue(af.trigger("r1", {"subnet_id": QJ5WI}))
        self.assertFalse(af.trigger("r1", {"subnet_id": QJ5WI}))  # 409: it exists already
        self.assertEqual(fake.runs, {"r1": {"subnet_id": QJ5WI}})
        self.assertIn(("POST", f"/api/v1/dags/{airflow.DEPLOY_DAG}/dagRuns"), fake.calls)

    def test_unfinished_runs_are_read_page_by_page(self) -> None:
        fake = FakeAirflow()
        fake.runs = {f"r{i}": {"subnet_id": f"s{i}"} for i in range(5)}
        af = airflow.Airflow("bot", "s3cret", open_=fake)
        self.assertEqual([r["dag_run_id"] for r in af.unfinished_runs(page=2)], [f"r{i}" for i in range(5)])
        self.assertEqual(len([c for c in fake.calls if "dagRuns" in c[1]]), 3)
        with self.assertRaises(airflow.AirflowError):
            af.unfinished_runs(page=2, max_pages=2)

    def test_a_refusal_names_the_call(self) -> None:
        with self.assertRaises(airflow.AirflowError) as ctx:
            airflow.Airflow("bot", "s3cret", open_=FakeAirflow(post_status=403)).trigger("r1", {})
        self.assertEqual(str(ctx.exception), f"Airflow POST /api/v1/dags/{airflow.DEPLOY_DAG}/dagRuns: HTTP 403")

    def test_run_page(self) -> None:
        self.assertEqual(airflow.run_page(airflow.DEPLOY_DAG, "release-bot__qj5wi__MSG-9"),
                         f"{airflow.BASE}/dags/{airflow.DEPLOY_DAG}/grid?dag_run_id=release-bot__qj5wi__MSG-9")


class BotUpgradeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.creds = self.dir / "credentials"
        self.creds.write_text("bot:s3cret\n")
        for name, value in (("THREAD", False), ("REPLY", True), ("ROLLOUTS", False), ("UPGRADES", True),
                            ("OPERATORS", frozenset({OPERATOR}))):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        creds_patcher = mock.patch.object(airflow, "CREDENTIALS_FILE", str(self.creds))
        creds_patcher.start()
        self.addCleanup(creds_patcher.stop)
        self.thread: list[dict[str, Any]] = []
        self.answers = loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"})
        self.answers[(OPEN_MESSAGING, "listThread")] = lambda _a: list(self.thread)
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": True, "id": "MSG-P", "message": ""}
        self.thoughts: list[str] = []
        self.ai: Any = ai({"action": "none", "reply": "hello"})

        def agent_think(args: str) -> Any:
            self.thoughts.append(args)
            return self.ai

        self.answers[(OPEN_AGENTS, "agentThink")] = agent_think
        self.rollouts = [this_week()]
        self.airflow = FakeAirflow()
        (self.dir / "state.json").write_text("{}")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def opener(self, req: Any, timeout: float = 0) -> io.BytesIO:
        if req.full_url == rollouts.API:
            return io.BytesIO(json.dumps(self.rollouts).encode())
        query = urllib.parse.parse_qs(req.data.decode())["query"][0]
        prefix = re.search(r'ic_subnet=~"([a-z0-9-]+)\.\*"', query)
        assert prefix and query.startswith("count by (ic_subnet) (ic_replica_info{"), query
        rows = [{"metric": {"ic_subnet": s}, "value": [1, "13"]} for s in MAINNET if s.startswith(prefix.group(1))]
        return io.BytesIO(json.dumps({"status": "success", "data": {"resultType": "vector", "result": rows}}).encode())

    def bot(self, now: dt.datetime = MONDAY_10) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh_for(run()), now=lambda: now,
                  opener=self.opener, airflow_open=self.airflow)
        bot.load_state()
        return bot, fake

    @staticmethod
    def posts(fake: FakeCanisters) -> list[str]:
        return [args for _, m, args in fake.calls if m == "postMessage"]

    def ask(self, *subnets: str, start: str = "", mid: str = "MSG-9", now: dt.datetime = MONDAY_10) -> str:
        bot, _ = self.bot(now)
        choice = think.parse_choice({"action": "upgrade_subnets", "subnets": list(subnets), "start": start})
        text = bot.upgrade_subnets(choice, mid, {})
        bot.save_state()
        return text

    def test_check_this_under_a_request_gives_the_ai_the_thread(self) -> None:
        self.thread = [
            {"id": "MSG-1", "author": STEFAN, "createdAt": 1_000, "replyTo": "",
             "text": "Could we change the rollout schedule so that pae4o and qj5wi are upgraded today or tomorrow?"},
            {"id": "MSG-2", "author": OPERATOR, "createdAt": 1_500, "replyTo": "MSG-1", "text": "gone", "deleted": True},
            {"id": "MSG-9", "author": OPERATOR, "createdAt": 2_000, "replyTo": "MSG-1", "text": "@Release Agent check this"},
            {"id": "MSG-10", "author": STEFAN, "createdAt": 3_000, "replyTo": "MSG-1", "text": "later message"},
        ]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            person_mention(9, author=OPERATOR, replyTo="MSG-1", createdAt=2_000, text="@Release Agent check this")]
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual(len(self.thoughts), 1)
        prompt = self.thoughts[0]
        self.assertIn("Earlier in this thread, oldest first:\\n[M-8000777] Could we change the rollout schedule so "
                      "that pae4o and qj5wi are upgraded today or tomorrow?\\n\\nThe message to you:\\n"
                      "@Release Agent check this", prompt)
        self.assertNotIn("gone", prompt)
        self.assertNotIn("later message", prompt)
        self.assertEqual(self.posts(fake)[0].split(",")[1].strip(), '"hello"')

    def test_check_this_under_a_long_message_checks_its_prs_uncut(self) -> None:
        (self.dir / "state.json").write_text(json.dumps({"weekly": {"week": "2026-12-03", "rc": "rc--2026-12-03_11-52"}}))
        long = "x" * 500 + " is https://github.com/dfinity/ic/pull/7123 in this week's release?"
        self.thread = [{"id": "MSG-0", "author": STEFAN, "createdAt": 500, "replyTo": "",
                        "text": "older: #1001 #1002 #1003"},
                       {"id": "MSG-1", "author": STEFAN, "createdAt": 1_000, "replyTo": "MSG-0", "text": long}]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            person_mention(9, author=OPERATOR, replyTo="MSG-1", createdAt=2_000, text="check this")]
        self.ai = ai({"action": "check_prs"})
        gh = gh_for(run())
        gh.responses["repos/dfinity/ic/pulls/7123"] = {"number": 7123, "state": "open", "title": "a fix", "merged": False}
        bot, fake = self.bot()
        bot.github = gh
        bot.turn()
        post = self.posts(fake)[0]
        self.assertIn("#7123 (a fix) is still open, so it isn't in rc--2026-12-03_11-52", post)
        self.assertNotIn("#1001", post)  # the latest message naming PRs, not the thread's oldest

    def test_a_top_level_mention_reads_no_thread(self) -> None:
        self.answers[(OPEN_MESSAGING, "listMentions")] = [person_mention(9, author=OPERATOR, text="status?")]
        bot, fake = self.bot()
        bot.turn()
        self.assertNotIn("Earlier in this thread", self.thoughts[0])

    def test_moves_a_planned_subnet_up_and_adds_a_new_one(self) -> None:
        self.thread = [{"id": "MSG-1", "author": STEFAN, "createdAt": 1_000, "replyTo": "", "text": "upgrade them?"}]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            person_mention(9, author=OPERATOR, replyTo="MSG-1", createdAt=2_000, text="please do")]
        self.ai = ai({"action": "upgrade_subnets", "subnets": ["pae4o", "qj5wi"]})
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual(self.airflow.runs, {
            f"release-bot__{PAE4O}__MSG-9": {"subnet_id": PAE4O, "git_revision": REV,
                                             "start_time": "2026-12-07T10:00:00Z", "simulate": False},
            f"release-bot__{QJ5WI}__MSG-9": {"subnet_id": QJ5WI, "git_revision": REV,
                                             "start_time": "2026-12-07T10:00:00Z", "simulate": False}})
        post = self.posts(fake)[0]
        self.assertIn("Started the upgrade to GuestOS d3a3e2bb now for pae4o (moved up from batch 2, planned for "
                      "Tue 08 Dec 07:00 UTC): ", post)
        self.assertIn("; qj5wi (not in the rollout plan): ", post)
        self.assertIn("Each gets its own NNS proposal, which DRE votes on as usual", post)
        self.assertNotIn("s3cret", json.dumps(fake.calls))
        self.assertEqual(len(json.loads((self.dir / "state.json").read_text())["upgrades"]["2026-12-07"]), 2)
        # The same message again: answered from the record, nothing started twice.
        bot2, fake2 = self.bot()
        bot2.turn()
        self.assertEqual(len(self.airflow.runs), 2)

    def test_a_run_that_exists_already_is_not_counted_again(self) -> None:
        self.assertIn("Started the upgrade", self.ask("qj5wi"))
        self.assertIn("qj5wi already has an upgrade to GuestOS d3a3e2bb on its way", self.ask("qj5wi"))
        self.assertEqual(len(self.airflow.runs), 1)
        self.assertEqual(json.loads((self.dir / "state.json").read_text())["upgrades"],
                         {"2026-12-07": [f"release-bot__{QJ5WI}__MSG-9"]})

    def test_a_run_airflow_has_but_the_state_lost_is_counted_once(self) -> None:
        self.assertIn("Started the upgrade", self.ask("qj5wi"))
        (self.dir / "state.json").write_text("{}")  # the bot crashed before saving its count
        self.assertIn("already has an upgrade", self.ask("qj5wi"))  # Airflow has the run: reused, counted once
        self.assertEqual(len(json.loads((self.dir / "state.json").read_text())["upgrades"]["2026-12-07"]), 1)

    def test_upgrades_start_now_only(self) -> None:
        # A run waiting for a later time wouldn't notice the rollout being paused meanwhile.
        self.assertIn("I only start upgrades right away", self.ask("qj5wi", start="2026-12-07T18:00:00Z"))
        self.assertEqual(self.airflow.runs, {})
        soon = self.ask("qj5wi", start="2026-12-07T10:03:00Z", mid="MSG-10")  # within 5 minutes: now
        self.assertIn("d3a3e2bb now for qj5wi", soon)
        self.assertEqual(self.airflow.runs[f"release-bot__{QJ5WI}__MSG-10"]["start_time"], "2026-12-07T10:00:00Z")
        past = self.ask("pae4o", start="2026-12-01T06:00:00Z", mid="MSG-11")  # a past time means now
        self.assertIn("d3a3e2bb now for pae4o", past)
        # A time given but unreadable is not "now".
        self.assertEqual(self.ask("qj5wi", start="2026-12-09T25:00:00Z", mid="MSG-12"),
                         "I couldn't read the start time you asked for, so I haven't started anything. Please give it in UTC.")
        self.assertEqual(len(self.airflow.runs), 2)

    def test_a_subnet_with_a_run_to_another_version_waits_for_dre(self) -> None:
        self.airflow.runs["someone__qj5wi"] = {"subnet_id": QJ5WI, "git_revision": "c" * 40, "simulate": False}
        text = self.ask("qj5wi", "pae4o")
        self.assertIn("qj5wi already has an upgrade to GuestOS cccccccc on its way, not d3a3e2bb; DRE please settle "
                      "that run first", text)
        self.assertIn("for pae4o (moved up from batch 2", text)
        self.assertEqual(sorted(c["subnet_id"] for c in self.airflow.runs.values()), [PAE4O, QJ5WI])

    def test_a_subnet_the_plan_gives_its_own_revision_gets_that_one(self) -> None:
        self.rollouts[0]["batches"]["2"]["subnets"][0]["git_revision"] = "a" * 40
        text = self.ask("pae4o", "qj5wi")
        self.assertIn("pae4o (moved up from batch 2, planned for Tue 08 Dec 07:00 UTC, GuestOS aaaaaaaa as its plan says)", text)
        self.assertEqual({c["subnet_id"]: c["git_revision"] for c in self.airflow.runs.values()},
                         {PAE4O: "a" * 40, QJ5WI: REV})

    def test_standing_instructions_see_each_subnets_own_revision(self) -> None:
        self.rollouts[0]["batches"]["2"]["subnets"][0]["git_revision"] = "a" * 40
        (self.dir / "state.json").write_text(json.dumps({"rules": ["only d3a3e2bb outside the plan"]}))
        self.ai = ai({"allow": False, "why": "pae4o would get another version."})
        self.assertIn("don't allow that now", self.ask("pae4o", "qj5wi"))
        self.assertIn("upgrade subnets pae4o to GuestOS aaaaaaaa, qj5wi to GuestOS d3a3e2bb now", self.thoughts[0])
        self.assertEqual(self.airflow.runs, {})

    def test_the_same_message_is_the_same_run_whatever_the_rollout(self) -> None:
        self.assertIn("Started the upgrade", self.ask("qj5wi"))
        (self.dir / "state.json").write_text("{}")  # crashed before saving the answer
        newer = this_week()
        newer["name"], newer["dispatch_time"] = "manual__2026-12-07T09:30:00+00:00", "2026-12-07T09:30:00Z"
        newer["conf"] = {"git_revision": "b" * 40, "plan": "", "simulate": False}
        self.rollouts = [this_week(), newer]
        self.ask("qj5wi")
        self.assertEqual(list(self.airflow.runs), [f"release-bot__{QJ5WI}__MSG-9"])

    def test_a_rollout_without_its_plan_yet_waits(self) -> None:
        preparing = this_week()
        preparing["state"], preparing["batches"] = "preparing", {}
        self.rollouts = [preparing]
        self.assertIn("The rollout is still being prepared and its plan isn't out yet", self.ask("pae4o"))
        self.assertEqual(self.airflow.runs, {})

    def test_another_message_for_a_subnet_on_its_way_reuses_that_run(self) -> None:
        self.assertIn("Started the upgrade", self.ask("qj5wi"))
        text = self.ask("qj5wi", "pae4o", mid="MSG-20")
        self.assertIn("for pae4o (moved up from batch 2", text)
        self.assertIn(f"qj5wi already has an upgrade to GuestOS d3a3e2bb on its way: {airflow.BASE}", text)
        self.assertEqual(sorted(c["subnet_id"] for c in self.airflow.runs.values()), [PAE4O, QJ5WI])

    def test_a_simulation_on_its_way_is_not_an_upgrade(self) -> None:
        self.airflow.runs["someone__qj5wi"] = {"subnet_id": QJ5WI, "git_revision": REV, "simulate": True}
        self.assertIn("Started the upgrade to GuestOS d3a3e2bb now for qj5wi", self.ask("qj5wi"))
        self.assertEqual(len(self.airflow.runs), 2)

    def test_overlapping_rollouts_pick_no_version(self) -> None:
        newer = this_week()
        newer["name"], newer["dispatch_time"] = "rc--2026-12-10_03-20", "2026-12-07T09:30:00Z"
        newer["conf"] = {"git_revision": "b" * 40, "plan": "", "simulate": False}
        self.rollouts = [this_week(), newer]
        self.assertIn("Two rollouts are in progress, the newer one waiting for the older", self.ask("qj5wi"))
        self.assertEqual(self.airflow.runs, {})

    def test_a_simulated_rollout_is_never_the_version(self) -> None:
        simulated = this_week()
        simulated["conf"]["simulate"] = True
        self.rollouts = [simulated]
        self.assertIn("There's no rollout in progress (simulated ones don't count)", self.ask("qj5wi"))
        newer = this_week()
        newer["name"], newer["dispatch_time"] = "manual__2026-12-07T09:30:00+00:00", "2026-12-07T09:30:00Z"
        newer["conf"] = {"git_revision": "f" * 40, "plan": "", "simulate": True}
        self.rollouts = [this_week(), newer]
        self.assertIn("GuestOS d3a3e2bb now for qj5wi", self.ask("qj5wi"))
        self.assertEqual([c["git_revision"] for c in self.airflow.runs.values()], [REV])

    def test_subnets_it_leaves_alone(self) -> None:
        text = self.ask("io67a", "tdb26", "zzzzz")
        self.assertEqual(text, "io67a is already upgraded (batch 1). I don't upgrade the NNS subnet outside the rollout; "
                               "DRE does that. I can't find a subnet zzzzz on IC mainnet.")
        self.assertEqual(self.airflow.runs, {})

    def test_the_signing_subnet_and_its_backup_are_left_to_the_rollout(self) -> None:
        text = self.ask("uzr34", "pzp6e")
        self.assertIn("I don't upgrade the signing subnet uzr34 outside the rollout", text)
        self.assertIn("I don't upgrade pzp6e, the signing subnet's backup, outside the rollout", text)
        self.assertEqual(self.airflow.runs, {})

    def test_an_ambiguous_prefix_asks_for_more(self) -> None:
        extra = "qj5wi-zzzzz-zzzzz-zzzzz-zzzzz-zzzzz-zzzzz-zzzzz-zzzzz-zzzzz-zzz"
        with mock.patch(f"{__name__}.MAINNET", [*MAINNET, extra]):
            self.assertEqual(self.ask("qj5wi"), "qj5wi matches more than one subnet; please give more of its id.")
            self.assertIn("for qj5wi", self.ask(QJ5WI))
        self.assertEqual(list(self.airflow.runs.values())[0]["subnet_id"], QJ5WI)

    def test_a_subnet_its_batch_already_started_on(self) -> None:
        self.rollouts[0]["batches"]["2"]["subnets"][0]["state"] = "proposing"
        self.assertEqual(self.ask("pae4o"), "pae4o is already being upgraded in batch 2.")

    def test_a_batch_about_to_start_is_left_to_the_rollout(self) -> None:
        text = self.ask("pae4o", now=dt.datetime(2026, 12, 8, 6, 45, tzinfo=UTC))
        self.assertEqual(text, "pae4o's batch 2 starts at Tue 08 Dec 07:00 UTC anyway, so I left it to the rollout.")
        self.assertEqual(self.airflow.runs, {})

    def test_it_says_why_it_cant(self) -> None:
        cases: list[tuple[Callable[[], ContextManager[Any]], str]] = [
            (lambda: mock.patch.object(release_bot, "UPGRADES", False), "is switched off for me"),
            (lambda: mock.patch.object(airflow, "CREDENTIALS_FILE", str(self.dir / "none")), "I have no Airflow access yet"),
            (lambda: mock.patch.object(self, "rollouts", [rollout("complete")]), "There's no rollout in progress"),
            (lambda: mock.patch.object(self, "airflow", FakeAirflow(paused=(airflow.SUBNETS_DAG,))),
             "The rollout is paused in Airflow, so I won't start more upgrades"),
            (lambda: mock.patch.object(self, "airflow", FakeAirflow(paused=(airflow.DEPLOY_DAG,))),
             "The one-subnet upgrade DAG is paused in Airflow"),
        ]
        for patch, words in cases:
            with self.subTest(words=words), patch():
                self.assertIn(words, self.ask("qj5wi"))
                self.assertEqual(self.airflow.runs, {})

    def test_a_failed_start_asks_dre(self) -> None:
        self.airflow = FakeAirflow(post_status=403)
        text = self.ask("qj5wi")
        self.assertIn(f"Starting qj5wi failed (Airflow POST /api/v1/dags/{airflow.DEPLOY_DAG}/dagRuns: HTTP 403). "
                      "DRE can start it by hand in Airflow", text)

    def test_at_most_six_a_day(self) -> None:
        (self.dir / "state.json").write_text(json.dumps({"upgrades": {"2026-12-07": [f"r{i}" for i in range(5)],
                                                                      "2026-11-01": ["old"]}}))
        self.assertIn("I start at most 6 subnet upgrades a day", self.ask("pae4o", "qj5wi"))
        self.assertIn("Started the upgrade", self.ask("qj5wi"))
        upgrades = json.loads((self.dir / "state.json").read_text())["upgrades"]
        self.assertEqual(list(upgrades), ["2026-12-07"])  # older days are dropped
        self.assertEqual(len(upgrades["2026-12-07"]), 6)

    def test_the_cap_counts_todays_runs_in_airflow_after_a_lost_state(self) -> None:
        self.airflow.done = [f"release-bot__s{i}__MSG-{i}" for i in range(6)] + ["someone-else"]
        self.assertIn("I start at most 6 subnet upgrades a day", self.ask("qj5wi"))
        self.assertEqual(self.airflow.runs, {})

    def test_a_subnet_on_its_way_doesnt_count_against_the_cap(self) -> None:
        self.assertIn("Started the upgrade", self.ask("qj5wi"))  # one of mine, queued
        (self.dir / "state.json").write_text("{}")
        self.airflow.done = [f"release-bot__s{i}__MSG-{i}" for i in range(4)]  # 4 + qj5wi's = 5 today
        text = self.ask("qj5wi", "pae4o", mid="MSG-30")  # only pae4o is new: the sixth
        self.assertIn("for pae4o (moved up from batch 2", text)
        self.assertIn("qj5wi already has an upgrade", text)
        self.assertEqual(len(json.loads((self.dir / "state.json").read_text())["upgrades"]["2026-12-07"]), 6)

    def test_standing_instructions_are_asked_and_fail_closed(self) -> None:
        (self.dir / "state.json").write_text(json.dumps({"rules": ["no upgrades outside the plan this week"]}))
        self.ai = ai({"allow": False, "why": "DRE said no upgrades outside the plan this week."})
        self.assertEqual(self.ask("qj5wi"), "DRE's standing instructions don't allow that now: "
                                            "DRE said no upgrades outside the plan this week.")
        self.assertIn("upgrade subnets qj5wi to GuestOS d3a3e2bb now, outside the rollout's batches, as an operator "
                      "asked in #eng-release", self.thoughts[0])
        self.assertEqual(self.airflow.runs, {})


if __name__ == "__main__":
    unittest.main()
