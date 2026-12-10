"""Tests for the open tools (act.py) and how the bot uses them (RELEASE_BOT_ACT)."""

from __future__ import annotations

import base64
import datetime as dt
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import act
import notes
import release_bot
import think
from test_base import OPERATOR
from test_lookups import BotHarness, chat, use

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 10, 13, 40, tzinfo=UTC)
APPROVER = "M-0000000000000042"
DAG = "rollout_ic_os_to_mainnet_subnets"
INDEX = """releases:
  - rc_name: rc--2026-12-10_10-40
    versions:
      - name: base
        version: eeddfb48044b577262ce5582cd3956a98f9fa219
  - rc_name: rc--2026-12-03_11-52
    versions:
      - name: base
        version: d3a3e2bbf45554f2bd8164b877df31f9ff758740
"""
TODAY = """  - rc_name: rc--2026-12-10_10-40
    versions:
      - name: base
        version: eeddfb48044b577262ce5582cd3956a98f9fa219
"""


def contents(text: str, sha: str = "blob1") -> dict[str, Any]:
    return {"type": "file", "sha": sha, "content": base64.b64encode(text.encode()).decode()}


class FakeGitHub:
    def __init__(self, files: dict[str, str] | None = None, token: str = "t") -> None:
        self.token = token
        self.files = files if files is not None else {"release-index.yaml": INDEX}
        self.sent: list[tuple[str, str, Any]] = []
        self.pulls: dict[int, dict[str, Any]] = {
            2240: {"number": 2240, "state": "open", "merged_at": None, "title": "Revert today's RC",
                   "head": {"sha": "abc12345" + "0" * 32}}}

    def get(self, path: str) -> Any:
        if path == "repos/dfinity/dre/git/ref/heads/main":
            return {"object": {"sha": "m1"}}
        if path.startswith("repos/dfinity/dre/contents/"):
            name = path.split("contents/", 1)[1].split("?", 1)[0]
            return contents(self.files[name]) if name in self.files else None
        if path.startswith("repos/dfinity/dre/pulls/"):
            return self.pulls.get(int(path.rsplit("/", 1)[1]))
        return None

    def send(self, method: str, path: str, body: Any = None) -> Any:
        self.sent.append((method, path, body))
        if path.endswith("/pulls") and method == "POST":
            return {"html_url": "https://github.com/dfinity/dre/pull/2250", "number": 2250}
        return {}


