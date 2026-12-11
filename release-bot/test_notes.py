"""Tests for merging the week's release notes PRs (notes.py) and the bot's notes step."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import notes
import release
import release_bot
from release_bot import EXPECTED_MEMBER, OPEN_AGENTS, OPEN_MESSAGING, Bot
from test_base import INDEX, OPERATOR, RC, RECUT, RECUT_TIP, THU_REFS, TIP, WritingGitHub, ai, gh_for, run
from test_release_bot import FakeCanisters, loop_answers
from weekly import GitHubError

UTC = dt.timezone.utc
FEATURE = "f80a8c35b50d6b155be5ba3a8803f68162d5c52a"
OTHER = "eb8309488f14e1415ff6567bd706d514a5167b94"
PULLS_OPEN = "repos/dfinity/dre/pulls?state=open&base=main&per_page=100"
FRI_10 = dt.datetime(2026, 12, 4, 10, 5, tzinfo=UTC)
# This week's entry, base and one feature build, above last week's.
LISTED = INDEX.replace("releases:\n", f"""releases:
  - rc_name: {RC}
    versions:
      - name: base
        version: {TIP}
      - name: enable-heap-limits
        version: {FEATURE}
        changelog_base:
          GuestOS:
            rc_name: {RC}
            name: base
""", 1)


LATER = "rc--2026-12-04_03-25"  # cut Friday, after DRE dropped Thursday's
NEXT_WEEK = "rc--2026-12-10_03-25"


def listing(rc: str) -> str:
    """The index with `rc` (base TIP) as the newest release, and not this week's Thursday cut."""
    return INDEX.replace("releases:\n", f"""releases:
  - rc_name: {rc}
    versions:
      - name: base
        version: {TIP}
""", 1)


def notes_pr(number: int, version: str, os_kind: str, author: str = notes.AUTHOR,
             title: str | None = None) -> dict[str, Any]:
    return {"number": number, "html_url": f"https://github.com/dfinity/dre/pull/{number}",
            "title": title or f"chore(release): Elect version {version} as {os_kind} candidate for rollout",
            "user": {"login": author}, "head": {"sha": f"head{number}"}}


def add_pr(gh: WritingGitHub, pr: dict[str, Any], checks: str = "success", files: list[Any] | None = None) -> None:
    """Answers for one notes PR: its files, its check runs and its (empty) commit statuses."""
    version, os_kind = notes.TITLE_RE.match(pr["title"]).groups()  # type: ignore[union-attr]
    n, sha = pr["number"], pr["head"]["sha"]
    gh.responses.setdefault(PULLS_OPEN, []).append(pr)
    gh.responses[f"repos/dfinity/dre/pulls/{n}/files?per_page=10"] = (
        files if files is not None else [{"filename": f"{notes.NOTES_DIRS[os_kind]}/{version}.md", "status": "added"}])
    runs: list[dict[str, Any]] = [{"status": "completed", "conclusion": "success"},
                                  {"status": "completed", "conclusion": "skipped"}]
    if checks == "running":
        runs.append({"status": "in_progress", "conclusion": None})
    elif checks == "failure":
        runs.append({"status": "completed", "conclusion": "failure"})
    gh.responses[f"repos/dfinity/dre/commits/{sha}/check-runs?per_page=100"] = {"check_runs": runs}
    gh.responses[f"repos/dfinity/dre/commits/{sha}/status"] = {"state": "pending", "total_count": 0}
    gh.write_answers[("PUT", f"repos/dfinity/dre/pulls/{n}/merge")] = {"merged": True}


