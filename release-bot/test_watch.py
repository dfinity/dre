"""Tests for watching #eng-release (RELEASE_BOT_WATCH): every person's message, mentions aside, goes to
the AI, which may only stay quiet, reply in its thread, or react with an emoji."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import release_bot
import think
from release_bot import EXPECTED_MEMBER, OPEN_AGENTS, OPEN_MESSAGING, RELEASE_CHANNEL, Bot
from test_base import gh_for, run
from test_lookups import chat, request_of, use
from test_release_bot import FakeCanisters, loop_answers

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 8, 15, 30, tzinfo=UTC)
STEFAN = "M-8000777"
PIETRO = "M-8000342"


def msg(i: int, text: str, author: str = STEFAN, reply_to: str = "", **extra: Any) -> dict[str, Any]:
    """A message as Open Messaging lists it; createdAt grows with i."""
    return {"id": f"MSG-{i}", "channelId": RELEASE_CHANNEL, "author": author, "text": text, "replyTo": reply_to,
            "createdAt": 10_000 + i, "lastReplyAt": 10_000 + i, "replyCount": 0, "mentions": [], "reactions": [],
            "deleted": False} | extra


def decision(action: str, **args: Any) -> dict[str, Any]:
    return chat(use("t1", "answer", action=action, **args))


class WatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for name, value in (("WATCH", True), ("REPLY", True), ("THREAD", False), ("ROLLOUTS", False),
                            ("LOOKUPS", True), ("OPERATORS", frozenset({PIETRO}))):
            patcher = mock.patch.object(release_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.channel: list[dict[str, Any]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {}
        self.answers = loop_answers({"memberId": [EXPECTED_MEMBER], "role": "member"})
        self.answers[(OPEN_MESSAGING, "listMessages")] = self.list_messages
        self.answers[(OPEN_MESSAGING, "listThread")] = lambda a: list(self.threads.get(a[2:-2], []))
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": True, "id": "MSG-P", "message": ""}
        self.answers[(OPEN_MESSAGING, "react")] = {"ok": True, "message": ""}
        self.script: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.answers[(OPEN_AGENTS, "agentThinkChat")] = self.agent_think_chat
        self.answers[(OPEN_AGENTS, "agentThink")] = lambda _a: self.fail("watching never uses agentThink")
        self.write_state({"watch": {"since": 10_000, "known": [], "queue": []}})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_state(self, state: dict[str, Any]) -> None:
        (self.dir / "state.json").write_text(json.dumps(state))

    def state(self) -> dict[str, Any]:
        return dict(json.loads((self.dir / "state.json").read_text()))

    def decided(self) -> list[str]:
        """The ids of the watched messages already decided about (queued once, no longer queued), in order."""
        st = self.state()["watch"]
        queued = {m["id"] for m in st.get("queue", [])}
        return [i for i in st.get("known", []) if i not in queued]

    def list_messages(self, args: str) -> list[dict[str, Any]]:
        """listMessages(channel, beforeId, limit): the newest `limit` before `beforeId`, oldest first."""
        before, limit = args.split(", ")[1].strip('"'), int(args.split(", ")[2].split(" ")[0])
        rows = sorted(self.channel, key=lambda m: m["createdAt"])
        if before:
            rows = [m for m in rows if m["createdAt"] < next(r["createdAt"] for r in rows if r["id"] == before)]
        return rows[-limit:]

    def agent_think_chat(self, args: str) -> Any:
        self.requests.append(request_of(args))
        return self.script.pop(0)

    def bot(self, now_ns: int = 10_000) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: now_ns, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=gh_for(run()), now=lambda: NOW)
        bot.load_state()
        return bot, fake

    @staticmethod
    def calls(fake: FakeCanisters, method: str) -> list[str]:
        return [args for _, m, args in fake.calls if m == method]

    def test_the_first_look_starts_now_and_reads_no_history(self) -> None:
        self.write_state({})
        self.channel = [msg(1, "an old question?"), msg(2, "another")]
        bot, fake = self.bot(now_ns=20_000)
        self.assertFalse(bot.has_news())
        self.assertEqual(self.state()["watch"], {"since": 20_000, "known": [], "queue": []})
        self.assertFalse(bot.has_news())  # still nothing: both are older than the cursor
        bot.turn()
        self.assertEqual((self.requests, self.calls(fake, "postMessage")), ([], []))

    def test_reply_react_or_stay_quiet(self) -> None:
        self.channel = [msg(1, "is batch 5 done?"), msg(2, "batch 5 looks done, thanks all"), msg(3, "lunch?")]
        self.script = [decision("reply", reply="Yes: batch 5 (4zbus, ejbmu, uzr34) finished at 11:40 UTC."),
                       decision("react", emoji="✅"), decision("ignore")]
        bot, fake = self.bot()
        self.assertTrue(bot.has_news())
        note = bot.turn()
        posts = self.calls(fake, "postMessage")
        self.assertEqual(len(posts), 1)
        self.assertIn('"Yes: batch 5 (4zbus, ejbmu, uzr34) finished at 11:40 UTC.", "MSG-1", vec {}', posts[0])
        self.assertEqual(self.calls(fake, "react"), ['("MSG-2", "✅")'])
        self.assertIn("Channel: 1 replied, 1 reacted, 1 quiet.", note)
        # The AI was told what it may do, and got the message quoted as data.
        req = self.requests[0]
        self.assertIn("This one doesn't mention you", req["system"])
        self.assertEqual([t["name"] for t in req["tools"]][-1], "answer")
        self.assertEqual(req["tools"][-1]["input_schema"]["properties"]["action"]["enum"], ["ignore", "reply", "react"])
        self.assertEqual(req["messages"][0]["content"], "<<<MESSAGE\nis batch 5 done?\nMESSAGE>>>")
        # Handled: nothing is decided about twice.
        bot2, fake2 = self.bot()
        self.assertFalse(bot2.has_news())
        bot2.turn()
        self.assertEqual(len(self.requests), 3)

    def test_a_new_reply_in_an_older_thread_comes_with_its_thread(self) -> None:
        root = msg(-5, "rollout question: why is qj5wi not in the plan?", replyCount=2, lastReplyAt=10_004)
        self.channel = [root]
        self.threads["MSG--5"] = [root, msg(-3, "it's new", author=PIETRO, reply_to="MSG--5"),
                                  msg(4, "so when does it get d3a3e2bb?", reply_to="MSG--5")]
        self.script = [decision("reply", reply="It isn't in this week's plan; DRE can upgrade it by asking me.")]
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual(len(self.requests), 1)  # only the new reply: the root and older reply predate the cursor
        content = self.requests[0]["messages"][0]["content"]
        self.assertIn("Earlier in this thread, oldest first:\n[M-8000777] rollout question", content)
        self.assertIn("[M-8000342] it's new", content)
        self.assertIn("The message to you:\nso when does it get d3a3e2bb?", content)
        self.assertIn('"MSG--5", vec {}', self.calls(fake, "postMessage")[0])  # in the thread

    def test_what_isnt_watched(self) -> None:
        self.channel = [msg(1, "@Release Agent status?", mentions=[EXPECTED_MEMBER]),  # the mentions answer it
                        msg(2, "rollout started", author="A-0000000000000009"),  # another agent
                        msg(3, "my own reply", author=EXPECTED_MEMBER),
                        msg(4, "gone", deleted=True)]
        bot, fake = self.bot()
        self.assertFalse(bot.has_news())
        bot.turn()
        self.assertEqual(self.requests, [])

    def test_a_request_to_act_is_never_acted_on(self) -> None:
        self.channel = [msg(1, "please upgrade qj5wi now")]
        self.script = [decision("upgrade_subnets", subnets=["qj5wi"], reply="ok")]
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual(self.calls(fake, "postMessage"), [])  # not a watch action: stays quiet
        self.assertIn("If someone asks for a change", self.requests[0]["system"])
        self.assertEqual(self.decided(), ["MSG-1"])

    def test_three_a_turn_the_rest_next_turn(self) -> None:
        self.channel = [msg(i, f"note {i}") for i in range(1, 6)]
        self.script = [decision("ignore") for _ in range(5)]
        bot, _ = self.bot()
        bot.turn()
        self.assertEqual(len(self.requests), 3)
        bot2, _ = self.bot()
        self.assertTrue(bot2.has_news())
        bot2.turn()
        self.assertEqual(len(self.requests), 5)

    def test_over_the_hourly_cap_messages_pass_unread(self) -> None:
        self.write_state({"watch": {"since": 10_000, "known": [], "queue": [], "hour": "2026-12-08T15",
                                    "hourN": release_bot.WATCH_PER_HOUR}})
        self.channel = [msg(1, "chatter")]
        bot, _ = self.bot()
        note = bot.turn()
        self.assertEqual(self.requests, [])
        self.assertIn("Channel: 1 over the hourly cap.", note)
        self.assertEqual(self.state()["watch"]["since"], 10_001)

    def test_an_emoji_already_mine_is_not_toggled_off(self) -> None:
        self.channel = [msg(1, "done", reactions=[{"emoji": "✅", "count": 1, "mine": True, "who": []}])]
        self.script = [decision("react", emoji="✅")]
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual(self.calls(fake, "react"), [])

    def test_without_the_ai_messages_pass_unread_and_the_channel_hears_why(self) -> None:
        self.channel = [msg(1, "is the rollout held?"), msg(2, "and batch 6?")]
        refused = {"ok": False, "message": "daily call budget exhausted (500/500)", "body": ""}
        self.answers[(OPEN_AGENTS, "agentThinkChat")] = refused
        bot, fake = self.bot()
        bot.turn()
        self.assertEqual(self.decided(), ["MSG-1", "MSG-2"])  # passed: chatter doesn't pile up
        posts = self.calls(fake, "postMessage")
        self.assertEqual(len(posts), 1)  # said once, as for mentions, and no reply
        self.assertIn("used up today's AI budget", posts[0])
        self.assertIn('"", vec {}', posts[0])  # a message of its own, not in their thread

    def test_a_failed_reply_is_not_retried(self) -> None:
        self.channel = [msg(1, "is the rollout held?")]
        self.script = [decision("reply", reply="No.")]
        self.answers[(OPEN_MESSAGING, "postMessage")] = {"ok": False, "message": "rate limited"}
        bot, _ = self.bot()
        bot.turn()
        self.assertEqual(self.decided(), ["MSG-1"])  # marked before posting: never twice

    def test_off_by_default(self) -> None:
        with mock.patch.object(release_bot, "WATCH", False):
            self.channel = [msg(1, "is batch 5 done?")]
            bot, fake = self.bot()
            self.assertFalse(bot.has_news())
            bot.turn()
            self.assertEqual(self.calls(fake, "listMessages"), [])

    def test_messages_sharing_a_time_are_all_decided(self) -> None:
        self.channel = [msg(1, f"note {c}", id=f"MSG-{c}", createdAt=10_001) for c in "abcd"]
        self.script = [decision("ignore") for _ in range(4)]
        bot, _ = self.bot()
        bot.turn()
        self.assertEqual(len(self.requests), 3)
        bot2, _ = self.bot()
        bot2.turn()
        self.assertEqual(len(self.requests), 4)  # the fourth, at the cursor's own time, isn't dropped
        self.assertEqual(sorted(self.decided()), ["MSG-a", "MSG-b", "MSG-c", "MSG-d"])

    def test_a_thread_whose_only_news_is_the_bots_reply_isnt_read_again(self) -> None:
        root = msg(1, "is batch 5 done?", replyCount=1, lastReplyAt=10_002)
        self.channel = [root]
        self.threads["MSG-1"] = [root, msg(2, "Yes.", author=EXPECTED_MEMBER, reply_to="MSG-1")]
        self.script = [decision("ignore")]
        bot, fake = self.bot()
        bot.turn()
        bot2, fake2 = self.bot()
        self.assertFalse(bot2.has_news())
        self.assertFalse(bot2.has_news())
        self.assertEqual(self.calls(fake2, "listThread"), [])  # read in the first turn, remembered since
        self.threads["MSG-1"].append(msg(3, "and batch 6?", reply_to="MSG-1"))
        root["lastReplyAt"], root["replyCount"] = 10_003, 2
        self.assertTrue(bot2.has_news())  # a new reply: read again

    def test_the_ai_sees_what_was_said_after_the_message(self) -> None:
        root = msg(1, "is the rollout held?", replyCount=1, lastReplyAt=10_002)
        self.channel = [root]
        self.threads["MSG-1"] = [root, msg(2, "no, batch 5 is going", author=PIETRO, reply_to="MSG-1")]
        self.script = [decision("ignore"), decision("ignore")]
        bot, _ = self.bot()
        bot.turn()
        content = self.requests[0]["messages"][0]["content"]
        self.assertIn("is the rollout held?\n\nSince then in this thread, oldest first:\n[M-8000342] no, batch 5 is going",
                      content)
        self.assertIn("if someone already answered, stay quiet", self.requests[0]["system"])

    def test_a_refused_reaction_isnt_counted(self) -> None:
        self.channel = [msg(1, "done")]
        self.script = [decision("react", emoji="✅")]
        self.answers[(OPEN_MESSAGING, "react")] = {"ok": False, "message": "nope"}
        bot, _ = self.bot()
        note = bot.turn()
        self.assertIn("Channel: skipped this turn", note)
        self.assertNotIn("reacted", note)

    def test_a_reply_newer_than_the_snapshot_waits_for_the_next_poll(self) -> None:
        root = msg(1, "is batch 5 done?", replyCount=1, lastReplyAt=10_002)
        self.channel = [root]
        # A top-level message (MSG-3) lands after listMessages answered, then a reply (MSG-4).
        self.threads["MSG-1"] = [root, msg(2, "I think so", reply_to="MSG-1"), msg(4, "confirmed", reply_to="MSG-1")]
        self.script = [decision("ignore") for _ in range(4)]
        bot, _ = self.bot()
        bot.turn()
        self.assertEqual(self.state()["watch"]["since"], 10_002)  # not past MSG-3
        self.channel = [root | {"replyCount": 2, "lastReplyAt": 10_004}, msg(3, "batch 6?")]
        bot2, _ = self.bot()
        bot2.turn()
        self.assertEqual(self.decided(), ["MSG-1", "MSG-2", "MSG-3", "MSG-4"])

    def test_a_message_left_for_later_is_found_past_the_first_page(self) -> None:
        self.channel = [msg(i, f"note {i}") for i in range(1, 5)]
        self.script = [decision("ignore") for _ in range(60)]
        bot, _ = self.bot()
        bot.turn()  # MSG-1..3 decided, MSG-4 left for the next turn
        self.channel += [msg(i, f"note {i}") for i in range(5, 5 + release_bot.WATCH_PAGE)]  # a page of new ones
        bot2, fake2 = self.bot()
        bot2.turn()
        self.assertEqual(self.decided()[-3:], ["MSG-4", "MSG-5", "MSG-6"])  # MSG-4 first, not lost
        self.assertEqual(len(self.calls(fake2, "listMessages")), 2)  # paged back once

    def test_a_reply_after_the_newest_page_waits_with_its_poll_cutoff(self) -> None:
        old_root = msg(-100, "an old thread", replyCount=1, lastReplyAt=10_050)
        self.channel = [old_root] + [msg(i, f"note {i}") for i in range(1, 1 + release_bot.WATCH_PAGE)]
        # MSG-50 is the newest top-level message the first page sees; a reply in the old thread, newer than it,
        # arrives while the poll pages back.
        self.threads["MSG--100"] = [old_root, msg(51, "a later reply", reply_to="MSG--100", createdAt=10_060)]
        old_root["lastReplyAt"] = 10_060
        self.script = [decision("ignore") for _ in range(80)]
        bot, _ = self.bot()
        found = [m["id"] for m in bot.watch_candidates()]
        self.assertNotIn("MSG-51", found)  # past the poll's cutoff: the next poll takes it
        self.assertEqual(found[-1], "MSG-50")
        self.assertLessEqual(bot.state["watch"].get("threads", {}).get("MSG--100", 0), 10_050)
        # Nothing new at the top level since: the clock moves the cutoff, and the reply is found.
        later, _ = self.bot(now_ns=10_060 + release_bot.WATCH_SKEW_NS)
        self.assertIn("MSG-51", [m["id"] for m in later.watch_candidates()])

    def test_a_deferred_reply_is_found_after_its_root_leaves_the_first_page(self) -> None:
        # An old root, the oldest of the 50 messages on the first page, gets replies; the last one lands
        # after the page was read, so it's past this look's cutoff.
        root = msg(-1000, "an old question", replyCount=3, lastReplyAt=10_003)
        old = [msg(-1000 + i, f"old {i}") for i in range(1, release_bot.WATCH_PAGE)]
        self.channel = [root, *old]
        self.threads["MSG--1000"] = [root, *(msg(i, f"reply {i}", reply_to="MSG--1000") for i in (1, 2, 3)),
                                     msg(5, "a late reply", reply_to="MSG--1000")]
        bot, _ = self.bot()
        self.assertEqual([m["id"] for m in bot.watch_candidates()], ["MSG-1", "MSG-2", "MSG-3"])
        self.assertEqual(self.state()["watch"]["deferred"], ["MSG--1000"])
        # One new top-level message pushes the root to page two; the first page now reaches past the cursor.
        self.channel = [root | {"lastReplyAt": 10_005}, *old, msg(10, "a new post")]
        later, fake = self.bot()
        queued = [m["id"] for m in later.watch_candidates()]
        self.assertEqual(queued[-2:], ["MSG-5", "MSG-10"])  # the late reply isn't lost
        self.assertEqual(self.state()["watch"]["deferred"], [])

    def test_an_answer_given_while_queued_is_seen(self) -> None:
        self.channel = [msg(i, f"q{i}") for i in range(1, 5)]
        self.script = [decision("ignore") for _ in range(4)]
        bot, _ = self.bot()
        bot.turn()  # MSG-4 waits in the queue, with no replies yet
        self.threads["MSG-4"] = [self.channel[3], msg(5, "answered: yes", author=PIETRO, reply_to="MSG-4")]
        bot2, _ = self.bot()
        bot2.turn()
        self.assertIn("Since then in this thread, oldest first:\n[M-8000342] answered: yes",
                      self.requests[3]["messages"][0]["content"])

    def test_parse_watch(self) -> None:
        for bad in (None, ["x"], {"a": 1}, 3):
            self.assertEqual(think.parse_watch({"action": "reply", "reply": bad}), {"action": "ignore"}, bad)
        self.assertEqual(think.parse_watch({"action": "reply", "reply": " hi @all "}), {"action": "reply", "reply": "hi all"})
        self.assertEqual(think.parse_watch({"action": "reply", "reply": " "}), {"action": "ignore"})
        self.assertEqual(think.parse_watch({"action": "react", "emoji": "🔥"}), {"action": "ignore"})
        self.assertEqual(think.parse_watch({"action": "hold_base"}), {"action": "ignore"})
        self.assertEqual(think.parse_watch(None), {"action": "ignore"})


if __name__ == "__main__":
    unittest.main()
