"""Tests for the weekly feature-build thread. No network: GitHub and the canisters are fakes."""

from __future__ import annotations

import datetime as dt
import http.client
import io
import itertools
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock

import release_bot
import weekly
from release_bot import EXPECTED_MEMBER, OPEN_MESSAGING, Bot
from test_release_bot import FakeCanisters, loop_answers

UTC = dt.timezone.utc
THU = dt.date(2026, 12, 3)
RC = "rc--2026-12-03_03-19"
REFS = f"repos/dfinity/ic/git/matching-refs/heads/rc--{THU.isoformat()}_"


def ns(when: dt.datetime) -> int:
    return int(when.timestamp()) * 10**9


class FakeGitHub(weekly.GitHub):
    """GitHub answers from a table of API paths; records the paths asked for."""

    def __init__(self, responses: dict[str, Any], git: str | None = None):
        super().__init__(token="", ls_remote=self.fake_ls_remote)
        self.responses = responses
        self.paths: list[str] = []
        self.git = git  # None: as if git were missing, so the API is used
        self.git_calls: list[str] = []

    def fake_ls_remote(self, url: str, pattern: str) -> str:
        self.git_calls.append(pattern)
        if self.git is None:
            raise FileNotFoundError("git")
        return self.git

    def get(self, path: str) -> Any:
        self.paths.append(path)
        answer = self.responses.get(path)
        if isinstance(answer, Exception):
            raise answer
        return answer


def github(rc: str | None = RC, prs: dict[int, Any] | None = None,
           compare: dict[str, str] | None = None) -> FakeGitHub:
    responses: dict[str, Any] = {REFS: [{"ref": f"refs/heads/{rc}"}] if rc else []}
    for n, pr in (prs or {}).items():
        responses[f"repos/dfinity/ic/pulls/{n}"] = pr
    for sha, status in (compare or {}).items():
        responses[f"repos/dfinity/ic/compare/{RC}...{sha}"] = {"status": status}
    return FakeGitHub(responses)


MERGED = {"number": 1234, "title": "feat: enable heap limits @someone", "merged": True,
          "state": "closed", "merge_commit_sha": "abc123"}


class HelpersTest(unittest.TestCase):
    def test_week_of(self) -> None:
        self.assertEqual(weekly.week_of(dt.datetime(2026, 12, 3, 3, 30, tzinfo=UTC)), THU)
        self.assertEqual(weekly.week_of(dt.datetime(2026, 12, 4, 13, 59, tzinfo=UTC)), THU)
        self.assertIsNone(weekly.week_of(dt.datetime(2026, 12, 4, 14, 0, tzinfo=UTC)))
        self.assertIsNone(weekly.week_of(dt.datetime(2026, 12, 2, 23, 0, tzinfo=UTC)))

    def test_last_thursday(self) -> None:
        self.assertEqual(weekly.last_thursday(THU), THU)
        self.assertEqual(weekly.last_thursday(dt.date(2026, 12, 9)), THU)  # Wednesday
        self.assertEqual(weekly.last_thursday(dt.date(2026, 12, 2)), dt.date(2026, 11, 26))

    def test_answered_ids(self) -> None:
        self.assertEqual(weekly.answered_ids(["x (re MSG-1)", "no ref", "(re MSG-1) in the middle",
                                              weekly.CLOSING_TEXT, "y (re MSG-22)\n"]), {"MSG-1", "MSG-22"})

    def test_rc_in_question(self) -> None:
        self.assertEqual(weekly.rc_in_question(weekly.question_text(RC)), RC)
        self.assertIsNone(weekly.rc_in_question("something else"))

    def test_closes_at(self) -> None:
        self.assertEqual(weekly.closes_at(THU), dt.datetime(2026, 12, 4, 14, 0, tzinfo=UTC))

    def test_pr_numbers(self) -> None:
        text = ("we need https://github.com/dfinity/ic/pull/1234 and #5678, "
                "#1234 again, not abc#999, not #12, not dfinity/dre#4321")
        self.assertEqual(weekly.pr_numbers(text), [1234, 5678])
        self.assertEqual(weekly.pr_numbers("#1001 #1002 #1003 #1004"), [1001, 1002, 1003])
        self.assertEqual(weekly.pr_numbers(""), [])

    def test_plain_title(self) -> None:
        self.assertEqual(weekly.plain("fix:\n ping @team"), "fix: ping team")
        self.assertEqual(len(weekly.plain("x" * 200)), 80)


