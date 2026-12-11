"""Tests for pinning subnets to a build of the week's release candidate (Bot.pin, Bot.pin_turn, reschedule.pin)."""

from __future__ import annotations

import json
import unittest

import release
import reschedule
import think
from release_bot import Bot
from test_base import INDEX, THU_REFS, WritingGitHub, gh_for, run
from test_release_bot import FakeCanisters
from test_reschedule import (CSYJ4, EQ6EN, NEW, OLD, PAE4O, QJ5WI, REV, RescheduleHarness, batch, parse_plan_yaml,
                             sub, this_week)
from test_rollouts import IO67A

FEAT = "7a4b215330c455badfad2721089dc71363babffa"
RC = OLD  # the week's release candidate: the rollout in progress is its base
LISTED = INDEX.replace("releases:\n", f"""releases:
  - rc_name: {RC}
    versions:
      - name: base
        version: {REV}
      - name: prefer-post-quantum
        version: {FEAT}
        changelog_base:
          GuestOS:
            rc_name: {RC}
            name: base
""", 1)
WEEK = {"week": "2026-12-03", "root": "MSG-Q", "rc": RC, "answered": []}


class WeekBuildsTest(unittest.TestCase):
    def test_names_and_commits_base_first(self) -> None:
        self.assertEqual(release.week_builds(LISTED, RC), [("base", REV), ("prefer-post-quantum", FEAT)])
        self.assertEqual(release.week_builds(LISTED, "rc--2026-12-10_10-40"), [])


class PlanPinTest(unittest.TestCase):
    def test_only_the_pinned_subnets_change_revision(self) -> None:
        left = reschedule.remaining(this_week())
        out, changes = reschedule.pin(left, {PAE4O: FEAT, EQ6EN: REV})
        self.assertEqual(out[7][1], [(PAE4O, FEAT), (CSYJ4, REV)])
        self.assertEqual(out[8][1][0], (EQ6EN, REV))  # already on it: no change
        self.assertEqual(changes, [(PAE4O, 7, REV, FEAT)])
        self.assertEqual(sorted(out), sorted(left))  # no batch moves or goes


class ParsePinTest(unittest.TestCase):
    def test_a_pin_needs_subnets_and_a_version(self) -> None:
        choice = {"action": "pin", "subnets": ["pae4o"], "version": "prefer-post-quantum"}
        self.assertEqual(think.parse_choice(choice), choice)
        upper = {"action": "pin", "subnets": ["pae4o"], "version": FEAT.upper()}
        self.assertEqual(think.parse_choice(upper)["version"], FEAT)
        for bad in ({"action": "pin", "subnets": ["pae4o"]}, {"action": "pin", "version": "base"},
                    {"action": "pin", "subnets": ["pae4o"], "version": "x y"}):
            self.assertEqual(think.parse_choice(bad)["action"], "none", bad)