class NotesTest(unittest.TestCase):
    def test_week_versions_reads_the_entry_only(self) -> None:
        self.assertEqual(notes.week_versions(LISTED, RC), [TIP, FEATURE])
        self.assertEqual(notes.week_versions(LISTED, "rc--2026-11-27_03-20"), [OTHER])
        self.assertEqual(notes.week_versions(INDEX, RC), [])

    def test_expected_is_guestos_for_each_version_and_hostos_for_base(self) -> None:
        self.assertEqual(notes.expected([TIP, FEATURE]), [(TIP, "GuestOS"), (FEATURE, "GuestOS"), (TIP, "HostOS")])
        self.assertEqual(notes.expected([]), [])

    def test_only_the_release_controllers_notes_prs_count(self) -> None:
        gh = gh_for(run())
        gh.responses[PULLS_OPEN] = [
            notes_pr(1, TIP, "GuestOS"),
            notes_pr(2, TIP, "HostOS"),
            notes_pr(3, TIP, "GuestOS", author="someone"),
            notes_pr(4, TIP, "GuestOS", title=f"chore(release): Elect version {TIP} as GuestOS candidate"),
        ]
        self.assertEqual([(p.number, p.os_kind) for p in notes.open_notes_prs(gh)], [(1, "GuestOS"), (2, "HostOS")])

    def test_readiness(self) -> None:
        def state(checks: str = "success", files: list[Any] | None = None, status: dict[str, Any] | None = None) -> str:
            gh = gh_for(run())
            add_pr(gh, notes_pr(7, TIP, "HostOS"), checks, files)
            if status:
                gh.responses["repos/dfinity/dre/commits/head7/status"] = status
            return notes.readiness(gh, notes.open_notes_prs(gh)[0])

        self.assertEqual(state(), "ready")
        self.assertEqual(state("running"), "waiting")
        self.assertEqual(state("failure"), "failed")
        self.assertEqual(state(status={"state": "pending", "total_count": 1}), "waiting")
        self.assertEqual(state(status={"state": "failure", "total_count": 1}), "failed")
        self.assertEqual(state(files=[{"filename": f"hostos-releases/{TIP}.md", "status": "added"},
                                      {"filename": "release-index.yaml", "status": "modified"}]), "unexpected")
        self.assertEqual(state(files=[{"filename": f"hostos-releases/{TIP}.md", "status": "modified"}]), "unexpected")
        gh = gh_for(run())
        add_pr(gh, notes_pr(8, TIP, "GuestOS"))
        gh.responses["repos/dfinity/dre/commits/head8/check-runs?per_page=100"] = {"check_runs": []}
        self.assertEqual(notes.readiness(gh, notes.open_notes_prs(gh)[0]), "waiting")  # CI not started

    def test_merge_pins_the_checked_commit(self) -> None:
        gh = gh_for(run())
        add_pr(gh, notes_pr(9, TIP, "GuestOS"))
        pr = notes.open_notes_prs(gh)[0]
        self.assertTrue(notes.merge(gh, pr))
        self.assertEqual(gh.sent[-1], ("PUT", "repos/dfinity/dre/pulls/9/merge",
                                       {"merge_method": "squash", "sha": "head9"}))
        gh.write_answers[("PUT", "repos/dfinity/dre/pulls/9/merge")] = GitHubError("moved", 409)
        self.assertFalse(notes.merge(gh, pr))