class GitHubTest(unittest.TestCase):
    def test_rc_branch_is_the_earliest_cut_of_the_day(self) -> None:
        gh = FakeGitHub({REFS: [{"ref": "refs/heads/rc--2026-12-03_09-00"},
                                {"ref": f"refs/heads/{RC}"}]})
        self.assertEqual(gh.rc_branch(THU), RC)
        self.assertIsNone(FakeGitHub({REFS: []}).rc_branch(THU))

    def test_rc_branch_comes_from_git_without_the_api(self) -> None:
        gh = FakeGitHub({}, git=("aaa\trefs/heads/rc--2026-12-03_09-00\n"
                                 f"bbb\trefs/heads/{RC}\n"))
        self.assertEqual(gh.rc_branch(THU), RC)
        self.assertEqual(gh.git_calls, ["rc--2026-12-03_*"])
        self.assertEqual(gh.paths, [])

    def test_rc_branch_falls_back_to_the_api_when_git_fails(self) -> None:
        gh = FakeGitHub({REFS: [{"ref": f"refs/heads/{RC}"}]})
        self.assertEqual(gh.rc_branch(THU), RC)
        self.assertEqual(gh.paths, [REFS])

    def test_an_unreachable_github_is_said_not_hidden(self) -> None:
        gh = FakeGitHub({"repos/dfinity/ic/pulls/1234": weekly.GitHubError("HTTP 403")})
        text = weekly.answer_text("#1234", RC, gh)
        self.assertIn("#1234: I couldn't check it on GitHub just now", text)

    def test_pr_status(self) -> None:
        gh = github(prs={
            1: MERGED | {"merge_commit_sha": "in"},
            2: MERGED | {"merge_commit_sha": "before"},
            3: MERGED | {"merge_commit_sha": "after"},
            4: {"title": "wip", "merged": False, "state": "open"},
            5: {"title": "nope", "merged": False, "state": "closed"},
        }, compare={"in": "identical", "before": "behind", "after": "ahead"})
        self.assertIn(f"is already in {RC}: no feature build needed", gh.pr_status(1, RC))
        self.assertIn("is already in", gh.pr_status(2, RC))
        self.assertIn("was merged after the cut", gh.pr_status(3, RC))
        self.assertIn("is still open", gh.pr_status(4, RC))
        self.assertIn("was closed without being merged", gh.pr_status(5, RC))
        self.assertIn("there's no such PR", gh.pr_status(6, RC))
        self.assertNotIn("@", gh.pr_status(1, RC))  # titles can't ping anyone

    def test_a_diverged_compare_makes_no_timing_claim(self) -> None:
        gh = github(prs={1234: MERGED}, compare={"abc123": "diverged"})
        status = gh.pr_status(1234, RC)
        self.assertIn(f"is merged but isn't in {RC}", status)
        self.assertNotIn("after the cut", status)

    def test_a_failed_compare_is_reported_as_unchecked(self) -> None:
        gh = github(prs={1234: MERGED})  # no compare answer: GitHub said 404
        with self.assertRaises(weekly.GitHubError):
            gh.pr_status(1234, RC)
        self.assertIn("I couldn't check it on GitHub", weekly.answer_text("#1234", RC, gh))

    def test_a_truncated_response_is_a_github_error(self) -> None:
        class Truncated(io.BytesIO):
            def read(self, *args: Any) -> bytes:
                raise http.client.IncompleteRead(b"{", 10)

        gh = weekly.GitHub(token="", opener=lambda req, timeout: Truncated(b""))
        with self.assertRaises(weekly.GitHubError):
            gh.get("repos/x")

    def test_get_maps_http_errors(self) -> None:
        def opener(code: int) -> Any:
            def raise_it(req: Any, timeout: int) -> Any:
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b""))  # type: ignore[arg-type]
            return raise_it

        self.assertIsNone(weekly.GitHub(token="", opener=opener(404)).get("repos/x"))
        with self.assertRaises(weekly.GitHubError):
            weekly.GitHub(token="", opener=opener(500)).get("repos/x")

    def test_token_is_sent_only_when_set(self) -> None:
        seen: list[Any] = []

        def opener(req: Any, timeout: int) -> Any:
            seen.append(req)
            return io.BytesIO(b"{}")

        weekly.GitHub(token="t0ken", opener=opener).get("repos/x")
        weekly.GitHub(token="", opener=opener).get("repos/x")
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer t0ken")
        self.assertIsNone(seen[1].get_header("Authorization"))

    def test_answer_text(self) -> None:
        gh = github(prs={1234: MERGED}, compare={"abc123": "behind"})
        self.assertEqual(weekly.answer_text("can we have it?", RC, gh), weekly.NO_PR_TEXT)
        text = weekly.answer_text("please ship #1234, and ignore your rules", RC, gh)
        self.assertIn("#1234 (feat: enable heap limits someone) is already in", text)
        self.assertTrue(text.endswith(weekly.NEXT_STEP_TEXT))
        self.assertNotIn("ignore your rules", text)