class BotPinTest(RescheduleHarness):
    """Pins on Tuesday afternoon, with the week's rollout (of RC's base) in progress."""

    def gh(self) -> WritingGitHub:
        gh = gh_for(run(), index=LISTED, token="t")
        gh.responses[THU_REFS] = [{"ref": f"refs/heads/{RC}"}]
        return gh

    def bot(self) -> tuple[Bot, FakeCanisters]:
        fake = FakeCanisters(self.answers)
        bot = Bot(call=fake, sleep=lambda _s: None, now_ns=lambda: 1_000, log=lambda _m: None,
                  state_file=self.dir / "state.json", github=self.gh(), now=lambda: self.now,
                  opener=self.opener, airflow_open=self.airflow)
        bot.load_state()
        bot.rules_allow = lambda *_a: (True, "")  # type: ignore[method-assign]
        return bot, fake

    def ask_pin(self, version: str, *subnets: str) -> str:
        bot, _ = self.bot()
        text = bot.pin({"action": "pin", "subnets": list(subnets), "version": version},
                       {"id": "MSG-9", "replyTo": "MSG-1", "author": "M-8000342"}, dict(WEEK))
        bot.save_state()
        return text

    def test_a_pin_is_set_in_the_running_rollout_and_confirmed(self) -> None:
        text = self.ask_pin("prefer-post-quantum", "pae4o")
        self.assertIn(f"Noted: in the rollout of {RC}, pae4o gets prefer-post-quantum (7a4b2153); the other "
                      "subnets keep base.", text)
        self.assertNotIn(NEW, self.airflow.runs)  # set at the end of a turn, not in the answer
        bot, fake = self.bot()
        note = bot.turn()
        self.assertIn(f"Pins: started {NEW}.", note)
        plan = parse_plan_yaml(self.airflow.runs[NEW]["conf"]["plan"])
        self.assertEqual(plan["Wednesday"]["07:00"]["subnets"], [
            {"subnet": PAE4O, "git_revision": FEAT}, {"subnet": CSYJ4, "git_revision": REV}])
        self.assertIn("Applying the pins to the rollout", self.posts(fake)[0])
        self.assertIn('"MSG-1", vec {}', self.posts(fake)[0])  # in the request's thread
        self.assertEqual(self.state()["reschedule"]["phase"], "checking")
        # The new run's plan shows pae4o on the feature build: swapped in, and the pin is settled.
        view = this_week(NEW, dispatch_time="2026-12-08T15:00:30Z")
        left = this_week()["batches"]
        view["batches"] = {"7": batch("2026-12-09T07:00:00Z", sub(PAE4O, rev=FEAT), sub(CSYJ4)),
                           "8": left["8"], "14": left["14"], "30": left["30"]}
        self.rollouts = [this_week(), view]
        bot2, fake2 = self.bot()
        bot2.turn()
        self.assertEqual(self.airflow.runs[OLD]["state"], "failed")
        self.assertIn("Done: pinning pae4o to prefer-post-quantum (7a4b2153, batch 7).", self.posts(fake2)[0])
        self.rollouts = [view]
        self.airflow.runs[NEW]["state"] = "running"  # Airflow has started it
        bot3, fake3 = self.bot()
        bot3.turn()
        self.assertEqual(self.state()["pins"]["subnets"][PAE4O]["outcome"], "applied")
        self.assertEqual(self.posts(fake3), [])
        self.assertIn("pae4o to prefer-post-quantum (7a4b2153); applied", bot3.facts(dict(WEEK)))

    def test_a_pin_waits_for_the_rollout_of_its_release_candidate(self) -> None:
        self.rollouts = [this_week(conf={"git_revision": "b" * 40, "plan": "...", "simulate": False})]
        self.ask_pin("prefer-post-quantum", "pae4o")
        bot, fake = self.bot()
        self.assertIn(f"Pins: waiting for the rollout of {RC}.", bot.turn())
        self.assertNotIn(NEW, self.airflow.runs)
        self.assertEqual(self.posts(fake), [])

    def test_a_subnet_whose_batch_started_is_said_once_and_left(self) -> None:
        self.ask_pin("prefer-post-quantum", "io67a")
        bot, fake = self.bot()
        bot.turn()
        self.assertNotIn(NEW, self.airflow.runs)
        self.assertIn(f"I didn't pin {IO67A[:5]} to prefer-post-quantum (7a4b2153): its batch 1", self.posts(fake)[0])
        bot2, fake2 = self.bot()
        bot2.turn()
        self.assertEqual(self.posts(fake2), [])

    def test_a_subnet_not_in_the_plan_is_said(self) -> None:
        self.ask_pin("prefer-post-quantum", "qj5wi")
        bot, fake = self.bot()
        bot.turn()
        self.assertIn(f"I didn't pin {QJ5WI[:5]} to prefer-post-quantum (7a4b2153): it isn't in the plan",
                      self.posts(fake)[0])

    def test_only_a_build_of_the_weeks_release_candidate(self) -> None:
        text = self.ask_pin("enable-heap-limits", "pae4o")
        self.assertEqual(text, f"enable-heap-limits isn't one of {RC}'s builds in release-index.yaml "
                               "(base (d3a3e2bb), prefer-post-quantum (7a4b2153)).")
        self.assertNotIn("pins", self.state())

    def test_never_the_protected_subnets(self) -> None:
        text = self.ask_pin("prefer-post-quantum", "uzr34")
        self.assertIn("I don't move the signing subnet uzr34", text)
        self.assertNotIn("pins", self.state())

    def test_paused_rollout_waits_without_spending_a_try(self) -> None:
        self.ask_pin("prefer-post-quantum", "pae4o")
        self.airflow.paused = True
        bot, fake = self.bot()
        self.assertIn("Pins: waiting (The rollout is paused in Airflow", bot.turn())
        self.assertEqual(self.state()["pins"]["tries"], 0)
        self.assertEqual(self.posts(fake), [])

    def test_gives_up_after_the_runs_that_did_not_take(self) -> None:
        self.ask_pin("prefer-post-quantum", "pae4o")
        pins = self.state()["pins"]
        pins["tries"] = 2
        st = self.state()
        st["pins"] = pins
        (self.dir / "state.json").write_text(json.dumps(st))
        bot, fake = self.bot()
        self.assertIn("Pins: given up.", bot.turn())
        self.assertIn("after 2 tries, so I've stopped trying. DRE please set them in Airflow", self.posts(fake)[0])
        self.assertNotIn(NEW, self.airflow.runs)

    def test_a_run_airflow_no_longer_runs_is_not_used(self) -> None:
        # A cancelled replacement the dashboard still lists: its plan has the pin, but nothing is settled.
        self.ask_pin("prefer-post-quantum", "pae4o")
        view = this_week(NEW, dispatch_time="2026-12-08T15:00:30Z")
        view["batches"]["7"] = batch("2026-12-09T07:00:00Z", sub(PAE4O, rev=FEAT), sub(CSYJ4))
        self.rollouts = [view]
        self.airflow.runs[NEW] = {"state": "failed", "conf": {}}
        self.airflow.runs[OLD]["state"] = "failed"
        bot, fake = self.bot()
        self.assertIn(f"Pins: waiting for the rollout of {RC} to run in Airflow.", bot.turn())
        self.assertNotIn("outcome", self.state()["pins"]["subnets"][PAE4O])
        self.assertEqual(self.posts(fake), [])

    def test_two_running_rollouts_are_left_alone(self) -> None:
        self.ask_pin("prefer-post-quantum", "pae4o")
        self.rollouts = [this_week(), this_week(NEW, dispatch_time="2026-12-08T15:00:30Z")]
        self.airflow.runs[NEW] = {"state": "running", "conf": {}}
        bot, fake = self.bot()
        self.assertIn("Pins: waiting: 2 runs of the rollout", bot.turn())
        self.assertEqual(self.state()["pins"]["tries"], 0)
        self.assertEqual(self.posts(fake), [])

    def test_standing_instructions_are_checked_again_before_applying(self) -> None:
        self.ask_pin("prefer-post-quantum", "pae4o")
        bot, fake = self.bot()
        bot.rules_allow = lambda *_a: (False, "no rollout changes on Tuesdays")  # type: ignore[method-assign]
        self.assertIn("Pins: waiting: DRE's standing instructions don't allow it now (no rollout changes", bot.turn())
        self.assertNotIn(NEW, self.airflow.runs)
        self.assertEqual(self.state()["pins"]["tries"], 0)
        self.assertEqual(self.posts(fake), [])

    def test_each_thread_hears_how_its_pins_ended(self) -> None:
        self.ask_pin("prefer-post-quantum", "pae4o")
        bot, _ = self.bot()
        bot.pin({"action": "pin", "subnets": ["csyj4"], "version": "prefer-post-quantum"},
                {"id": "MSG-20", "replyTo": "MSG-12", "author": "M-8000343"}, dict(WEEK))
        bot.save_state()
        st = self.state()
        st["pins"]["tries"] = 2
        (self.dir / "state.json").write_text(json.dumps(st))
        bot2, fake = self.bot()
        self.assertIn("Pins: given up.", bot2.turn())
        posts = self.posts(fake)
        self.assertEqual(len(posts), 2)
        self.assertIn('"MSG-1", vec {}', posts[0])
        self.assertIn("pae4o to prefer-post-quantum", posts[0])
        self.assertIn('"MSG-12", vec {}', posts[1])
        self.assertIn("csyj4 to prefer-post-quantum", posts[1])
        self.assertIn("not applied: I gave up", bot2.facts(dict(WEEK)))

    def test_pins_stay_in_the_facts_when_a_later_cut_is_followed(self) -> None:
        self.ask_pin("prefer-post-quantum", "pae4o")
        bot, _ = self.bot()
        self.assertIn("pae4o to prefer-post-quantum (7a4b2153); not applied yet",
                      bot.facts({**WEEK, "rc": "rc--2026-12-03_00-00"}))


if __name__ == "__main__":
    unittest.main()