class FakeAirflow:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    def api(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append((method, path, body))
        return {"state": "failed"} if method == "PATCH" else {"dag_runs": [{"dag_run_id": "rc--2026-12-10_10-40"}]}


def done(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, 0, stdout="Proposal payload: ...\nwould submit\n", stderr="")


class ActTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state: dict[str, Any] = {}
        self.gh = FakeGitHub()
        self.af = FakeAirflow()
        self.ran: list[list[str]] = []

        self.envs: list[dict[str, str]] = []
        self.timeouts: list[float] = []

        def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            self.ran.append(cmd)
            self.envs.append(kw["env"])
            self.timeouts.append(kw["timeout"])
            return done(cmd, **kw)
        self.dre_run = run

    def actor(self, now: dt.datetime = NOW) -> act.Act:
        return act.Act(self.gh, self.state, now=lambda: now, airflow_session=lambda: self.af,  # type: ignore[arg-type,return-value]
                       run=self.dre_run, asked_by=OPERATOR, message="MSG-1")

    def test_airflow_reads_run_at_once(self) -> None:
        out, failed = self.actor().run("airflow", {"method": "GET", "path": f"/dags/{DAG}/dagRuns?limit=5"})
        self.assertFalse(failed)
        self.assertIn("rc--2026-12-10_10-40", out)
        self.assertEqual(self.af.calls, [("GET", f"/dags/{DAG}/dagRuns?limit=5", None)])

    def test_airflow_changes_wait_for_approval(self) -> None:
        a = self.actor()
        out, failed = a.run("airflow", {"method": "PATCH", "path": f"/dags/{DAG}/dagRuns/old",
                                        "body": {"state": "failed"}, "why": "replaced by the new run"})
        self.assertFalse(failed)
        self.assertIn('"queued":"A1"', out)
        self.assertEqual(self.af.calls, [])  # nothing ran
        self.assertIn("approve A1", a.queued_text())
        self.assertIn("replaced by the new run", a.queued_text())

    def test_airflow_is_limited_to_the_rollout_dags(self) -> None:
        for path in ("/dags/some_other_dag/dagRuns", "/variables", "/dags/../config", "https://evil/dags/x",
                     f"/dags/{DAG}/../../config"):
            out, failed = self.actor().run("airflow", {"method": "GET", "path": path})
            self.assertTrue(failed, path)
            self.assertIn("Refused", out)
        self.assertEqual(self.af.calls, [])

    def test_airflow_takes_no_delete(self) -> None:
        out, failed = self.actor().run("airflow", {"method": "DELETE", "path": f"/dags/{DAG}/dagRuns/x"})
        self.assertTrue(failed)

    def test_reading_a_file_by_lines_or_phrase(self) -> None:
        out, _ = self.actor().run("dre_file", {"path": "release-index.yaml", "grep": "rc_name"})
        self.assertIn("2: ", out)
        self.assertIn("2 match", out)
        out, _ = self.actor().run("dre_file", {"path": "release-index.yaml", "start": 2, "lines": 2})
        self.assertIn("2:   - rc_name: rc--2026-12-10_10-40", out)
        self.assertNotIn("4: ", out)

    def test_release_notes_files_can_be_added(self) -> None:
        path = "replica-releases/" + "e" * 40 + ".md"
        out, failed = self.actor().run("open_dre_pr", {"title": "notes", "edits": [{"path": path, "old": "", "new": "x"}]})
        self.assertFalse(failed, out)

    def test_a_pr_removing_todays_rc_opens_at_once(self) -> None:
        a = self.actor()
        out, failed = a.run("open_dre_pr", {"title": "Use tomorrow's RC instead of rc--2026-12-10_10-40",
                                       "edits": [{"path": "release-index.yaml", "old": TODAY, "new": ""}]})
        self.assertFalse(failed, out)
        self.assertEqual(a.opened, ["https://github.com/dfinity/dre/pull/2250"])
        put = next(b for m, p, b in self.gh.sent if m == "PUT")
        written = base64.b64decode(put["content"]).decode()
        self.assertNotIn("rc--2026-12-10_10-40", written)
        self.assertIn("rc--2026-12-03_11-52", written)
        self.assertEqual(put["sha"], "blob1")
        self.assertTrue(put["branch"].startswith(act.PR_BRANCH_PREFIX))
        self.assertFalse(any("merge" in p for _, p, _ in self.gh.sent))  # opened, never merged

    def test_no_pr_passes_for_release_notes(self) -> None:
        title = "chore(release): Elect version " + "e" * 40 + " as GuestOS candidate for rollout"
        self.assertTrue(notes.TITLE_RE.match(title))
        out, failed = self.actor().run("open_dre_pr", {"title": title, "edits": [
            {"path": "replica-releases/" + "e" * 40 + ".md", "old": "", "new": "x"}]})
        self.assertTrue(failed)
        self.assertIn("release notes PR title", out)
        self.assertEqual(self.gh.sent, [])

    def test_the_notes_step_skips_the_bots_own_branches(self) -> None:
        title = "chore(release): Elect version " + "e" * 40 + " as GuestOS candidate for rollout"
        rows = [{"number": n, "html_url": f"u{n}", "title": title, "user": {"login": notes.AUTHOR},
                 "head": {"sha": "s", "ref": ref}}
                for n, ref in ((1, "release-bot/agent-1-x"), (2, "rc-notes-" + "e" * 8))]
        gh = mock.Mock()
        gh.get.return_value = rows
        self.assertEqual([p.number for p in notes.open_notes_prs(gh)], [2])

    def test_prs_only_edit_data_files(self) -> None:
        for path in (".github/workflows/main.yaml", "release-bot/act.py", "CODEOWNERS", "../x",
                     "replica-releases/BUILD.bazel", "replica-releases/x.py", "replica-releases/abc.md",
                     "hostos-releases/" + "a" * 40 + ".md.py"):
            out, failed = self.actor().run("open_dre_pr", {"title": "t", "edits": [{"path": path, "old": "", "new": "x"}]})
            self.assertTrue(failed, path)
        self.assertEqual(self.gh.sent, [])

    def test_an_edit_must_match_exactly_once(self) -> None:
        out, failed = self.actor().run("open_dre_pr", {"title": "t", "edits": [
            {"path": "release-index.yaml", "old": "      - name: base\n", "new": ""}]})
        self.assertTrue(failed)
        self.assertIn("2 times", out)
        self.assertEqual(self.gh.sent, [])

    def test_merging_waits_and_merges_the_commit_shown(self) -> None:
        a = self.actor()
        out, failed = a.run("merge_dre_pr", {"number": 2240})
        self.assertFalse(failed, out)
        self.assertEqual(self.gh.sent, [])
        b = self.actor()
        self.assertEqual(b.decide("approve", "A1", APPROVER, frozenset({APPROVER})), "")
        self.assertIn("merged", b.execute("A1"))
        self.assertEqual(self.gh.sent, [("PUT", "repos/dfinity/dre/pulls/2240/merge",
                                         {"sha": "abc12345" + "0" * 32, "merge_method": "squash"})])
        self.assertEqual(self.state["act"]["pending"], {})

    def test_dre_runs_as_a_dry_run(self) -> None:
        with mock.patch("os.path.exists", return_value=True):
            out, failed = self.actor().run("dre", {"args": ["subnet", "replace", "--id", "pae4o"]})
        self.assertFalse(failed, out)
        self.assertEqual(self.ran, [[act.DRE_BIN, "subnet", "replace", "--id", "pae4o"]])
        # dre v0.8.1 takes --dry-run per command, not before it: the variable works for any command.
        self.assertEqual(self.envs[0]["DRY_RUN"], "true")
        self.assertNotIn("YES", self.envs[0])

    def test_dre_submit_queues_the_real_run(self) -> None:
        with mock.patch("os.path.exists", return_value=True):
            out, _ = self.actor().run("dre", {"args": ["subnet", "replace", "--id", "pae4o"], "submit": True})
            self.assertIn('"queued":"A1"', out)
            self.assertEqual(len(self.ran), 1)  # the dry run only
            b = self.actor()
            b.decide("approve", "A1", APPROVER, frozenset({APPROVER}))
            self.assertIn("it worked", b.execute("A1"))
        self.assertEqual(self.ran[-1], [act.DRE_BIN, "subnet", "replace", "--id", "pae4o"])
        self.assertEqual(self.envs[-1]["YES"], "true")
        self.assertNotIn("DRY_RUN", self.envs[-1])

    def test_dre_refuses_votes_funds_and_its_own_flags(self) -> None:
        for args in (["vote"], ["neuron", "top-up"], ["upgrade"], ["--yes", "get"], ["get", "--dry-run"],
                     ["get", "--private-key-pem=/x"], ["get", "--neuron-id", "1"], ["get", "--hsm-pin", "1"],
                     ["get", "--neuron", "1"], ["get", "--proposer=1"], ["get", "--ic-admin", "/bin/sh"],
                     ["get", "--nns-urls", "https://elsewhere"], ["--network", "mainnet", "vote"],
                     ["proposals", "vote"], ["get", "-y"],
                     ["proposals", "--forum-post-link", "discourse", "--discourse-api-url", "https://elsewhere"],
                     ["proposals", "--discourse-api-user=x"], ["get", "--api-token", "t"],
                     ["node-metrics", "--trustworthy", "--wallet", "aaaaa-aa", "0"], ["some-new-command"],
                     ["vote", "--help"]):
            out, failed = self.actor().run("dre", {"args": args})
            self.assertTrue(failed, args)
        self.assertEqual(self.ran, [])

    def test_dre_takes_no_files(self) -> None:
        for args in (["registry", "--output", "state.json"], ["registry", "--output=/var/lib/release-bot/state.json"],
                     ["governance", "propose", "motion", "/var/run/release-bot-key/identity.pem"],
                     ["get", "-o", "x"], ["get", "~/x"], ["get", ".."], ["get", "--cordoned-features-file", "x"]):
            out, failed = self.actor().run("dre", {"args": args})
            self.assertTrue(failed, args)
        self.assertEqual(self.ran, [])
        with mock.patch("os.path.exists", return_value=True):
            out, failed = self.actor().run("dre", {"args": ["get", "--forum-post-link", "https://forum.dfinity.org/t/1"]})
        self.assertFalse(failed, out)
        self.assertEqual(len(self.ran), 1)

    def test_the_approver_sees_the_whole_call(self) -> None:
        a = self.actor()
        body = {"conf": {"plan": "x" * 600}, "dag_run_id": "r"}
        out, failed = a.run("airflow", {"method": "POST", "path": f"/dags/{DAG}/dagRuns", "body": body})
        self.assertFalse(failed, out)
        self.assertIn("x" * 600, self.state["act"]["pending"]["A1"]["summary"])  # not cut
        out, failed = a.run("airflow", {"method": "POST", "path": f"/dags/{DAG}/dagRuns",
                                        "body": {"conf": {"plan": "x" * 3000}}})
        self.assertTrue(failed)
        self.assertIn("too long", out)
        with mock.patch("os.path.exists", return_value=True):
            a.run("dre", {"args": ["subnet", "replace", "--id", "a b"], "submit": True})
        self.assertIn('dre ["subnet", "replace", "--id", "a b"]', a.queued_text())  # each argument's bounds
        self.assertEqual(sorted(self.state["act"]["pending"]), ["A1", "A2"])  # the refused one took no id

    def test_a_timeout_kills_the_whole_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pidfile = Path(d) / "child"
            # A child that outlives its parent, like the ic-admin dre starts.
            cmd = ["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"]
            with self.assertRaises(subprocess.TimeoutExpired):
                act.run_group(cmd, timeout=1)
            child = int(pidfile.read_text())
            for _ in range(50):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("the child survived the timeout")

    def test_a_stop_kills_the_whole_process_group_too(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pidfile = Path(d) / "child"
            cmd = ["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"]
            real = subprocess.Popen.communicate

            def stopped(proc: subprocess.Popen[str], *a: Any, **kw: Any) -> Any:
                if kw.get("timeout") is None:
                    return real(proc, *a, **kw)
                for _ in range(100):
                    if pidfile.exists() and pidfile.read_text().strip():
                        break
                    time.sleep(0.02)
                raise SystemExit(0)  # what SIGTERM is in the bot
            with mock.patch.object(subprocess.Popen, "communicate", stopped), self.assertRaises(SystemExit):
                act.run_group(cmd, timeout=60)
            child = int(pidfile.read_text())
            for _ in range(50):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("the child survived the stop")

    def test_a_pr_needs_time_for_all_its_calls(self) -> None:
        a = act.Act(self.gh, self.state, now=lambda: NOW, run=self.dre_run, time_left=lambda: 100.0)  # type: ignore[arg-type]
        out, failed = a.run("open_dre_pr", {"title": "t", "edits": [{"path": "release-index.yaml", "old": TODAY, "new": ""}]})
        self.assertTrue(failed)
        self.assertIn("not enough time", out)
        self.assertEqual(self.gh.sent, [])
        out, failed = self.actor().run("open_dre_pr", {"title": "t", "edits": [
            {"path": p, "old": "", "new": "x"} for p in ("replica-releases/" + c * 40 + ".md" for c in "abcd")]})
        self.assertIn("at most 3 files", out)

    def test_no_approval_runs_without_time_for_it(self) -> None:
        self.actor().run("airflow", {"method": "PATCH", "path": f"/dags/{DAG}", "body": {"is_paused": True}})
        a = act.Act(self.gh, self.state, now=lambda: NOW, airflow_session=lambda: self.af,  # type: ignore[arg-type,return-value]
                    run=self.dre_run, time_left=lambda: 20.0)
        self.assertIn("approve it again", a.decide("approve", "A1", APPROVER, frozenset({APPROVER})))
        self.assertNotIn("running", self.state["act"]["pending"]["A1"])
        self.assertEqual(self.af.calls, [])

    def test_a_submission_that_times_out_is_reported_as_uncertain(self) -> None:
        with mock.patch("os.path.exists", return_value=True):
            self.actor().run("dre", {"args": ["subnet", "replace", "--id", "pae4o"], "submit": True})

            def slow(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            self.dre_run = slow
            a = self.actor()
            a.decide("approve", "A1", APPROVER, frozenset({APPROVER}))
            text = a.execute("A1")
        self.assertIn("may or may not have submitted", text)
        self.assertEqual(self.state["act"]["pending"], {})  # never run again by itself

    def test_tools_stop_when_the_turn_runs_out(self) -> None:
        a = act.Act(self.gh, self.state, now=lambda: NOW, airflow_session=lambda: self.af,  # type: ignore[arg-type,return-value]
                    run=self.dre_run, time_left=lambda: 0.0)
        out, failed = a.run("airflow", {"method": "GET", "path": f"/dags/{DAG}"})
        self.assertTrue(failed)
        self.assertIn("no time left", out)
        self.assertEqual(self.af.calls, [])
        b = act.Act(self.gh, self.state, now=lambda: NOW, run=self.dre_run, time_left=lambda: 10.0)  # type: ignore[arg-type]
        with mock.patch("os.path.exists", return_value=True):
            out, failed = b.run("dre", {"args": ["get", "subnet"]})
        self.assertIn("not enough time", out)
        self.assertEqual(self.ran, [])
        c = act.Act(self.gh, self.state, now=lambda: NOW, run=self.dre_run, time_left=lambda: 60.0)  # type: ignore[arg-type]
        with mock.patch("os.path.exists", return_value=True):
            c.run("dre", {"args": ["get", "subnet"]})
        self.assertEqual(self.timeouts, [60.0])  # the turn's time left, not the full DRE_TIMEOUT_S

    def test_only_approvers_approve(self) -> None:
        self.actor().run("airflow", {"method": "PATCH", "path": f"/dags/{DAG}", "body": {"is_paused": True}})
        a = self.actor()
        self.assertIn("No one can approve", a.decide("approve", "A1", APPROVER, frozenset()))
        self.assertIn("Only DRE's approvers", a.decide("approve", "A1", OPERATOR, frozenset({APPROVER})))
        self.assertEqual(self.af.calls, [])
        self.assertIn("Rejected A1", a.decide("reject", "A1", APPROVER, frozenset({APPROVER})))
        self.assertIn("no change A1", a.decide("approve", "A1", APPROVER, frozenset({APPROVER})))

    def test_pending_changes_expire(self) -> None:
        self.actor().run("airflow", {"method": "PATCH", "path": f"/dags/{DAG}", "body": {"is_paused": True}})
        later = self.actor(NOW + act.PENDING_TTL + dt.timedelta(minutes=1))
        self.assertIn("no change A1", later.decide("approve", "A1", APPROVER, frozenset({APPROVER})))

    def test_an_approved_change_runs_once(self) -> None:
        self.actor().run("airflow", {"method": "PATCH", "path": f"/dags/{DAG}", "body": {"is_paused": True}})
        a = self.actor()
        a.decide("approve", "A1", APPROVER, frozenset({APPROVER}))
        a.decide("approve", "A1", APPROVER, frozenset({APPROVER}))
        self.assertIn("Done", a.execute("A1"))
        self.assertIn("isn't approved", a.execute("A1"))
        self.assertEqual(len(self.af.calls), 1)

    def test_approvals_are_read_from_the_message(self) -> None:
        self.assertEqual(act.parse_approval("@Release Agent approve a3"), ("approve", "A3"))
        self.assertEqual(act.parse_approval("Reject A12"), ("reject", "A12"))
        self.assertEqual(act.parse_approval("@[Release Agent](A-0236381470000002) approve A3."), ("approve", "A3"))
        for text in ("can you approve this?", "@Release Agent do not approve A1", "@Release Agent should I approve A1?",
                     "@Release Agent please approve A1 and A2", "approve A1 then pause the dag"):
            self.assertIsNone(act.parse_approval(text), text)

    def test_no_tool_shares_a_lookups_name(self) -> None:
        import lookups
        self.assertFalse(act.NAMES & lookups.NAMES)  # the AI gets both lists: names must be unique

    def test_every_tool_has_a_runner(self) -> None:
        for t in act.TOOLS:
            self.assertTrue(callable(getattr(act.Act, "tool_" + t["name"])), t["name"])


class BotActTest(BotHarness):
    """The bot gives the AI the open tools, and says what they did and what waits for approval."""

    def setUp(self) -> None:
        super().setUp()
        for name, value in (("ACT", True), ("APPROVERS", frozenset({APPROVER}))):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.af = FakeAirflow()

    def act_bot(self) -> release_bot.Bot:
        bot = self.bot()
        bot.github = FakeGitHub()  # type: ignore[assignment]
        bot.act_airflow = lambda: self.af  # type: ignore[method-assign,assignment,return-value]
        return bot

    def test_the_ai_opens_a_pr_where_it_used_to_say_dre_does_it_by_hand(self) -> None:
        self.script = [chat(use("tu1", "dre_file", path="release-index.yaml", grep="2026-12-10")),
                       chat(use("tu2", "open_dre_pr", title="Drop rc--2026-12-10_10-40", body="tomorrow's cut instead",
                                edits=[{"path": "release-index.yaml", "old": TODAY, "new": ""}])),
                       chat(use("tu3", "answer", action="none", reply="I opened a PR taking today's RC out."))]
        bot = self.act_bot()
        text = self.ask(bot, "remove today's rc from the release index, we pick tomorrow's")
        tools = {t["name"] for t in self.requests[0]["tools"]}
        self.assertTrue({"airflow", "open_dre_pr", "merge_dre_pr", "dre", "nns_proposals", "answer"} <= tools)
        self.assertIn(act.PROMPT.splitlines()[0], self.requests[0]["system"])
        self.assertIn("https://github.com/dfinity/dre/pull/2250", text)  # said by the code
        self.assertIn(f"{OPERATOR} opened 2250", bot.state["unjournaled"])

    def test_a_queued_change_then_its_approval(self) -> None:
        self.script = [chat(use("tu1", "airflow", method="POST", path=f"/dags/{DAG}/clearTaskInstances",
                                body={"dry_run": False, "task_ids": ["batch_11.create_proposal_if_none_exists"]},
                                why="retry the proposal")),
                       chat(use("tu2", "answer", action="none", reply="I queued a retry of batch 11."))]
        bot = self.act_bot()
        text = self.ask(bot, "retry batch 11")
        self.assertIn("approve A1", text)
        self.assertEqual(self.af.calls, [])
        # Someone who isn't an approver can't approve it.
        self.assertIn("Only DRE's approvers", self.ask(bot, "@Release Agent approve A1", mid="MSG-10"))
        self.assertEqual(self.af.calls, [])
        # An approver can: no AI call, the stored call runs as is.
        asked = len(self.requests)
        answer = bot.instruction({"id": "MSG-11", "author": APPROVER, "text": "@Release Agent approve A1"},
                                 bot.state["weekly"])
        self.assertIn("Done", answer)
        self.assertEqual(len(self.requests), asked)
        self.assertEqual(self.af.calls[0][:2], ("POST", f"/dags/{DAG}/clearTaskInstances"))
        self.assertIn(f"{APPROVER} approved A1", bot.state["unjournaled"])

    def test_an_approver_who_is_not_an_operator_still_approves(self) -> None:
        with mock.patch.object(release_bot, "OPERATORS", frozenset({OPERATOR})):
            self.assertTrue(release_bot.may_instruct({"author": APPROVER, "text": "@Release Agent approve A1"}))
            self.assertFalse(release_bot.may_instruct({"author": APPROVER, "text": "@Release Agent pause the dag"}))
            self.assertTrue(release_bot.may_instruct({"author": OPERATOR, "text": "anything"}))

    def test_out_of_time_the_ai_answers_at_once(self) -> None:
        self.script = [chat(use("tu1", "rollouts")), chat(use("tu2", "answer", action="none", reply="ok"))]
        bot = self.act_bot()
        bot.turn_began = bot.clock() - release_bot.ACT_TURN_BUDGET_S + 100  # time for a step, not for more
        later = bot.turn_began + release_bot.ACT_TURN_BUDGET_S + 1
        clocks = iter([bot.turn_began + 10, later, later, later])
        bot.clock = lambda: next(clocks)
        self.assertEqual(self.ask(bot, "retry batch 11"), "ok")
        self.assertEqual(len(self.requests), 2)  # out of time after the first step: the second is the last
        self.assertEqual(self.requests[1]["messages"][-1]["content"][-1]["text"], think.LAST_STEP_TEXT)

    def test_without_act_the_tools_are_not_offered(self) -> None:
        with mock.patch.object(release_bot, "ACT", False):
            self.script = [chat(use("tu1", "answer", action="none", reply="DRE does that by hand."))]
            self.ask(self.act_bot(), "remove today's rc")
        self.assertNotIn("open_dre_pr", {t["name"] for t in self.requests[0]["tools"]})


if __name__ == "__main__":
    unittest.main()