class BotNotesTest(unittest.TestCase):
    """The bot's notes step, in the weekly thread."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name, value in (("THREAD", True), ("REPLY", True), ("BASE", True), ("NOTES", True),
                            ("OPERATORS", frozenset({OPERATOR}))):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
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
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300"}})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_state(self, weekly_state: dict[str, Any], **extra: Any) -> None:
        (self.dir / "state.json").write_text(json.dumps({"weekly": weekly_state, **extra}))

    def bot(self, now: dt.datetime, gh: WritingGitHub) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh, now=lambda: now)
        bot.load_state()
        return bot, fake

    def posts(self, fake: FakeCanisters) -> list[str]:
        return [args for _, m, args in fake.calls if m == "postMessage"]

    def merges(self, gh: WritingGitHub) -> list[str]:
        return [path for method, path, _ in gh.sent if method == "PUT" and path.endswith("/merge")]

    def gh(self) -> WritingGitHub:
        gh = gh_for(run(), index=LISTED, token="t")
        gh.responses[PULLS_OPEN] = []
        return gh

    def test_nothing_before_friday_morning(self) -> None:
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, _ = self.bot(dt.datetime(2026, 12, 4, 9, 55, tzinfo=UTC), gh)
        bot.turn()
        self.assertEqual(self.merges(gh), [])
        self.assertNotIn(PULLS_OPEN, gh.paths)

    def test_ready_notes_are_merged_once_and_said(self) -> None:
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        add_pr(gh, notes_pr(2302, TIP, "HostOS"))
        add_pr(gh, notes_pr(2303, OTHER, "GuestOS"))  # last week's version: not this week's to merge
        add_pr(gh, notes_pr(2304, FEATURE, "GuestOS"), checks="running")
        bot, fake = self.bot(FRI_10, gh)
        note = bot.turn()
        self.assertEqual(self.merges(gh), ["repos/dfinity/dre/pulls/2301/merge", "repos/dfinity/dre/pulls/2302/merge"])
        posts = self.posts(fake)
        self.assertEqual(len(posts), 2, posts)
        self.assertIn(f"I merged the GuestOS release notes for {TIP[:8]}", posts[0])
        self.assertIn(f"I merged the HostOS release notes for {TIP[:8]}", posts[1])
        self.assertIn(f"waiting: GuestOS {FEATURE[:8]} (checks running)", note)
        self.assertIn(f"not merged yet: GuestOS {FEATURE[:8]}", bot.facts(bot.state["weekly"]))
        # Ten minutes later the feature build's checks passed; the merged ones are gone from the list.
        gh.responses[PULLS_OPEN] = []
        add_pr(gh, notes_pr(2304, FEATURE, "GuestOS"))
        for path in (f"replica-releases/{TIP}.md", f"hostos-releases/{TIP}.md"):
            gh.responses[f"repos/dfinity/dre/contents/{path}?ref=main"] = {"sha": "x"}
        bot2, fake2 = self.bot(FRI_10 + dt.timedelta(minutes=5), gh)
        bot2.turn()
        self.assertEqual(len(self.merges(gh)), 2)  # looked five minutes ago: not yet
        bot3, fake3 = self.bot(FRI_10 + dt.timedelta(minutes=11), gh)
        bot3.turn()
        self.assertEqual(self.merges(gh)[-1], "repos/dfinity/dre/pulls/2304/merge")
        self.assertEqual(len(self.posts(fake3)), 1)
        self.assertIn("all of this week's are merged", bot3.facts(bot3.state["weekly"]))

    def test_a_later_cut_of_the_week_is_followed(self) -> None:
        gh = gh_for(run(), index=listing(LATER), token="t")
        gh.responses[PULLS_OPEN] = []
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, fake = self.bot(FRI_10, gh)
        bot.turn()
        self.assertEqual(self.merges(gh), ["repos/dfinity/dre/pulls/2301/merge"])
        posts = self.posts(fake)
        self.assertIn(f"{RC} isn't in release-index.yaml, and DRE registered {LATER}", posts[0])
        self.assertIn(f"I merged the GuestOS release notes for {TIP[:8]}", posts[1])
        w = json.loads((self.dir / "state.json").read_text())["weekly"]
        self.assertEqual((w["rc"], w["rcSwitchedFrom"]), (LATER, RC))
        self.assertEqual(w["base"], {"listed": True, "cut": [LATER]})
        self.assertIn(f"Release candidate: {LATER}", bot.facts(w))
        # The next look says nothing more about it.
        bot2, fake2 = self.bot(FRI_10 + dt.timedelta(minutes=11), gh)
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])

    def test_next_weeks_cut_is_not_this_weeks(self) -> None:
        gh = gh_for(run(), index=listing(NEXT_WEEK), token="t")
        gh.responses[PULLS_OPEN] = []
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, fake = self.bot(FRI_10, gh)
        self.assertIn(f"Release notes: {RC} isn't in release-index.yaml on main yet", bot.turn())
        self.assertEqual(self.merges(gh), [])
        self.assertEqual(json.loads((self.dir / "state.json").read_text())["weekly"]["rc"], RC)

    def test_a_failing_check_is_said_once_and_not_merged(self) -> None:
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"), checks="failure")
        bot, fake = self.bot(FRI_10, gh)
        bot.turn()
        self.assertEqual(self.merges(gh), [])
        self.assertIn("a check failed on it. DRE please take a look", self.posts(fake)[0])
        bot2, fake2 = self.bot(FRI_10 + dt.timedelta(minutes=11), gh)
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])

    def test_a_hold_stops_the_merge(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300", "held": True}})
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, _ = self.bot(FRI_10, gh)
        self.assertIn("Release notes: held by DRE", bot.turn())
        self.assertEqual(self.merges(gh), [])

    def test_standing_instructions_are_asked_before_merging(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300"}},
                         rules=["don't propose before Rüdiger read the notes"])
        self.ai = ai({"allow": False, "why": "Rüdiger hasn't read the notes"})
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, fake = self.bot(FRI_10, gh)
        bot.turn()
        self.assertEqual(self.merges(gh), [])
        self.assertIn("I'm not merging them: Rüdiger hasn't read the notes", self.posts(fake)[0])
        self.assertIn("release notes PR", self.thoughts[0])

    def test_without_a_token_or_switched_off_nothing_happens(self) -> None:
        gh = gh_for(run(), index=LISTED, token="")
        gh.responses[PULLS_OPEN] = []
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, _ = self.bot(FRI_10, gh)
        bot.turn()
        self.assertNotIn(PULLS_OPEN, gh.paths)
        with mock.patch.object(release_bot, "NOTES", False):
            gh2 = self.gh()
            add_pr(gh2, notes_pr(2301, TIP, "GuestOS"))
            bot2, _ = self.bot(FRI_10, gh2)
            bot2.turn()
            self.assertNotIn(PULLS_OPEN, gh2.paths)

    def test_hold_after_base_merged_holds_the_notes(self) -> None:
        self.thread = [{"id": "MSG-1", "author": OPERATOR, "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "@Release Agent don't propose yet", "mentions": [EXPECTED_MEMBER]}]
        self.ai = ai({"action": "hold_base"})
        gh = self.gh()
        gh.responses["repos/dfinity/dre/pulls/2300"] = {"merged_at": "2026-12-03T16:30:00Z", "state": "closed"}
        bot, fake = self.bot(dt.datetime(2026, 12, 3, 17, 0, tzinfo=UTC), gh)
        bot.turn()
        self.assertIn(f"Holding the release for {RC}", self.posts(fake)[0])
        state = json.loads((self.dir / "state.json").read_text())["weekly"]
        self.assertTrue(state["base"]["held"])

    def test_notes_alone_work_without_the_base_step(self) -> None:
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        with mock.patch.object(release_bot, "BASE", False):
            bot, _ = self.bot(FRI_10, gh)
            bot.turn()
        self.assertEqual(self.merges(gh), ["repos/dfinity/dre/pulls/2301/merge"])

    def test_due_notes_wake_the_bot(self) -> None:
        gh = self.gh()
        bot, _ = self.bot(dt.datetime(2026, 12, 4, 9, 59, tzinfo=UTC), gh)
        self.assertFalse(bot.notes_due(bot.state["weekly"]))
        bot2, _ = self.bot(FRI_10, gh)
        self.assertTrue(bot2.notes_due(bot2.state["weekly"]))
        self.assertTrue(bot2.has_news())
        bot2.turn()
        bot3, _ = self.bot(FRI_10 + dt.timedelta(minutes=5), gh)
        self.assertFalse(bot3.notes_due(bot3.state["weekly"]))  # looked five minutes ago

    def test_an_earlier_approval_is_asked_again_before_merging(self) -> None:
        step = (f"merge the GuestOS release notes PR for {TIP[:8]} (https://github.com/dfinity/dre/pull/2301), "
                "which makes the release controller submit its proposal")
        rule = "don't propose after 11:00 UTC"
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300"},
                          "notes": {"ruleCheck": {"key": f"{step}|{rule}", "at": FRI_10.isoformat(),
                                                  "allow": True, "why": "before 11:00"}}},
                         rules=[rule])
        self.ai = ai({"allow": False, "why": "it's past 11:00 UTC"})
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        bot, fake = self.bot(dt.datetime(2026, 12, 4, 11, 1, tzinfo=UTC), gh)
        bot.turn()
        self.assertEqual(self.merges(gh), [])
        self.assertEqual(len(self.thoughts), 1)  # asked again, not taken from the cache
        self.assertIn("it's past 11:00 UTC", self.posts(fake)[0])

    def test_the_registered_recut_is_found_without_the_base_step(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300"}},
                         rules=["only merge notes for the re-cut"])
        self.ai = ai({"allow": True, "why": "it's the re-cut"})
        index = INDEX.replace("releases:\n", f"releases:\n  - rc_name: {RECUT}\n    versions:\n"
                                              f"      - name: base\n        version: {RECUT_TIP}\n", 1)
        gh = gh_for(run(), index=index, token="t")
        gh.responses[PULLS_OPEN] = []
        gh.responses[THU_REFS] = [{"ref": f"refs/heads/{RC}"}, {"ref": f"refs/heads/{RECUT}"}]
        add_pr(gh, notes_pr(2301, RECUT_TIP, "GuestOS"))
        with mock.patch.object(release_bot, "BASE", False):
            bot, _ = self.bot(FRI_10, gh)  # the state still names the morning's RC
            bot.turn()
        self.assertEqual(self.merges(gh), ["repos/dfinity/dre/pulls/2301/merge"])
        self.assertIn(f"Release candidate: {RECUT}.", self.thoughts[0])  # the rule check names the re-cut

    def test_each_prs_refusal_is_kept_for_the_hour(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300"}},
                         rules=["don't propose this week"])
        self.ai = ai({"allow": False, "why": "not this week"})
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        add_pr(gh, notes_pr(2302, TIP, "HostOS"))
        bot, _ = self.bot(FRI_10, gh)
        bot.turn()
        self.assertEqual(len(self.thoughts), 2)
        self.assertIn("Now: Friday 2026-12-04 10:05 UTC.", self.thoughts[0])  # time-based rules can be judged
        bot2, _ = self.bot(FRI_10 + dt.timedelta(minutes=11), gh)
        bot2.turn()
        self.assertEqual(len(self.thoughts), 2)  # both refusals still cached, no new AI calls
        self.assertEqual(self.merges(gh), [])

    def test_no_merge_once_sundays_cutoff_passed_during_the_look(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": True,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300"}},
                         rules=["only merge notes after the forum post is up"])
        clock = [dt.datetime(2026, 12, 6, 17, 59, 50, tzinfo=UTC)]

        def slow_think(_args: str) -> Any:
            clock[0] = dt.datetime(2026, 12, 6, 18, 0, 5, tzinfo=UTC)  # the AI took 15 s
            return ai({"allow": True, "why": "the post is up"})

        self.answers[(OPEN_AGENTS, "agentThink")] = slow_think
        gh = self.gh()
        add_pr(gh, notes_pr(2301, TIP, "GuestOS"))
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh, now=lambda: clock[0])
        bot.load_state()
        self.assertIn("Sunday's cutoff passed", bot.turn())
        self.assertEqual(self.merges(gh), [])

    def test_status_answers_in_plain_words_with_what_comes_next(self) -> None:
        self.thread = [{"id": "MSG-1", "author": OPERATOR, "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "@Release Agent what are your next steps?", "mentions": [EXPECTED_MEMBER]}]
        self.ai = ai({"action": "status", "reply": "Base is in. Next the release controller opens the notes PRs, "
                                                   "and I merge them on Friday morning."})
        gh = self.gh()
        gh.responses["repos/dfinity/dre/pulls/2300"] = {"merged_at": "2026-12-03T16:30:00Z", "state": "closed"}
        bot, fake = self.bot(dt.datetime(2026, 12, 3, 17, 0, tzinfo=UTC), gh)
        bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1, posts)
        self.assertIn("Base is in. Next the release controller opens the notes PRs", posts[0])
        self.assertNotIn("Week of Thursday", posts[0])  # not the raw facts
        prompt = self.thoughts[0]
        self.assertIn("Base: in release-index.yaml (https://github.com/dfinity/dre/pull/2300, merged)", prompt)
        self.assertIn("Next: the release controller drafts the release notes", prompt)
        self.assertIn("from Friday 10:00 UTC I merge them", prompt)
        state = json.loads((self.dir / "state.json").read_text())["weekly"]
        self.assertTrue(state["base"]["prMerged"])

    def test_status_without_a_reply_falls_back_to_the_facts(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False,
                          "base": {"pr": "https://github.com/dfinity/dre/pull/2300", "autoMerge": True}})
        self.thread = [{"id": "MSG-1", "author": OPERATOR, "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "@Release Agent status", "mentions": [EXPECTED_MEMBER]}]
        self.ai = ai({"action": "status"})
        gh = self.gh()
        gh.responses["repos/dfinity/dre/pulls/2300"] = {"merged_at": None, "state": "open"}
        bot, fake = self.bot(dt.datetime(2026, 12, 3, 17, 0, tzinfo=UTC), gh)
        bot.turn()
        post = self.posts(fake)[0]
        self.assertIn("Base: PR opened, https://github.com/dfinity/dre/pull/2300, not merged yet; GitHub's "
                      "auto-merge is on, so it merges by itself once CI passes.", post)
        self.assertIn("Next: the base PR https://github.com/dfinity/dre/pull/2300 has to merge", post)

    def test_without_a_known_auto_merge_the_base_pr_isnt_promised_to_merge(self) -> None:
        gh = self.gh()
        bot, _ = self.bot(dt.datetime(2026, 12, 3, 17, 0, tzinfo=UTC), gh)
        facts = bot.facts(bot.state["weekly"])  # the state from before autoMerge was recorded
        self.assertIn("not merged yet; merge not confirmed yet.", facts)
        self.assertNotIn("merges by itself", facts)

    def test_the_ai_words_status_from_a_fresh_look(self) -> None:
        self.write_state({"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": [], "closed": False})
        self.thread = [{"id": "MSG-1", "author": OPERATOR, "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "@Release Agent status", "mentions": [EXPECTED_MEMBER]}]
        self.ai = ai({"action": "status", "reply": "Testing is green."})
        bot, _ = self.bot(dt.datetime(2026, 12, 3, 11, 0, tzinfo=UTC), self.gh())
        bot.turn()
        self.assertIn("Release Testing: green on", self.thoughts[0])  # not "not checked yet"

    def test_some_notes_merged_keeps_the_rest_in_next_steps(self) -> None:
        bot, _ = self.bot(FRI_10, self.gh())
        w = {"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "base": {"listed": True},
             "notes": {"merged": ["https://github.com/dfinity/dre/pull/2301"]}}
        steps = bot.next_steps(w)
        self.assertIn("notes merged so far (https://github.com/dfinity/dre/pull/2301)", steps)
        self.assertIn("for this week's other notes PRs, from Friday 10:00 UTC I merge them", steps)

    def test_after_sundays_cutoff_notes_are_left_to_dre(self) -> None:
        bot, _ = self.bot(dt.datetime(2026, 12, 6, 18, 0, tzinfo=UTC), self.gh())
        w = {"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "base": {"listed": True}}
        steps, facts = bot.next_steps(w), bot.facts(w)
        self.assertIn("DRE merges them (Sunday's 18:00 UTC cutoff for my merges has passed)", steps)
        self.assertNotIn("I merge them", steps)
        self.assertIn("no longer merged automatically (Sunday's 18:00 UTC cutoff has passed)", facts)
        before, _ = self.bot(dt.datetime(2026, 12, 3, 17, 0, tzinfo=UTC), self.gh())
        self.assertIn("from Friday 10:00 UTC I merge them", before.next_steps(w))  # the promise before the window

    def test_missing_release_state_isnt_a_passed_cutoff(self) -> None:
        bot, _ = self.bot(FRI_10, self.gh())
        recovered = {"week": "2026-12-03", "root": "MSG-Q", "rc": ""}  # Friday recovery: no RC known
        no_root = {"week": "2026-12-03", "rc": RC, "base": {"listed": True}}
        for w in (recovered, no_root):
            text = bot.facts(w) + bot.next_steps(w)
            self.assertNotIn("cutoff", text)
        self.assertIn("Base: waits for this week's release candidate.", bot.facts(recovered))
        self.assertIn("I merge them", bot.next_steps(no_root))


if __name__ == "__main__":
    unittest.main()


class WeekRcTest(unittest.TestCase):
    WEEK = dt.date(2026, 12, 3)

    def test_thursdays_listed_cut_wins(self) -> None:
        index = listing(LATER).replace("releases:\n", f"releases:\n  - rc_name: {RC}\n    versions: []\n", 1)
        self.assertEqual(release.week_rc(index, self.WEEK, [RC], RC), RC)

    def test_a_same_day_recut_wins_over_a_later_day(self) -> None:
        recut = "rc--2026-12-03_09-00"
        index = listing(LATER).replace("releases:\n", f"releases:\n  - rc_name: {recut}\n    versions: []\n", 1)
        self.assertEqual(release.week_rc(index, self.WEEK, [RC, recut], RC), recut)

    def test_else_the_newest_later_cut_of_the_week(self) -> None:
        index = listing("rc--2026-12-05_03-00").replace(
            "releases:\n", f"releases:\n  - rc_name: {LATER}\n    versions: []\n", 1)
        self.assertEqual(release.week_rc(index, self.WEEK, [RC], RC), "rc--2026-12-05_03-00")

    def test_else_the_recorded_one(self) -> None:
        for rc in (NEXT_WEEK, "rc--2026-12-03_03-27-enable-heap-limits", "rc--2026-11-26_03-20"):
            self.assertEqual(release.week_rc(listing(rc), self.WEEK, [RC], RC), RC, rc)