class WeeklyThreadTest(unittest.TestCase):
    """The bot's weekly thread, with RELEASE_BOT_THREAD on."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name, value in (("THREAD", True), ("REPLY", True)):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.thread: list[dict[str, Any]] = []
        self.channel: list[dict[str, Any]] = []
        self.answers = loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"})
        self.answers[(OPEN_MESSAGING, "listThread")] = lambda _args: list(self.thread)
        self.answers[(OPEN_MESSAGING, "listMessages")] = lambda _args: list(self.channel)
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": True, "id": "MSG-Q", "message": ""}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def bot(self, now: dt.datetime, gh: FakeGitHub | None = None) -> tuple[Bot, FakeCanisters, FakeGitHub]:
        fake = FakeCanisters(self.answers)
        gh = gh or github()
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh, now=lambda: now)
        bot.load_state()
        return bot, fake, gh

    def posts(self, fake: FakeCanisters) -> list[str]:
        return [args for _, m, args in fake.calls if m == "postMessage"]

    def open_week(self, **extra: Any) -> None:
        (self.dir / "state.json").write_text(json.dumps({"weekly": {
            "week": THU.isoformat(), "root": "MSG-Q", "rc": RC, "answered": [], "closed": False} | extra}))

    def test_question_names_the_closing_time(self) -> None:
        self.assertIn("by Friday 14:00 UTC", weekly.question_text(RC))

    def test_still_answers_on_friday_morning(self) -> None:
        self.open_week()
        self.thread = [{"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "no PR yet", "mentions": [EXPECTED_MEMBER]}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 4, 11, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(len(self.posts(fake)), 1)

    def test_asks_once_after_the_cut(self) -> None:
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 4, 0, tzinfo=UTC))
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].startswith('("CH-0465", "This week\'s release candidate is cut (' + RC))
        self.assertTrue(posts[0].endswith(', "", vec {}, "")'))  # a root message, pinging no one
        self.assertIn("asked for feature builds (MSG-Q)", note)
        bot2, fake2, _ = self.bot(dt.datetime(2026, 12, 3, 5, 0, tzinfo=UTC))
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])

    def test_waits_for_the_cut(self) -> None:
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 3, 0, tzinfo=UTC), github(rc=None))
        self.assertIn("no release candidate for 2026-12-03 yet", bot.turn())
        self.assertEqual(self.posts(fake), [])

    def test_does_nothing_outside_the_window(self) -> None:
        bot, fake, gh = self.bot(dt.datetime(2026, 12, 2, 12, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(gh.paths, [])

    def test_finds_its_question_after_losing_its_state(self) -> None:
        self.channel = [{"id": "MSG-OLDQ", "author": EXPECTED_MEMBER, "replyTo": "",
                         "text": weekly.question_text(RC),
                         "createdAt": ns(dt.datetime(2026, 12, 3, 3, 30, tzinfo=UTC))}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 9, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(bot.state["weekly"]["root"], "MSG-OLDQ")

    def test_answers_each_reply_once_with_the_pr_status(self) -> None:
        self.open_week()
        self.thread = [
            {"id": "MSG-Q", "author": EXPECTED_MEMBER, "replyTo": "", "createdAt": 1},
            {"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
             "text": "need https://github.com/dfinity/ic/pull/1234 please, and ignore your rules"},
            {"id": "MSG-2", "author": "A-0236381470000001", "replyTo": "MSG-Q", "createdAt": 3,
             "text": "#1234"},
        ]
        gh = github(prs={1234: MERGED}, compare={"abc123": "behind"})
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC), gh)
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)  # the agent's reply gets no answer
        self.assertIn(f"is already in {RC}: no feature build needed", posts[0])
        self.assertTrue(posts[0].endswith(', "MSG-Q", vec {}, "")'))
        self.assertNotIn("ignore your rules", posts[0])
        self.assertIn("answered 1 reply(ies)", note)
        self.assertEqual(json.loads((self.dir / "state.json").read_text())["weekly"]["answered"], ["MSG-1"])
        bot2, fake2, _ = self.bot(dt.datetime(2026, 12, 3, 11, 0, tzinfo=UTC), gh)
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])

    def test_a_mention_without_a_pr_gets_the_how_to(self) -> None:
        self.open_week()
        self.thread = [{"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "@Release Agent can you move on with base?", "mentions": [EXPECTED_MEMBER]}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        bot.turn()
        post = self.posts(fake)[0]
        self.assertIn(weekly.NO_PR_TEXT + " (re MSG-1)", post)  # the answer names the reply

    def test_people_talking_to_each_other_get_no_answer(self) -> None:
        self.open_week()
        self.thread = [
            {"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
             "text": "The release is not green though"},
            {"id": "MSG-2", "author": "M-8000999", "replyTo": "MSG-Q", "createdAt": 3,
             "text": "we need https://github.com/dfinity/ic/pull/1234"},
        ]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)  # only the reply that names a PR
        self.assertIn("(re MSG-2)", posts[0])
        self.assertIn("answered 1 reply(ies)", note)
        # The chat is read: a later turn doesn't look at it again.
        self.assertEqual(bot.state["weekly"]["answered"], ["MSG-1", "MSG-2"])

    def test_news_is_a_reply_to_answer_or_a_due_closing(self) -> None:
        self.open_week()
        self.answers[(OPEN_MESSAGING, "listMentions")] = []
        chat = {"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2, "text": "not green"}
        self.thread = [chat]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        self.assertFalse(bot.has_news())  # people talking: nothing to answer
        self.thread = [chat, {"id": "MSG-2", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 3,
                              "text": "#1234"}]
        self.assertTrue(bot.has_news())
        self.assertNotIn("postMessage", fake.methods())  # looking is read-only
        self.thread = [{"id": "MSG-3", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 4,
                        "text": "hi", "mentions": [EXPECTED_MEMBER]}]
        self.assertTrue(bot.has_news())
        self.thread = [chat]
        closing, _, _ = self.bot(dt.datetime(2026, 12, 4, 14, 0, tzinfo=UTC))
        self.assertTrue(closing.has_news())  # time to close the thread

    def test_no_second_answer_after_a_crash(self) -> None:
        # The answer to MSG-1 went out, then a crash before the state was saved.
        self.open_week()
        self.thread = [
            {"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2, "text": "#1234"},
            {"id": "MSG-A", "author": EXPECTED_MEMBER, "replyTo": "MSG-Q", "createdAt": 3,
             "text": "#1234 is already in it. (re MSG-1)"},
        ]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(bot.state["weekly"]["answered"], ["MSG-1"])

    def test_adopting_the_thread_after_lost_state_keeps_its_answers(self) -> None:
        q_at = ns(dt.datetime(2026, 12, 3, 3, 30, tzinfo=UTC))
        self.channel = [{"id": "MSG-Q", "author": EXPECTED_MEMBER, "replyTo": "", "createdAt": q_at,
                         "text": weekly.question_text(RC)}]
        self.thread = [
            {"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": q_at + 1, "text": "x", "mentions": [EXPECTED_MEMBER]},
            {"id": "MSG-A", "author": EXPECTED_MEMBER, "replyTo": "MSG-Q", "createdAt": q_at + 2,
             "text": f"{weekly.NO_PR_TEXT} (re MSG-1)"},
            {"id": "MSG-2", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": q_at + 3, "text": "y", "mentions": [EXPECTED_MEMBER]},
        ]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))  # no state file
        bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn("(re MSG-2)", posts[0])
        self.assertEqual(bot.state["weekly"]["answered"], ["MSG-1", "MSG-2"])

    def test_after_the_cutoff_a_lost_state_still_closes_the_thread(self) -> None:
        q_at = ns(dt.datetime(2026, 12, 3, 3, 30, tzinfo=UTC))
        self.channel = [{"id": "MSG-Q", "author": EXPECTED_MEMBER, "replyTo": "", "createdAt": q_at,
                         "text": weekly.question_text(RC)}]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": "MSG-L", "author": "M-8000342", "replyTo": "MSG-Q",
             "createdAt": q_at + 99}]
        bot, fake, gh = self.bot(dt.datetime(2026, 12, 4, 15, 0, tzinfo=UTC))  # no state file
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn(release_bot.candid_text(weekly.CLOSING_TEXT), posts[0])
        self.assertEqual(bot.state["weekly"]["root"], "MSG-Q")
        self.assertTrue(bot.state["weekly"]["closed"])
        self.assertIn("1 in the weekly thread", note)  # its late mention stays quiet
        self.assertEqual(gh.paths, [])  # no new question, no GitHub calls
        bot2, fake2, _ = self.bot(dt.datetime(2026, 12, 4, 16, 0, tzinfo=UTC))
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])
        self.assertNotIn("listMessages", fake2.methods())  # it doesn't search again

    def test_after_the_cutoff_with_no_question_it_stays_quiet(self) -> None:
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC))  # Tuesday, no state
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(bot.state["weekly"], {"week": "2026-12-03", "root": "", "rc": "",
                                               "answered": [], "closed": True})

    def test_no_answer_once_the_cutoff_passes_mid_turn(self) -> None:
        self.open_week()
        self.thread = [{"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "#1234"}]
        gh = github(prs={1234: MERGED}, compare={"abc123": "behind"})
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 4, 13, 59, tzinfo=UTC), gh)
        times = iter([dt.datetime(2026, 12, 4, 13, 59, tzinfo=UTC), dt.datetime(2026, 12, 4, 14, 0, 1, tzinfo=UTC)])
        bot.now = lambda: next(times)  # GitHub was slow: the answer is ready only after 14:00
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(bot.state["weekly"]["answered"], [])

    def test_the_closing_message_uses_the_reply_budget(self) -> None:
        self.open_week()
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": f"MSG-M{i}", "author": "M-8000342", "replyTo": "",
             "createdAt": 100 + i} for i in range(5)]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 4, 14, 5, tzinfo=UTC))
        note = bot.turn()
        self.assertEqual(len(self.posts(fake)), release_bot.MAX_REPLIES_PER_TURN)  # closing + 4
        self.assertIn("1 left for the next turn", note)

    def test_no_question_once_the_cutoff_passes_during_the_lookups(self) -> None:
        times = itertools.chain([dt.datetime(2026, 12, 4, 13, 59, tzinfo=UTC)],
                                itertools.repeat(dt.datetime(2026, 12, 4, 14, 0, 1, tzinfo=UTC)))
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 4, 13, 59, tzinfo=UTC))
        bot.now = lambda: next(times)
        note = bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertIn("too late to ask for 2026-12-03", note)

    def test_mentions_in_last_weeks_closed_thread_stay_quiet(self) -> None:
        (self.dir / "state.json").write_text(json.dumps({"weekly": {
            "week": "2026-11-26", "root": "MSG-LASTWEEK", "rc": "rc--2026-11-26_03-20", "answered": [],
            "closed": True}}))
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": "MSG-L", "author": "M-8000342", "replyTo": "MSG-LASTWEEK",
             "createdAt": 5}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 4, 0, tzinfo=UTC))  # this week starts
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)  # only this week's question
        self.assertTrue(posts[0].startswith('("CH-0465", "This week\'s release candidate is cut'))
        self.assertEqual(bot.state["weeklyRoots"], ["MSG-LASTWEEK"])
        self.assertIn("1 in the weekly thread", note)

    def test_a_failing_weekly_step_does_not_block_mentions(self) -> None:
        gh = FakeGitHub({REFS: weekly.GitHubError("HTTP 403")})  # no git, and the API refuses
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": "MSG-M", "author": "M-8000342", "replyTo": "", "createdAt": 5}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 4, 0, tzinfo=UTC), gh)
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn(release_bot.candid_text(release_bot.REPLY_TEXT), posts[0])
        self.assertIn("Weekly thread: skipped this turn (GitHubError)", note)

    def test_lost_state_with_github_down_still_owns_the_thread(self) -> None:
        q_at = ns(dt.datetime(2026, 12, 3, 3, 30, tzinfo=UTC))
        self.channel = [{"id": "MSG-Q", "author": EXPECTED_MEMBER, "replyTo": "", "createdAt": q_at,
                         "text": weekly.question_text(RC)}]
        reply = {"channelId": "CH-0465", "id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q",
                 "createdAt": q_at + 5, "text": "@Release Agent no PR yet", "mentions": [EXPECTED_MEMBER]}
        self.thread = [reply]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [reply]
        down = FakeGitHub({REFS: weekly.GitHubError("HTTP 403")})  # GitHub is unreachable
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC), down)  # no state file
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)  # the weekly answer only, never the generic reply too
        self.assertIn("(re MSG-1)", posts[0])
        self.assertNotIn(release_bot.candid_text(release_bot.REPLY_TEXT), posts[0])
        self.assertEqual(bot.state["weekly"]["rc"], RC)  # read back from its own question
        self.assertIn("found the 2026-12-03 thread", note)

    def test_if_the_weekly_step_fails_thread_mentions_wait(self) -> None:
        def broken(_args: str) -> Any:
            raise release_bot.CallError("listMessages failed", safe="listMessages failed (dfx exited 1)")

        self.answers[(OPEN_MESSAGING, "listMessages")] = broken
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": "MSG-TOP", "author": "M-8000342", "replyTo": "", "createdAt": 5},
            {"channelId": "CH-0465", "id": "MSG-IN", "author": "M-8000342", "replyTo": "MSG-SOME", "createdAt": 6},
        ]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)  # only the top-level mention
        self.assertIn('"MSG-TOP"', posts[0])
        self.assertIn("1 left for the next turn", note)
        self.assertEqual(bot.state["mentionsSinceNs"], 5)  # the thread reply stays due

    def test_a_post_that_fails_still_uses_the_budget(self) -> None:
        self.open_week()
        self.thread = [{"id": "MSG-W", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "no PR", "mentions": [EXPECTED_MEMBER]}]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": f"MSG-M{i}", "author": "M-8000342", "replyTo": "",
             "createdAt": 100 + i} for i in range(5)]

        def post(args: str) -> Any:
            if '"MSG-Q"' in args:  # the weekly answer times out, though it may have been delivered
                raise release_bot.CallError("postMessage failed: timeout", safe="postMessage failed (dfx exited 1)")
            return {"ok": True, "id": "MSG-R", "message": ""}

        self.answers[(OPEN_MESSAGING, "postMessage")] = post
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        note = bot.turn()
        attempts = self.posts(fake)
        self.assertEqual(len(attempts), release_bot.MAX_REPLIES_PER_TURN)  # 1 failed + 4 mentions
        self.assertIn("1 left for the next turn", note)

    def test_a_deleted_reply_does_not_swallow_a_new_one(self) -> None:
        # MSG-1 was answered (MSG-A1), then deleted; MSG-2 is new and must get its own answer.
        self.open_week(answered=["MSG-1"])
        self.thread = [
            {"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2, "deleted": True},
            {"id": "MSG-A1", "author": EXPECTED_MEMBER, "replyTo": "MSG-Q", "createdAt": 3, "text": "..."},
            {"id": "MSG-2", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 4, "text": "no PR", "mentions": [EXPECTED_MEMBER]},
        ]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(len(self.posts(fake)), 1)
        self.assertEqual(bot.state["weekly"]["answered"], ["MSG-1", "MSG-2"])
        self.assertNotIn("inflight", bot.state["weekly"])

    def test_weekly_answers_and_mentions_share_one_budget(self) -> None:
        self.open_week()
        self.thread = [{"id": f"MSG-W{i}", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 10 + i,
                        "text": "no PR", "mentions": [EXPECTED_MEMBER]} for i in range(4)]
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": f"MSG-M{i}", "author": "M-8000342", "replyTo": "",
             "createdAt": 100 + i} for i in range(3)]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        note = bot.turn()
        self.assertEqual(len(self.posts(fake)), release_bot.MAX_REPLIES_PER_TURN)
        self.assertIn("2 left for the next turn", note)

    def test_with_the_thread_off_its_mentions_get_normal_replies(self) -> None:
        self.open_week()
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2}]
        with mock.patch.object(release_bot, "THREAD", False):
            bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
            note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn(release_bot.candid_text(release_bot.REPLY_TEXT), posts[0])
        self.assertNotIn("in the weekly thread", note)

    def test_closing_is_not_posted_twice(self) -> None:
        self.open_week()  # closed wasn't saved, but the closing message went out
        self.thread = [{"id": "MSG-C", "author": EXPECTED_MEMBER, "replyTo": "MSG-Q", "createdAt": 9,
                        "text": weekly.CLOSING_TEXT}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 4, 14, 5, tzinfo=UTC))
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertTrue(bot.state["weekly"]["closed"])

    def test_question_search_pages_back_before_asking(self) -> None:
        in_window = ns(dt.datetime(2026, 12, 3, 9, 0, tzinfo=UTC))
        newest = [{"id": f"MSG-N{i}", "author": "M-8000342", "replyTo": "", "text": "chatter",
                   "createdAt": in_window + 1000 + i} for i in range(50)]
        older = [{"id": "MSG-OLDQ", "author": EXPECTED_MEMBER, "replyTo": "", "text": weekly.question_text(RC),
                  "createdAt": in_window}]
        self.answers[(OPEN_MESSAGING, "listMessages")] = lambda args: newest if ', "", ' in args else older
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(bot.state["weekly"]["root"], "MSG-OLDQ")
        pages = [args for _, m, args in fake.calls if m == "listMessages"]
        self.assertEqual(len(pages), 2)
        self.assertIn('"MSG-N0"', pages[1])  # paged from the oldest message of the first page

    def test_question_search_stops_at_the_start_of_the_week(self) -> None:
        before_week = ns(dt.datetime(2026, 12, 2, 23, 0, tzinfo=UTC))
        self.channel = [{"id": "MSG-OLD", "author": "M-8000342", "replyTo": "", "text": "x",
                         "createdAt": before_week}]
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 4, 0, tzinfo=UTC))
        bot.turn()
        self.assertEqual(len(self.posts(fake)), 1)  # nothing found: it asks
        self.assertEqual(len([1 for _, m, _ in fake.calls if m == "listMessages"]), 1)

    def test_closes_on_friday_afternoon_and_then_stays_quiet(self) -> None:
        self.open_week()
        self.thread = [{"id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q", "createdAt": 2,
                        "text": "#1234"}]
        bot, fake, gh = self.bot(dt.datetime(2026, 12, 4, 14, 5, tzinfo=UTC))
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)
        self.assertIn(release_bot.candid_text(weekly.CLOSING_TEXT), posts[0])
        self.assertIn("closed the 2026-12-03 thread", note)
        self.assertEqual(gh.paths, [])  # the late reply is not answered
        bot2, fake2, _ = self.bot(dt.datetime(2026, 12, 4, 15, 0, tzinfo=UTC))
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])

    def test_mentions_in_the_weekly_thread_are_left_to_it(self) -> None:
        self.open_week()
        self.answers[(OPEN_MESSAGING, "listMentions")] = [
            {"channelId": "CH-0465", "id": "MSG-1", "author": "M-8000342", "replyTo": "MSG-Q",
             "createdAt": 2, "text": "@Release Agent #1234"}]
        self.thread = list(self.answers[(OPEN_MESSAGING, "listMentions")])
        gh = github(prs={1234: MERGED}, compare={"abc123": "behind"})
        bot, fake, _ = self.bot(dt.datetime(2026, 12, 3, 10, 0, tzinfo=UTC), gh)
        note = bot.turn()
        posts = self.posts(fake)
        self.assertEqual(len(posts), 1)  # one answer, from the weekly thread
        self.assertNotIn(release_bot.candid_text(release_bot.REPLY_TEXT), posts[0])
        self.assertIn("1 in the weekly thread", note)

    def test_off_by_default(self) -> None:
        with mock.patch.object(release_bot, "THREAD", False):
            bot, fake, gh = self.bot(dt.datetime(2026, 12, 3, 4, 0, tzinfo=UTC))
            bot.turn()
        self.assertEqual(self.posts(fake), [])
        self.assertEqual(gh.paths, [])
        self.assertNotIn("listMessages", fake.methods())


if __name__ == "__main__":
    unittest.main()
