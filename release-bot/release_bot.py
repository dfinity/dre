#!/usr/bin/env python3
"""Release Bot runner: connects the bot to Open SaaS and runs its loop.

A small stand-in for the Open Agents runner (scripts/agent-runner.mjs in the
private Open SaaS service repo). It talks to the live canisters through dfx,
as the bot's own dfx identity, and needs nothing but Python 3 and dfx.

Commands:
  setup   first start: create the bot's key, redeem its invite code, link it
          to Open Agents. Run it yourself: it asks for the invite code.
  status  who the bot is, its Open Agents spec, its Open Messaging access.
  run     the loop. It reads the bot's mentions in #eng-release and answers
          each one in its thread, runs the weekly feature-build thread
          (weekly.py) and this week's base release step (release.py). It
          never votes or submits proposals.

Chat messages are untrusted data: the loop never copies their text into the
journal, only message ids and counts. The one exception to "never acts on
their text" is a mention from an operator (RELEASE_BOT_OPERATORS, "*" for everyone): the AI
maps it to one of a few actions, and the code checks and does it (think.py).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import functools
import getpass
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, cast

import act
import airflow
import hook
import lookups
import notes
import release
import reschedule
import rollouts
import think
import weekly

OPEN_TEAM = "2hsws-5aaaa-aaaaz-qabhq-cai"
OPEN_AGENTS = "4cznn-4aaaa-aaaaz-qabrq-cai"
OPEN_MESSAGING = "465x4-laaaa-aaaaz-qabtq-cai"

# The agent Open Team registered for the release ("Release Agent").
EXPECTED_MEMBER = os.environ.get("RELEASE_BOT_MEMBER", "A-0236381470000002")
IDENTITY = os.environ.get("RELEASE_BOT_IDENTITY", "release-bot")
# The container image ships dfx at /usr/local/bin/dfx; locally it is on PATH.
DFX = os.environ.get("RELEASE_BOT_DFX", "dfx")
# The only channel the bot works in: Open Messaging #eng-release. Messages from
# anywhere else (its DMs, channels it is invited to later) are ignored.
RELEASE_CHANNEL = os.environ.get("RELEASE_BOT_CHANNEL", "CH-0465")
# Thread replies: on unless RELEASE_BOT_REPLY=0. Pausing the agent in Open
# Agents stops them too. The reply is fixed text until AI use is approved.
REPLY = os.environ.get("RELEASE_BOT_REPLY", "1") != "0"
MAX_REPLIES_PER_TURN = 5  # thread replies per turn, weekly answers and mentions together
# How far back to look for this week's question after losing the state:
# 40 pages of 50 messages.
QUESTION_SEARCH_PAGES = 40
# Earlier weekly threads whose mentions stay quiet: about two months' worth.
PAST_WEEKLY_ROOTS = 8
# The weekly feature-build thread (weekly.py): off unless RELEASE_BOT_THREAD=1,
# until the feature teams agree to its Thursday-to-Friday-afternoon window.
THREAD = os.environ.get("RELEASE_BOT_THREAD", "0") == "1"
REPLY_TEXT = (
    "Thanks for the mention. I'm the Release Agent, the bot that will run the weekly "
    "IC OS release thread here. I can't act on requests yet, so please ask DRE for now."
)
# This week's base release (release.py): off unless RELEASE_BOT_BASE=1. Once
# Release Testing passes on the release candidate, the bot adds it to
# release-index.yaml (with GITHUB_TOKEN) or says it's ready (without).
BASE = os.environ.get("RELEASE_BOT_BASE", "0") == "1"
# Release Testing is checked at most this often, to stay inside GitHub's rate limit.
BASE_CHECK_S = 600
# This week's release notes PRs (notes.py): off unless RELEASE_BOT_NOTES=1. From
# Friday at RELEASE_BOT_NOTES_HOUR_UTC until Sunday's rollout plan, the bot merges
# them once their checks pass, which makes the release controller submit the
# proposals. Needs GITHUB_TOKEN; DRE's hold and standing instructions apply.
NOTES = os.environ.get("RELEASE_BOT_NOTES", "0") == "1"
NOTES_HOUR_UTC = int(os.environ.get("RELEASE_BOT_NOTES_HOUR_UTC", "10"))
# The Open Team member ids of the people whose mentions the bot treats as
# instructions (think.py); "*" means every person. Everyone else gets the usual
# answers. Each instruction is journaled with who gave it.
OPERATORS = frozenset(m.strip() for m in os.environ.get("RELEASE_BOT_OPERATORS", "").split(",") if m.strip())
THINK_FAILED_TEXT = ("I couldn't work out that request just now (my AI budget may be used up). "
                     "Please try again later, or ask DRE.")
LIMIT_TEXT = ("I couldn't work that out within the lookups I may make for one message. Please ask "
              "something narrower, or ask DRE.")
BUDGET_SPENT_TEXT = ("I've used up today's AI budget, so I can't work out requests until it resets at "
                     "00:00 UTC. Please ask DRE meanwhile.")
# Said once per UTC day, as a message of its own in RELEASE_CHANNEL, when the AI can't answer.
AI_BUDGET_ALERT = ("Heads-up: I've used up today's AI budget in Open Agents ({detail}). Until it resets at "
                   "00:00 UTC I can't work out requests here, and automatic steps that DRE's standing "
                   "instructions must allow wait. Everything else carries on. DRE can raise the budget "
                   "in Open Agents.")
AI_DOWN_ALERT = ("Heads-up: my AI isn't answering right now ({detail}), so I can't work out requests here, "
                 "and automatic steps that DRE's standing instructions must allow wait. Everything else "
                 "carries on, and I'll keep trying. DRE can check the Release Agent in Open Agents.")
# Said in RELEASE_CHANNEL when part of the bot keeps failing (Bot.trouble), and when it works again.
ERROR_ALERT_AFTER = 2  # failures in a row: a single blip stays quiet
TROUBLE_WHAT = {
    "weekly": "the weekly release step (the thread, base and the release notes)",
    "rollouts": "my rollout watch (the rollout dashboard)",
    "turn": "my regular turn",
    "loop": "my check-in with Open Agents",
}
ERROR_ALERT = ("Heads-up: I'm hitting errors in {what}: {count} failures in a row since {since} UTC, the "
               "last one: {reason}. I keep retrying. DRE can look at my logs in dm1-dre1.")
RECOVERED_ALERT = "Back to normal: {what} is working again, after failing since {since} UTC."
BUDGET_RE = re.compile(r"daily (?:call|token) budget exhausted \([^)]*\)")
HTTP_RE = re.compile(r"provider returned HTTP (\d{3})")
# Read-only lookups before answering DRE (lookups.py): on unless RELEASE_BOT_LOOKUPS=0.
# Off, or while agentThinkChat refuses, the AI answers from the facts alone.
LOOKUPS = os.environ.get("RELEASE_BOT_LOOKUPS", "1") != "0"
# After agentThinkChat refuses (no route for it, say), answer from the facts this long.
CHAT_RETRY_S = 3600
# The rollout watch (rollouts.py): off unless RELEASE_BOT_ROLLOUTS=1. Says in RELEASE_CHANNEL
# when a rollout starts, is held by alerts, fails or finishes, from the rollout dashboard.
ROLLOUTS = os.environ.get("RELEASE_BOT_ROLLOUTS", "0") == "1"
ROLLOUT_CHECK_S = 60  # between looks at the dashboard while waiting for news
# Pausing the rollout (airflow.py, rollouts.pause_reason): off unless RELEASE_BOT_PAUSE=1, and only
# with the Airflow credentials file. Without either, the bot says the alert and that it can't pause.
PAUSE = os.environ.get("RELEASE_BOT_PAUSE", "0") == "1"
# Watching the channel (think.watch_system_prompt): off unless RELEASE_BOT_WATCH=1. Every person's
# message in RELEASE_CHANNEL that doesn't mention the bot, thread replies included, goes to the AI,
# which may only stay quiet, reply in its thread, or react with an emoji: never act.
WATCH = os.environ.get("RELEASE_BOT_WATCH", "0") == "1"
WATCH_PER_TURN = 3  # messages decided about in one turn; the rest wait for the next
WATCH_PER_HOUR = 20  # messages decided about in an hour (AI budget); beyond it they pass unread
WATCH_PAGE = 50  # top-level messages per page looked at, and their threads with new replies
WATCH_PAGES = 5  # pages back at most, to reach the cursor when more than a page came since
# Allowed difference between the bot's clock and the IC's, for the poll's cutoff (watch_candidates).
WATCH_SKEW_NS = 30 * 10**9
WATCH_SEEN = 500  # ids kept of the messages already queued
WATCH_QUEUE = 100  # messages queued at most; the oldest beyond it pass unread

# Changing the rollout in progress when an operator asks (reschedule.py): off unless
# RELEASE_BOT_RESCHEDULE=1, and only with the Airflow credentials file. The bot replaces the
# week's run with one whose plan has the change, and stops the old one once the new plan checks out.
RESCHEDULE = os.environ.get("RELEASE_BOT_RESCHEDULE", "0") == "1"
# Open tools for DRE's instructions (act.py): Airflow's API on the rollout DAGs, PRs in dfinity/dre and
# the dre CLI. Reads, dry runs and opening PRs happen at once; every other change waits until one of
# RELEASE_BOT_APPROVERS (Open Team member ids) mentions the bot with "approve A<n>".
ACT = os.environ.get("RELEASE_BOT_ACT", "0") == "1"
APPROVERS = frozenset(m.strip() for m in os.environ.get("RELEASE_BOT_APPROVERS", "").split(",") if m.strip())
# AI calls for one message with the open tools: reading, then changing, take more steps than lookups alone.
ACT_STEPS = 10
# Seconds of a turn the open tools may use, from agentBeginTurn: Open Agents' lease on a turn is 15 minutes,
# and the AI's calls, the replies and the journal need the rest. Past it, tools refuse and the AI answers.
ACT_TURN_BUDGET_S = 540
# Not while the next batch starts this soon: replacing the run takes a few minutes.
RESCHEDULE_CLEAR = dt.timedelta(minutes=15)
# A new run whose plan hasn't checked out after this long is cancelled; the old run goes on.
RESCHEDULE_TIMEOUT = dt.timedelta(minutes=20)
# Runs started to apply pinned versions (Bot.pin) that may fail to take before the bot gives up and asks DRE.
PIN_TRIES = 2
# How a pin ended (Bot.pin_turn), as said in status facts.
PIN_OUTCOMES = {
    "applied": "applied: the rollout's plan has it",
    "absent": "not applied: the subnet isn't in the rollout's plan",
    "started": "not applied: its batch had already started, so it stays on the version planned",
    "gave_up": "not applied: I gave up after the runs that didn't take; DRE has to set it in Airflow",
}
# Open Messaging's outgoing webhook as a wake-up call (hook.py): set when the
# hook's signing secret is mounted. Without it the bot only polls.
PAUSED = "paused"  # Bot.refusal while the agent is paused in Open Agents: not trouble
# Bot.refusal while another run still holds the turn's lease: a pod stopped mid-turn leaves one,
# and Open Agents expires it within 15 minutes. Not trouble either.
CLAIMED = "claimed"
HOOK_SECRET_FILE = os.environ.get("RELEASE_BOT_HOOK_SECRET_FILE", "")
HOOK_PORT = int(os.environ.get("RELEASE_BOT_HOOK_PORT", "8080"))
STATE_FILE = Path(
    os.environ.get("RELEASE_BOT_STATE", Path.home() / ".config/release-bot/state.json")
)

# Every method this runner may call. The tests check the loop stays inside it.
ALLOWED_METHODS = {
    (OPEN_TEAM, "myMember"),
    (OPEN_TEAM, "redeemInviteCode"),
    (OPEN_TEAM, "generateOnboardingCode"),
    (OPEN_AGENTS, "agentCheckIn"),
    (OPEN_AGENTS, "linkAgent"),
    (OPEN_AGENTS, "agentBeginTurn"),
    (OPEN_AGENTS, "agentHeartbeat"),
    (OPEN_AGENTS, "journalAppend"),
    (OPEN_AGENTS, "agentEndTurn"),
    (OPEN_MESSAGING, "myAccess"),
    (OPEN_MESSAGING, "listMentions"),
    # Read a thread before answering in it, and find the weekly question.
    (OPEN_MESSAGING, "listThread"),
    (OPEN_MESSAGING, "listMessages"),
    # Only ever called by Bot.post: a message in RELEASE_CHANNEL, pinging no one.
    (OPEN_MESSAGING, "postMessage"),
    # Only for a message in RELEASE_CHANNEL the bot watched, with an emoji from think.WATCH_EMOJI,
    # and never one it already reacted with (react toggles).
    (OPEN_MESSAGING, "react"),
    # One metered AI call per standing-instruction check, and per DRE instruction
    # when agentThinkChat isn't available (think.py).
    (OPEN_AGENTS, "agentThink"),
    # Metered AI calls for a DRE instruction, with read-only lookups as tools
    # (lookups.py): at most think.MAX_STEPS per message.
    (OPEN_AGENTS, "agentThinkChat"),
}

DEFAULT_INTERVAL_S = 3600
MIN_INTERVAL_S = 60
# Between turns the bot looks for news (read-only queries, no journal rows)
# every POLL_S seconds, and takes a turn early when someone is waiting for it.
# Queries cost no cycles and take well under a second: Open Messaging's own
# web app looks every 5 s too.
POLL_S = max(int(os.environ.get("RELEASE_BOT_POLL_S", "5")), 5)
# Early turns are at least this far apart, from any other turn.
MIN_TURN_GAP_S = 75
# Open Agents allows 120 journal writes an hour per agent. A turn takes two
# (the run and its row), three with the heartbeat of a scheduled turn. Early
# turns get what an hour of scheduled turns leaves.
JOURNAL_WRITES_PER_HOUR = 120
EARLY_TURN_WRITES = 2
SCHEDULED_TURN_WRITES = 3
NOT_LINKED_SLEEP_S = 300
# Open Messaging caps a listMentions page at 50.
MENTIONS_PAGE = 50
# After a failed iteration: 60s, 120s, 240s... capped at 15 minutes.
BACKOFF_BASE_S = 60
BACKOFF_MAX_S = 900


class CallError(Exception):
    """A failed or refused canister call.

    str(error) is the full detail, which may include dfx's stderr and so parts of
    a response: it goes to the runner's own log only. `safe` says which call
    failed and how, with no response data: it is what may go in the journal.
    """

    def __init__(self, message: str, safe: str | None = None) -> None:
        super().__init__(message)
        self.safe = safe if safe is not None else message
        self.sanitized = safe is not None  # `safe` was written by the code, not copied from a response


class ChatRefused(CallError):
    """agentThinkChat refused the call, or answered in a shape the bot can't read."""


class LimitReached(CallError):
    """The AI used every call one message may take (think.MAX_STEPS) without answering."""


def ai_trouble(exc: CallError) -> tuple[str, str]:
    """Why an AI call failed, for the channel: ("budget", Open Agents' words) or ("down", a fixed phrase).

    Only Open Agents' own refusals are quoted, never a provider's response.
    """
    detail = str(exc)
    spent = BUDGET_RE.search(detail)
    if spent:
        return "budget", spent.group(0)
    if "paused by operator" in detail:
        return "down", "the Release Agent is paused in Open Agents"
    if "no AI route configured" in detail:
        return "down", "Open Agents has no AI route for me"
    http = HTTP_RE.search(detail)
    if http:
        return "down", f"the AI provider answered HTTP {http.group(1)}"
    return "down", "the AI call failed"


def journal_reason(exc: Exception) -> str:
    """What the journal may say about a failure: never message text."""
    if isinstance(exc, CallError):
        return exc.safe[:200]
    return type(exc).__name__


def error_reason(exc: Exception) -> str:
    """What the channel may hear about a failure: which call failed and how, never response text."""
    if isinstance(exc, (weekly.GitHubError, rollouts.Unavailable)):
        return str(exc)[:200]  # written by the code: method, path without its query, status or error type
    if isinstance(exc, CallError):
        if exc.sanitized:
            return exc.safe[:200]
        # "<method> refused: <the canister's words>": the canister's words stay out.
        return str(exc).split(":", 1)[0][:80]
    return type(exc).__name__


def candid_text(value: str) -> str:
    """Quote a Python string as a Candid text literal."""
    out = ['"']
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u{%x}" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def parse_schedule(hint: str) -> int:
    """'every 60m' -> 3600. Unknown hints fall back to one hour."""
    m = re.fullmatch(r"\s*every\s+(\d+)\s*([smhd])\s*", hint or "", re.IGNORECASE)
    if not m:
        return DEFAULT_INTERVAL_S
    n = int(m.group(1))
    seconds = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2).lower()]
    return max(seconds, MIN_INTERVAL_S)


def to_int(value: Any) -> int:
    """dfx JSON may render big Candid ints as strings, sometimes with underscores."""
    return int(str(value).replace("_", ""))


def first(opt: list[Any]) -> Any:
    """Candid opt values arrive from dfx JSON as [] or [value]."""
    return opt[0] if opt else None


def is_person(author: str) -> bool:
    """Open Messaging authors: people are M-..., agents A-..., integrations svc:..."""
    return author.startswith("M-") and author != EXPECTED_MEMBER


def is_operator(author: str) -> bool:
    """May this author instruct the bot? People only, never agents or integrations."""
    return is_person(author) and ("*" in OPERATORS or author in OPERATORS)


def may_instruct(m: dict[str, Any]) -> bool:
    """Is message `m` an instruction: an operator's, or an approver's "approve A3" / "reject A3" (ACT),
    which goes to the approval handler even when its author isn't an operator."""
    author = str(m.get("author", ""))
    return is_operator(author) or (ACT and is_person(author) and author in APPROVERS
                                   and act.parse_approval(str(m.get("text", ""))) is not None)


def mentions_me(message: dict[str, Any]) -> bool:
    return EXPECTED_MEMBER in (message.get("mentions") or [])


def wants_answer(message: dict[str, Any]) -> bool:
    """A reply in the weekly thread is answered if it names a PR or mentions the bot.

    Other replies are people talking to each other: the bot reads them and stays quiet.
    """
    return bool(weekly.pr_numbers(str(message.get("text", "")))) or mentions_me(message)


class Dfx:
    """Calls canisters on mainnet as the bot's dfx identity."""

    def __init__(self, identity: str = IDENTITY):
        self.identity = identity

    def call(self, canister: str, method: str, args: str = "()", query: bool = False,
             secret: str | None = None) -> Any:
        if (canister, method) not in ALLOWED_METHODS:
            raise CallError(f"{method} is not on the allowed list", safe=f"{method} is not on the allowed list")
        cmd = [DFX, "canister", "--ic", "--identity", self.identity, "call"]
        if query:
            cmd.append("--query")
        env = dict(os.environ, DFX_WARNING="-mainnet_plaintext_identity")
        with tempfile.TemporaryDirectory() as tmp:
            # Arguments go through a private file, so codes never show up in `ps`.
            arg_file = Path(tmp) / "arg"
            arg_file.touch(mode=0o600)
            arg_file.write_text(args)
            cmd += ["--argument-file", str(arg_file), canister, method, "--output", "json"]
            proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)
        if proc.returncode != 0:
            err = proc.stderr.strip()
            if secret:
                # Redact the whole message first: truncating first could cut the
                # secret in half and leave the kept half unredacted.
                err = err.replace(secret, "<redacted>")
            raise CallError(f"{method} failed: {err[-600:]}",
                            safe=f"{method} failed (dfx exited {proc.returncode})")
        return json.loads(proc.stdout)


@dataclass
class Bot:
    call: Callable[..., Any]
    # None: wait on `wake` (the webhook cuts the wait short). Tests pass their own.
    sleep: Callable[[float], None] | None = None
    now_ns: Callable[[], int] = time.time_ns
    log: Callable[[str], None] = print
    state_file: Path = STATE_FILE
    state: dict[str, Any] = field(default_factory=dict)
    # The state as last written to disk: what a failed turn rolls back to.
    committed: dict[str, Any] = field(default_factory=dict)
    # Thread replies this turn may still send, shared by the weekly thread and mentions.
    replies_left: int = MAX_REPLIES_PER_TURN
    github: weekly.GitHub = field(default_factory=weekly.GitHub)
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    # Seconds for scheduling turns; only differences matter.
    clock: Callable[[], float] = time.monotonic
    # Set by the webhook listener (hook.py) when a signed delivery arrives.
    wake: threading.Event = field(default_factory=threading.Event)
    # Until when DRE's instructions are worked out without lookups (agentThinkChat refused).
    chat_off_until: dt.datetime | None = None
    # The NNS proposal list's opener (lookups.py); tests pass their own.
    opener: Callable[..., Any] = urllib.request.urlopen
    # AI calls made for the message being worked out (decide), against think.MAX_STEPS.
    chat_calls: int = 0
    # What the last turn's parts did (Bot.trouble's kinds): the failure, or None when it worked.
    # Counted once the turn is journaled, so its saves never commit an unjournaled turn.
    outcomes: dict[str, Exception | None] = field(default_factory=dict)
    # Why the last iteration took no turn: Open Agents' refusal, PAUSED, or None (it took one).
    refusal: CallError | str | None = None
    # When has_news last looked at the rollout dashboard (clock seconds).
    rollout_looked: float | None = None
    # How Airflow is reached (airflow.Airflow's open_); tests pass their own.
    airflow_open: Callable[..., Any] | None = None
    # The open tools' record for the message being worked out (ACT): what they did and queued.
    actor: act.Act | None = None
    # How the dre CLI is run (act.Act's run); tests pass their own.
    dre_run: Callable[..., Any] = act.run_group
    # When this turn began (clock seconds), for the open tools' share of it (ACT_TURN_BUDGET_S).
    turn_began: float | None = None
    # A stop (SIGTERM) that came while claiming or ending a turn, held until that call is done.
    stop_pending: bool = False
    shield: int = 0

    # ---- reads -----------------------------------------------------------
    def my_member(self) -> dict[str, Any] | None:
        return cast(dict[str, Any] | None, first(self.call(OPEN_TEAM, "myMember", query=True)))

    def check_in(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.call(OPEN_AGENTS, "agentCheckIn", query=True))

    def messaging_access(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.call(OPEN_MESSAGING, "myAccess", query=True))

    # ---- setup -----------------------------------------------------------
    def setup(self, ask_code: Callable[[], str]) -> bool:
        member = self.my_member()
        if member is None:
            code = ask_code().strip()
            if not code:
                self.log("No invite code given; nothing changed.")
                return False
            res = self.call(OPEN_TEAM, "redeemInviteCode", f"({candid_text(code)})", secret=code)
            if not res.get("ok"):
                self.log(f"Open Team refused the invite code: {res.get('message', '')}")
                return False
            member = self.my_member()
        if member is None:
            self.log("Open Team still does not know this key. Stopping.")
            return False
        if member.get("memberId") != EXPECTED_MEMBER or member.get("kind") != "agent":
            self.log(
                f"This key belongs to {member.get('memberId')} ({member.get('kind')}), "
                f"not the release agent {EXPECTED_MEMBER}. Stopping."
            )
            return False
        self.log(f"Open Team: this key is {member['memberId']} "
                 f"({member.get('firstName', '')} {member.get('lastName', '')}).")

        ci = self.check_in()
        if not ci.get("ok") and "not linked" in ci.get("message", ""):
            oc = self.call(OPEN_TEAM, "generateOnboardingCode")
            if not oc.get("ok"):
                self.log(f"Open Team would not make an onboarding code: {oc.get('message', '')}")
                return False
            code = oc["code"]
            res = self.call(OPEN_AGENTS, "linkAgent", f"({candid_text(code)})", secret=code)
            if not res.get("ok"):
                self.log(f"Open Agents refused the link: {res.get('message', '')}")
                return False
            ci = self.check_in()
        self.log(f"Open Agents: {'linked' if ci.get('ok') else ci.get('message', '')}.")
        return bool(ci.get("ok"))

    # ---- status ----------------------------------------------------------
    def status(self) -> None:
        member = self.my_member()
        if member:
            self.log(f"Open Team: {member['memberId']} ({member.get('kind', '')}).")
        else:
            self.log("Open Team: key not bound yet: run setup.")
        ci = self.check_in()
        if ci.get("ok"):
            spec = first(ci.get("spec", [])) or {}
            self.log(
                "Open Agents: linked, "
                f"{'paused' if spec.get('paused') else 'running'}, "
                f"{'probation (dry-run)' if ci.get('probation') else 'promoted'}, "
                f"approval gate {'on' if ci.get('requiresApproval') else 'off'}, "
                f"schedule '{spec.get('schedule', '')}', "
                f"budgets {spec.get('maxCallsPerDay', 0)} calls / {spec.get('maxTokensPerDay', 0)} tokens a day."
            )
        else:
            self.log(f"Open Agents: {ci.get('message', '')}")
        acc = self.messaging_access()
        if not first(acc.get("memberId", [])):
            self.log("Open Messaging: does not recognise this key yet.")
        elif not acc.get("role"):
            self.log("Open Messaging: recognised, but no role. It needs an approved member grant "
                     "for open-messaging in Open Team.")
        else:
            self.log(f"Open Messaging: role '{acc['role']}'.")

    # ---- the loop --------------------------------------------------------
    def load_state(self) -> None:
        try:
            self.state = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            self.state = {}
        except (OSError, ValueError) as exc:
            self.log(f"State file {self.state_file} unreadable ({type(exc).__name__}); starting from scratch.")
            self.state = {}
        self.committed = dict(self.state)

    def save_state(self) -> None:
        """Write the state atomically: an interrupted write leaves the last good file."""
        directory = self.state_file.parent
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{self.state_file.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.state, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.committed = dict(self.state)

    def mark_handled(self, mention: dict[str, Any]) -> None:
        """Move the cursor to this mention, remembering every id handled at its timestamp.

        Mentions can share a timestamp, so the timestamp alone can't say which of
        them are done: the ids at the cursor's timestamp are kept alongside it.
        """
        at = to_int(mention["createdAt"])
        if at != to_int(self.state.get("mentionsSinceNs", 0)) or "handledAtCursor" not in self.state:
            self.state["mentionsSinceNs"] = at
            self.state["handledAtCursor"] = []
        self.state["handledAtCursor"] = [*self.state["handledAtCursor"], mention.get("id", "?")]

    def reply(self, mention: dict[str, Any], text: Callable[[], str] | None = None) -> bool:
        """Answer one mention in its thread. Posts only to RELEASE_CHANNEL, pings no one.

        Write-ahead: before posting, the state records which mention is being
        answered and how many bot messages its thread already holds. If the
        runner dies after the post but before the state moves on, the next try
        finds one more bot message than recorded, returns False and posts
        nothing. Earlier replies in the same thread never count, so a second
        mention there still gets its own answer.
        """
        # Threads are one level deep: a reply goes to the thread's root.
        root = mention.get("replyTo") or mention["id"]
        thread = self.call(OPEN_MESSAGING, "listThread", f"({candid_text(root)})", query=True)
        if "mentionsSinceNs" not in self.committed:
            # No state at all (first start, or lost): don't re-answer the past.
            # A bot reply after the mention counts as its answer here.
            at = to_int(mention["createdAt"])
            if any(m.get("author") == EXPECTED_MEMBER and to_int(m.get("createdAt", 0)) > at
                   for m in thread):
                return False
        bot_messages = sum(1 for m in thread if m.get("author") == EXPECTED_MEMBER)
        inflight = self.state.get("inflight") or {}
        if inflight.get("id") == mention.get("id") and bot_messages > to_int(inflight.get("botMessages", 0)):
            return False
        self.state["inflight"] = {"id": mention.get("id"), "botMessages": bot_messages}
        self.save_state()
        self.replies_left -= 1  # counted before posting: attempts, not successes
        self.post(text() if text else REPLY_TEXT, reply_to=root)
        return True

    def post(self, text: str, reply_to: str = "") -> str:
        """Post in RELEASE_CHANNEL, mentioning no one. Returns the new message's id."""
        args = (f"({candid_text(RELEASE_CHANNEL)}, {candid_text(text)}, "
                f"{candid_text(reply_to)}, vec {{}}, \"\")")
        res = self.call(OPEN_MESSAGING, "postMessage", args)
        if not res.get("ok"):
            raise CallError(f"postMessage refused: {res.get('message', '')}", safe="postMessage refused")
        return str(res.get("id", ""))

    # ---- the weekly feature-build thread -----------------------------------
    def find_question(self, week: dt.date) -> dict[str, Any] | None:
        """The bot's question for `week` if it is already in the channel (lost state).

        Pages back until it reaches messages older than the week's window, so a
        busy channel can't hide the question and cause a second one. If it runs
        out of pages first, it raises rather than risk asking twice.
        """
        start = dt.datetime(week.year, week.month, week.day, tzinfo=dt.timezone.utc)
        lo, hi = int(start.timestamp()) * 10**9, int(weekly.closes_at(week).timestamp()) * 10**9
        before = ""
        for _ in range(QUESTION_SEARCH_PAGES):
            rows = self.call(OPEN_MESSAGING, "listMessages",
                             f"({candid_text(RELEASE_CHANNEL)}, {candid_text(before)}, 50 : nat)", query=True)
            if not rows:
                return None
            for m in rows:
                if (m.get("author") == EXPECTED_MEMBER and not m.get("replyTo")
                        and str(m.get("text", "")).startswith(weekly.QUESTION_PREFIX)
                        and lo <= to_int(m.get("createdAt", 0)) < hi):
                    return cast(dict[str, Any], m)
            oldest = min(rows, key=lambda m: to_int(m.get("createdAt", 0)))
            if to_int(oldest.get("createdAt", 0)) < lo:
                return None
            before = str(oldest["id"])
        raise CallError("could not page back far enough to find this week's question",
                        safe="weekly question search ran out of pages")

    def remember_root(self, w: dict[str, Any]) -> None:
        """Keep an earlier week's root, so mentions in its closed thread stay quiet."""
        if w.get("root"):
            roots = [r for r in self.state.get("weeklyRoots", []) if r != w["root"]]
            self.state["weeklyRoots"] = (roots + [w["root"]])[-PAST_WEEKLY_ROOTS:]

    def close_if_due(self, w: dict[str, Any], now: dt.datetime) -> str:
        """Close `w`'s thread once its window has passed. Idempotent."""
        if not w.get("root") or w.get("closed") or now < weekly.closes_at(dt.date.fromisoformat(w["week"])):
            return ""
        thread = self.call(OPEN_MESSAGING, "listThread", f"({candid_text(w['root'])})", query=True)
        # Posted just before a crash? Then it's already closed.
        if not any(m.get("author") == EXPECTED_MEMBER
                   and str(m.get("text", "")).startswith(weekly.CLOSING_PREFIX) for m in thread):
            # Counted before posting, like every thread reply: a post that times
            # out but was delivered still uses the budget.
            self.replies_left -= 1
            self.post(weekly.CLOSING_TEXT, reply_to=w["root"])
        w["closed"] = True
        self.state["weekly"] = dict(w)
        self.save_state()
        return f"closed the {w['week']} thread"

    def weekly_turn(self) -> str:
        """Ask, answer and close the weekly thread. Returns a journal fragment."""
        now = self.now()
        w: dict[str, Any] = dict(self.state.get("weekly") or {})
        parts: list[str] = []
        closed = self.close_if_due(w, now)  # an earlier week's thread, or this one's
        if closed:
            parts.append(closed)
        week = weekly.week_of(now)
        if week is not None and w.get("week") != week.isoformat():
            # Ownership first: finding its own question needs no GitHub, so a
            # GitHub outage can't leave this week's thread unclaimed.
            found = self.find_question(week)
            if found is not None:
                self.remember_root(w)
                w = {"week": week.isoformat(), "root": str(found["id"]),
                     "rc": weekly.rc_in_question(str(found.get("text", ""))) or "",
                     "answered": [], "closed": False}
                self.state["weekly"] = w
                self.save_state()
                parts.append(f"found the {week} thread")
            else:
                rc = self.github.rc_branch(week)
                if rc is None:
                    return "; ".join(parts + [f"no release candidate for {week} yet"])
                if self.now() >= weekly.closes_at(week):
                    # The lookups ran past the cutoff: don't ask with a passed deadline.
                    return "; ".join(parts + [f"too late to ask for {week}"])
                root = self.post(weekly.question_text(rc))
                parts.append(f"asked for feature builds ({root})")
                self.remember_root(w)
                w = {"week": week.isoformat(), "root": root, "rc": rc, "answered": [], "closed": False}
                self.state["weekly"] = w
                self.save_state()
        elif week is None:
            # Outside the request window. After a lost state, adopt the last
            # week's thread (never ask anew) so it gets closed and keeps its
            # mentions; with no thread found, remember that and stop looking.
            recent = weekly.last_thursday(now.date())
            if w.get("week") != recent.isoformat():
                found = self.find_question(recent)
                recent_root = str(found["id"]) if found is not None else ""
                self.remember_root(w)
                w = {"week": recent.isoformat(), "root": recent_root, "rc": "", "answered": [],
                     "closed": not recent_root}
                self.state["weekly"] = w
                self.save_state()
                if recent_root:
                    parts.append(f"found the {recent} thread")
                    closed = self.close_if_due(w, now)
                    if closed:
                        parts.append(closed)
        if week is not None and w.get("root") and not w.get("closed"):
            if not w.get("rc"):
                rc = self.github.rc_branch(week)
                if rc is None:
                    return "; ".join(parts + [f"release candidate for {week} not known yet"])
                w["rc"] = rc
                self.state["weekly"] = dict(w)
                self.save_state()
            answered = self.answer_thread(w)
            parts.append(f"answered {answered} reply(ies) in the {w['week']} thread")
        elif OPERATORS and (BASE or NOTES) and self.base_window_open(w):
            # Requests are closed, but base is still being worked on until Sunday:
            # DRE's instructions in the thread still count.
            answered = self.answer_thread(w, operators_only=True)
            if answered:
                parts.append(f"answered {answered} DRE instruction(s) in the {w['week']} thread")
        return "; ".join(parts)

    def answer_thread(self, w: dict[str, Any], operators_only: bool = False) -> int:
        """Answer the new replies in the weekly thread, oldest first. Returns how many.

        With `operators_only` (after requests close, while base is still being
        worked on) only DRE operators' instructions are answered; the rest wait.

        Each answer names the reply it answers (weekly.answer_ref), so the thread
        itself records which replies are answered: after a crash, a lost state or
        a deleted reply, the bot reads that instead of answering twice.
        """
        thread = self.call(OPEN_MESSAGING, "listThread", f"({candid_text(w['root'])})", query=True)
        replies = sorted((m for m in thread if m.get("replyTo") == w["root"] and not m.get("deleted")),
                         key=lambda m: (to_int(m.get("createdAt", 0)), str(m.get("id", ""))))
        people = [m for m in replies if is_person(m.get("author", ""))]
        answered_in_thread = weekly.answered_ids(
            str(m.get("text", "")) for m in thread if m.get("author") == EXPECTED_MEMBER)
        done = list(dict.fromkeys([*w.get("answered", []), *sorted(answered_in_thread)]))
        closes = weekly.closes_at(dt.date.fromisoformat(w["week"]))
        count = 0
        for m in (m for m in people if m.get("id") not in done):
            operator = may_instruct(m) and mentions_me(m)
            if operators_only and not operator:
                continue  # requests are closed: only DRE's instructions are taken
            if not wants_answer(m):
                done.append(str(m["id"]))  # people talking to each other: read, not answered
                continue
            if self.replies_left <= 0:
                break  # the turn's reply budget is spent: the rest wait
            # The reply's text is untrusted: only PR numbers are read from it.
            if operator:
                text = self.instruction(m, w)  # changes w as needed, saved before the answer
            else:
                text = weekly.answer_text(str(m.get("text", "")), w["rc"], self.github)
                if self.now() >= closes:
                    break  # GitHub can be slow: never answer a request after the cutoff
            self.replies_left -= 1  # counted before posting: attempts, not successes
            self.post(f"{text} {weekly.answer_ref(str(m['id']))}", reply_to=w["root"])
            done.append(str(m["id"]))
            w["answered"] = list(done)
            self.state["weekly"] = dict(w)
            self.save_state()
            count += 1
        if w.get("answered") != done:
            w["answered"] = list(done)
            self.state["weekly"] = dict(w)
            self.save_state()
        return count

    def fetch_mentions(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The mentions after the cursor: (the page as listed, the due ones, oldest first)."""
        since = to_int(self.state.get("mentionsSinceNs", 0))
        if "handledAtCursor" in self.state:
            # Re-query the cursor's own timestamp (listMentions returns only
            # createdAt > its argument): mentions there not yet handled stay due.
            done_at_cursor: set[str] | None = set(self.state["handledAtCursor"])
            query_since = max(since - 1, 0)
        else:
            # No ids saved with the cursor (a state from before they were):
            # everything at its timestamp counts as handled.
            done_at_cursor = None
            query_since = since
        rows = self.call(OPEN_MESSAGING, "listMentions",
                         f"({query_since} : int, {MENTIONS_PAGE} : nat)", query=True)

        def due(r: dict[str, Any]) -> bool:
            at = to_int(r.get("createdAt", 0))
            if at != since:
                return at > since
            return done_at_cursor is not None and r.get("id") not in done_at_cursor

        fresh = sorted((r for r in rows if due(r)),
                       key=lambda r: (to_int(r["createdAt"]), str(r.get("id", ""))))
        return rows, fresh

    def has_news(self) -> bool:
        """Is someone waiting for the bot? Read-only queries: no turn, no journal row.

        True for a person's mention in RELEASE_CHANNEL not handled yet, a reply
        in the open weekly thread that names a PR or mentions the bot, or a
        weekly thread whose closing time has passed.
        """
        if not REPLY:
            return False
        if not self.messaging_access().get("role"):
            return False  # no role: a turn couldn't read or answer anything either
        _, fresh = self.fetch_mentions()
        if any(r.get("channelId") == RELEASE_CHANNEL and is_person(r.get("author", "")) for r in fresh):
            return True
        if ROLLOUTS and (self.rollout_looked is None or self.clock() - self.rollout_looked >= ROLLOUT_CHECK_S):
            self.rollout_looked = self.clock()
            try:
                data = rollouts.fetch(self.opener)
                said, record = self.rollout_events(data)
                if said or self.pause_check(data):
                    return True  # something to say or do about a rollout: the turn does it and keeps the record
                if record != (self.state.get("rollouts") or {}):
                    # Nothing to say yet, but keep what was seen (when a hold began, a rollout's state),
                    # or a hold's 20 minutes would start again at every look.
                    self.state["rollouts"] = record
                    self.save_state()
            except (rollouts.Unavailable, lookups.LookupFailed):
                pass  # the next turn's own look counts it
        if WATCH and self.watch_candidates():
            return True  # someone wrote in the channel: the turn decides whether it needs the bot
        if RESCHEDULE and (self.state.get("reschedule") or {}).get("phase") == "checking":
            return True  # a rollout change to check on: early turns until it's done
        if not THREAD:
            return False
        w = self.state.get("weekly") or {}
        if (BASE and self.base_due(w)) or self.notes_due(w):
            return True  # time to look at Release Testing again, closed thread or not
        if not w.get("root") or not w.get("week"):
            return False
        if w.get("closed"):
            if not (OPERATORS and (BASE or NOTES) and self.base_window_open(w)):
                return False
        elif self.now() >= weekly.closes_at(dt.date.fromisoformat(w["week"])):
            return True  # time to close it
        thread = self.call(OPEN_MESSAGING, "listThread", f"({candid_text(w['root'])})", query=True)
        done = set(w.get("answered", [])) | weekly.answered_ids(
            str(m.get("text", "")) for m in thread if m.get("author") == EXPECTED_MEMBER)
        closed = bool(w.get("closed"))
        return any(m.get("replyTo") == w["root"] and not m.get("deleted")
                   and is_person(m.get("author", "")) and m.get("id") not in done
                   and (may_instruct(m) and mentions_me(m) if closed else wants_answer(m))
                   for m in thread)

    # ---- the base release (release.py) and DRE's instructions (think.py) ----
    def think(self, prompt: str) -> str:
        """One metered AI call through Open Agents. Returns the AI's text."""
        res = self.call(OPEN_AGENTS, "agentThink", f"({candid_text(prompt)})")
        if not res.get("ok"):
            raise CallError(f"agentThink refused: {res.get('message', '')}", safe="agentThink refused")
        return think.text_of(str(res.get("body", "")))

    def think_chat(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        """One metered AI call with tools (think.chat_request). Returns the response's content blocks."""
        res = self.call(OPEN_AGENTS, "agentThinkChat", f"({candid_text(json.dumps(request))})")
        if not res.get("ok"):
            raise ChatRefused(f"agentThinkChat refused: {res.get('message', '')}", safe="agentThinkChat refused")
        blocks = think.content_blocks(str(res.get("body", "")))
        if blocks is None:
            raise ChatRefused("agentThinkChat's answer isn't an Anthropic Messages response",
                              safe="agentThinkChat answered in an unknown shape")
        return blocks

    def ai_unavailable(self, exc: CallError) -> str:
        """Say in RELEASE_CHANNEL, as a message of its own, that the AI can't answer, and why.

        Once per UTC day for each kind of trouble (a spent budget, anything
        else), as Open Agents' budgets reset at 00:00 UTC. Returns the kind.
        """
        kind, detail = ai_trouble(exc)
        if not REPLY:
            return kind
        day = self.now().date().isoformat()
        said = dict(self.state.get("aiAlerts") or {})
        if said.get(kind) == day:
            return kind
        said[kind] = day
        self.state["aiAlerts"] = said
        self.save_state()  # recorded before it is said: at worst it's never said, never twice
        self.alert((AI_BUDGET_ALERT if kind == "budget" else AI_DOWN_ALERT).format(detail=detail))
        return kind

    def alert(self, text: str) -> None:
        """A message of its own in RELEASE_CHANNEL; a failure to post is logged, never raised."""
        try:
            self.post(text)
        except Exception as exc:  # the trouble may be Open Messaging itself
            self.log(f"Alert not posted: {journal_reason(exc)}")

    def trouble(self, kind: str, exc: Exception) -> None:
        """Count a failure of `kind` (TROUBLE_WHAT); the channel hears of it from ERROR_ALERT_AFTER in a row.

        Once a day per kind, saved before it is said. A blip that clears by
        itself stays quiet.
        """
        errors = dict(self.state.get("errors") or {})
        e = dict(errors.get(kind) or {"count": 0, "since": f"{self.now():%Y-%m-%d %H:%M}"})
        e["count"] = int(e.get("count", 0)) + 1
        day = self.now().date().isoformat()
        say = REPLY and e["count"] >= ERROR_ALERT_AFTER and e.get("said") != day
        if say:
            e["said"] = day
        errors[kind] = e
        self.state["errors"] = errors
        self.save_state()
        if say:
            self.alert(ERROR_ALERT.format(what=TROUBLE_WHAT[kind], count=e["count"], since=e["since"],
                                          reason=error_reason(exc)))

    def outcome(self, kind: str, exc: Exception | None = None) -> None:
        """Note how part `kind` did this turn; a failure stands over a later success."""
        if exc is not None or kind not in self.outcomes:
            self.outcomes[kind] = exc

    def count_outcomes(self, turn_failure: Exception | None) -> None:
        """Count the journaled turn's failures, and say recoveries (trouble, trouble_over)."""
        outcomes = {**self.outcomes, "turn": turn_failure}
        self.outcomes = {}
        for kind, exc in outcomes.items():
            if exc is not None:
                self.trouble(kind, exc)
            else:
                self.trouble_over(kind)

    def trouble_over(self, kind: str) -> None:
        """`kind` worked: forget its failures, and if the channel heard of them, say it works again."""
        errors = dict(self.state.get("errors") or {})
        e = errors.pop(kind, None)
        if e is None:
            return
        self.state["errors"] = errors
        self.save_state()
        if e.get("said") and REPLY:
            self.alert(RECOVERED_ALERT.format(what=TROUBLE_WHAT[kind], since=e.get("since", "?")))

    def decide(self, m: dict[str, Any], w: dict[str, Any], rules: list[str]) -> dict[str, Any]:
        """What the AI makes of a DRE operator's message: think.parse_choice's checked action.

        With lookups, the AI looks up what it needs first. If agentThinkChat
        refuses or the loop goes wrong, it answers in one agentThink call from
        the facts alone, if the message has a call left; a refusal also keeps
        lookups off for CHAT_RETRY_S, so a missing route doesn't cost a wasted
        call per message. Never more than think.MAX_STEPS calls a message.
        Raises CallError (LimitReached when the AI used them all without
        answering) if there's no answer.
        """
        text = think.with_thread(str(m.get("text", "")), self.earlier_in_thread(m))
        facts = self.facts(w)
        self.chat_calls = 0
        if LOOKUPS and (self.chat_off_until is None or self.now() >= self.chat_off_until):
            try:
                return self.decide_with_lookups(text, facts, rules, w, m)
            except LimitReached:
                raise
            except CallError as exc:
                self.log(f"Lookups unavailable, answering from the facts: {str(exc)[:300]}")
                if isinstance(exc, ChatRefused):
                    self.chat_off_until = self.now() + dt.timedelta(seconds=CHAT_RETRY_S)
                if self.chat_calls >= self.max_steps():
                    raise  # the message's last call failed: no further one
        return think.parse_instruction(self.think(think.instruction_prompt(text, facts, rules)))

    def earlier_in_thread(self, m: dict[str, Any]) -> list[tuple[str, str]]:
        """The thread's messages before `m`, oldest first, as (who, text): empty unless `m` is a reply.

        A mention like "check this" under someone's request means that request: the AI needs it.
        It's read as data, like the mention. A failed read only loses the context.
        """
        root = str(m.get("replyTo") or "")
        if not root:
            return []
        try:
            thread = self.call(OPEN_MESSAGING, "listThread", f"({candid_text(root)})", query=True)
        except CallError as exc:
            self.log(f"Thread not read for context: {str(exc)[:200]}")
            return []
        at = to_int(m.get("createdAt", 0))
        out = []
        for t in sorted((t for t in thread if isinstance(t, dict)), key=lambda t: to_int(t.get("createdAt", 0))):
            if t.get("id") == m.get("id") or t.get("deleted") or to_int(t.get("createdAt", 0)) >= at:
                continue
            author = str(t.get("author", "?"))
            out.append(("you (Release Agent)" if author == EXPECTED_MEMBER else author, str(t.get("text", ""))))
        return out

    def max_steps(self) -> int:
        """AI calls one instruction may take: more with the open tools (ACT)."""
        return ACT_STEPS if ACT else think.MAX_STEPS

    def decide_with_lookups(self, text: str, facts: str, rules: list[str], w: dict[str, Any],
                            m: dict[str, Any] | None = None) -> dict[str, Any]:
        """The AI's lookups-then-answer loop: at most max_steps() calls, the last one must answer.

        With ACT, the AI also has the open tools (act.py); what they did or queued for approval is
        kept in self.actor, for the answer (see instruction())."""
        look = lookups.Lookups(self.github, rc=str(w.get("rc") or ""), week=str(w.get("week") or ""),
                               opener=self.opener, now=self.now)
        if not ACT:
            return self.lookup_loop(look, think.system_prompt(facts, rules), text, think.ANSWER_TOOL,
                                    think.parse_choice, think.parse_text_answer)
        m = m or {}
        self.actor = act.Act(self.github, self.state, now=self.now, airflow_session=self.act_airflow,
                             run=self.dre_run, asked_by=str(m.get("author", "")), message=str(m.get("id", "")),
                             time_left=self.act_time_left)
        return self.lookup_loop(act.Toolbox(look, self.actor), think.system_prompt(facts, rules) + "\n\n" + act.PROMPT,
                                text, think.ANSWER_TOOL, think.parse_choice, think.parse_text_answer,
                                tools=[*lookups.TOOLS, *act.TOOLS], steps=ACT_STEPS,
                                out_of_time=lambda: self.act_time_left() <= 0)

    def act_time_left(self) -> float:
        """Seconds the open tools may still use in this turn (all of the budget outside a turn, in tests)."""
        if self.turn_began is None:
            return float(ACT_TURN_BUDGET_S)
        return ACT_TURN_BUDGET_S - (self.clock() - self.turn_began)

    def act_airflow(self) -> airflow.Airflow | None:
        """An Airflow session for the open tools, with the bot's login; None without one."""
        creds = airflow.read_credentials()
        return airflow.Airflow(*creds, open_=self.airflow_open) if creds else None

    # ---- watching the channel (RELEASE_BOT_WATCH) --------------------------------------------
    def watch_candidates(self) -> list[dict[str, Any]]:
        """The queue of people's messages in RELEASE_CHANNEL still to decide about, oldest first, after
        queueing what was posted since the last look: new top-level messages, and new replies in the
        threads of the messages looked at.

        Each look reads up to one cutoff: the newest page's latest createdAt/lastReplyAt, or the
        bot's clock before reading less the allowed skew, whichever is later. Anything posted up to
        it was on the pages read, or in their threads; anything newer waits for the next look.
        What's found is queued at once, with its id kept, so a message waiting for a later turn
        can't be lost however the pages move. A new reply in a thread whose root is older than the
        pages read isn't seen. Mentions of the bot are left to the mentions, the weekly thread to its
        own step. On the first look the cursor starts now: history isn't read.
        """
        st = dict(self.state.get("watch") or {})
        asked_at = self.now_ns()  # before the newest page is read: what's older than this is on it
        rows = [r for r in self.call(OPEN_MESSAGING, "listMessages",
                                     f"({candid_text(RELEASE_CHANNEL)}, \"\", {WATCH_PAGE} : nat)", query=True)
                if isinstance(r, dict)]
        if "since" not in st:
            self.state["watch"] = {"since": asked_at, "known": [], "queue": []}
            self.save_state()
            return []
        since, known = to_int(st["since"]), set(st.get("known") or [])
        queue = [m for m in st.get("queue") or [] if isinstance(m, dict)]
        cutoff = max([since, asked_at - WATCH_SKEW_NS]
                     + [max(to_int(r.get("createdAt", 0)), to_int(r.get("lastReplyAt", 0))) for r in rows])
        # Page back until the cursor is reached, when more than a page came since (bounded).
        page = rows
        for _ in range(WATCH_PAGES - 1):
            if len(page) < WATCH_PAGE or min(to_int(r.get("createdAt", 0)) for r in page) < since:
                break
            oldest = min(page, key=lambda r: to_int(r.get("createdAt", 0)))
            page = [r for r in self.call(OPEN_MESSAGING, "listMessages",
                                         f"({candid_text(RELEASE_CHANNEL)}, {candid_text(str(oldest['id']))}, "
                                         f"{WATCH_PAGE} : nat)", query=True) if isinstance(r, dict)]
            rows = rows + page
        weekly_roots: set[str] = set()
        if THREAD:
            weekly_roots = {r for r in [*self.state.get("weeklyRoots", []),
                                        (self.state.get("weekly") or {}).get("root")] if r}

        def wanted(m: dict[str, Any]) -> bool:
            return (since <= to_int(m.get("createdAt", 0)) <= cutoff and str(m.get("id")) not in known
                    and m.get("channelId", RELEASE_CHANNEL) == RELEASE_CHANNEL and not m.get("deleted")
                    and is_person(str(m.get("author", ""))) and not mentions_me(m)
                    and not ({str(m.get("id")), str(m.get("replyTo") or "")} & weekly_roots))

        found: dict[str, dict[str, Any]] = {str(r.get("id")): r for r in rows if wanted(r)}
        # Each thread's lastReplyAt (up to the cutoff) once its replies up to it are queued: not read again
        # until a newer reply, so a thread whose only news is the bot's own reply costs nothing.
        read = {k: to_int(v) for k, v in (st.get("threads") or {}).items()}
        now_read: dict[str, int] = {}
        # Threads with replies newer than a look's cutoff: read again directly at the next looks, even once
        # their root has left the pages read, until every reply up to the cutoff is queued.
        deferred = [str(d) for d in st.get("deferred") or []]

        def read_thread(rid: str, upto: int) -> int:
            """Queue the thread's wanted replies up to `upto`; return its latest reply's createdAt."""
            latest = 0
            for t in self.call(OPEN_MESSAGING, "listThread", f"({candid_text(rid)})", query=True):
                if isinstance(t, dict) and t.get("replyTo"):
                    latest = max(latest, to_int(t.get("createdAt", 0)))
                    if wanted(t) and to_int(t.get("createdAt", 0)) <= upto:
                        found[str(t.get("id"))] = t
            return latest

        on_pages = set()
        for r in rows:
            rid, last = str(r.get("id")), min(to_int(r.get("lastReplyAt", 0)), cutoff)
            on_pages.add(rid)
            if to_int(r.get("replyCount", 0)) == 0 or last < since or rid in weekly_roots:
                continue
            if read.get(rid, -1) >= last and rid not in deferred:
                now_read[rid] = read[rid]
                continue
            latest = read_thread(rid, last)
            now_read[rid] = last
            if latest > last:  # a reply posted after the snapshot: past the cutoff, for a later look
                deferred = [*[d for d in deferred if d != rid], rid]
            else:
                deferred = [d for d in deferred if d != rid]
        for rid in [d for d in deferred if d not in on_pages]:
            if read_thread(rid, cutoff) <= cutoff:
                deferred.remove(rid)  # every reply is now at or before the cutoff: all queued
        fresh = sorted(found.values(), key=lambda m: to_int(m.get("createdAt", 0)))
        keep = ("id", "channelId", "author", "text", "replyTo", "createdAt", "replyCount", "reactions", "mentions")
        queue += [{k: m.get(k) for k in keep} for m in fresh]
        new_st = {**st, "since": cutoff, "known": [*st.get("known", []), *(str(m.get("id")) for m in fresh)][-WATCH_SEEN:],
                  "queue": queue[-WATCH_QUEUE:], "threads": now_read, "deferred": deferred[-WATCH_PAGE:]}
        if new_st != st:
            self.state["watch"] = new_st
            self.save_state()
        return list(new_st["queue"])

    def watch_done(self, m: dict[str, Any]) -> None:
        """Take a watched message off the queue, before anything is said about it: never twice."""
        st = dict(self.state.get("watch") or {})
        st["queue"] = [q for q in st.get("queue") or [] if q.get("id") != m.get("id")]
        self.state["watch"] = st
        self.save_state()

    def watch_context(self, m: dict[str, Any]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """The rest of a watched message's thread, as (who, text): the messages before it, and those after
        (a colleague may have answered already), read now rather than when it was queued."""
        root = str(m.get("replyTo") or "")
        # Always read the thread as it is now: a queued message may have been answered since it was queued.
        try:
            thread = self.call(OPEN_MESSAGING, "listThread", f"({candid_text(root or str(m.get('id')))})", query=True)
        except CallError as exc:
            self.log(f"Thread not read for context: {str(exc)[:200]}")
            return [], []
        at = to_int(m.get("createdAt", 0))
        before: list[tuple[str, str]] = []
        after: list[tuple[str, str]] = []
        for t in sorted((t for t in thread if isinstance(t, dict)), key=lambda t: to_int(t.get("createdAt", 0))):
            if t.get("id") == m.get("id") or t.get("deleted"):
                continue
            author = str(t.get("author", "?"))
            row = ("you (Release Agent)" if author == EXPECTED_MEMBER else author, str(t.get("text", "")))
            (before if to_int(t.get("createdAt", 0)) < at else after).append(row)
        return before, after

    def watch_decide(self, m: dict[str, Any], w: dict[str, Any]) -> dict[str, Any]:
        """What the AI makes of a watched message: think.parse_watch's checked decision. Needs
        agentThinkChat (lookups); without it the bot stays quiet."""
        if not LOOKUPS or (self.chat_off_until is not None and self.now() < self.chat_off_until):
            return {"action": "ignore"}
        text = think.with_thread_around(str(m.get("text", "")), *self.watch_context(m))
        look = lookups.Lookups(self.github, rc=str(w.get("rc") or ""), week=str(w.get("week") or ""),
                               opener=self.opener, now=self.now)
        self.chat_calls = 0
        try:
            return self.lookup_loop(look, think.watch_system_prompt(self.facts(w)), text, think.WATCH_TOOL,
                                    think.parse_watch, lambda t: think.parse_watch(think.json_object(t)))
        except LimitReached:
            return {"action": "ignore"}
        except ChatRefused as exc:
            # No AI now (budget spent, no route): watched messages pass unread rather than pile up;
            # the channel hears why once a day (ai_unavailable), as for mentions.
            self.log(f"Watched message not decided: {str(exc)[:300]}")
            self.ai_unavailable(exc)
            self.chat_off_until = self.now() + dt.timedelta(seconds=CHAT_RETRY_S)
            return {"action": "ignore"}

    def watch_turn(self) -> str:
        """Read the channel's new messages and reply or react where the AI says it helps. Returns the note."""
        todo = self.watch_candidates()
        if not todo:
            return ""
        w = self.state.setdefault("weekly", {})
        hour = self.now().strftime("%Y-%m-%dT%H")
        counts = {"replied": 0, "reacted": 0, "quiet": 0, "over the hourly cap": 0}
        decided = 0
        for m in todo:
            if decided >= WATCH_PER_TURN or self.replies_left <= 0:
                break  # the rest wait for the next turn
            st = dict(self.state.get("watch") or {})
            used = to_int(st.get("hourN", 0)) if st.get("hour") == hour else 0
            if used >= WATCH_PER_HOUR:
                self.watch_done(m)  # passes unread: the AI budget isn't for chatter
                counts["over the hourly cap"] += 1
                continue
            st.update(hour=hour, hourN=used + 1)
            self.state["watch"] = st
            decided += 1
            try:
                d = self.watch_decide(m, w)
            except CallError as exc:
                self.log(f"Watched message not decided: {str(exc)[:300]}")
                self.ai_unavailable(exc)
                break  # the AI is failing: this one and the rest are tried again next turn
            self.watch_done(m)
            if d["action"] == "reply":
                self.replies_left -= 1  # counted before posting: attempts, not successes
                self.post(d["reply"], reply_to=str(m.get("replyTo") or m.get("id")))
                counts["replied"] += 1
            elif d["action"] == "react" and not any(r.get("emoji") == d["emoji"] and r.get("mine")
                                                    for r in m.get("reactions") or [] if isinstance(r, dict)):
                res = self.call(OPEN_MESSAGING, "react", f"({candid_text(str(m['id']))}, {candid_text(d['emoji'])})")
                if not isinstance(res, dict) or not res.get("ok"):
                    raise CallError(f"react refused: {(res or {}).get('message', '') if isinstance(res, dict) else res}",
                                    safe="react refused")
                counts["reacted"] += 1
            else:
                counts["quiet"] += 1
        return ", ".join(f"{n} {what}" for what, n in counts.items() if n) or "nothing decided yet"

    def lookup_loop(self, look: lookups.Lookups | act.Toolbox, system: str, text: str, answer_tool: dict[str, Any],
                    parse: Callable[[Any], dict[str, Any]], parse_text: Callable[[str], dict[str, Any]],
                    tools: list[dict[str, Any]] | None = None, steps: int = 0,
                    out_of_time: Callable[[], bool] | None = None) -> dict[str, Any]:
        """Lookups (or `tools`, run by `look`), then the `answer_tool`: at most `steps` AI calls, the last
        one must answer. `parse` checks the tool's input; `parse_text` reads an answer given as text instead."""
        steps = steps or think.MAX_STEPS
        messages: list[dict[str, Any]] = [{"role": "user", "content": think.quoted(text)}]
        for step in range(steps):
            # Out of time, this call is the last: the AI answers with what it has.
            final = step == steps - 1 or bool(out_of_time and out_of_time())
            self.chat_calls += 1  # counted before the call: a failed one may still be metered
            blocks = self.think_chat(think.chat_request(system, messages, tools or lookups.TOOLS, final, answer_tool))
            uses = [b for b in blocks if b.get("type") == "tool_use"]
            answer = next((u for u in uses if u.get("name") == answer_tool["name"]), None)
            if answer is not None:
                return parse(answer.get("input"))
            if not uses:
                # Text instead of a tool call: a JSON action, or plain prose kept as the reply.
                return parse_text(think.blocks_text(blocks))
            if final:
                break
            messages.append({"role": "assistant", "content": blocks})
            results = []
            for i, use in enumerate(uses):
                name = str(use.get("name", ""))
                if i < lookups.MAX_PER_STEP:
                    out, failed = look.run(name, use.get("input"))
                else:  # every request needs a result, but not every request is run
                    out, failed = f"Not looked up: at most {lookups.MAX_PER_STEP} lookups at a time.", True
                self.log(f"Lookup {weekly.plain(name, 40)}: {'failed' if failed else 'ok'}")
                results.append({"type": "tool_result", "tool_use_id": use.get("id"), "content": out,
                                **({"is_error": True} if failed else {})})
            messages.append({"role": "user", "content": results})
        raise LimitReached(f"no answer after {steps} AI calls", safe="the AI didn't answer")

    def base_window_open(self, w: dict[str, Any]) -> bool:
        """Base for the week's release candidate is worth adding until Sunday's rollout plan (18:00 UTC)."""
        if not (w.get("week") and w.get("rc") and w.get("root")):
            return False
        return not self.past_cutoff(w)

    def past_cutoff(self, w: dict[str, Any]) -> bool:
        """Has the week's Sunday 18:00 UTC cutoff passed? Time only: missing state isn't a passed cutoff."""
        if not w.get("week"):
            return False
        sunday = dt.date.fromisoformat(w["week"]) + dt.timedelta(days=3)
        return self.now() >= dt.datetime(sunday.year, sunday.month, sunday.day, 18, tzinfo=dt.timezone.utc)

    def base_due(self, w: dict[str, Any]) -> bool:
        """Is it time to look at Release Testing for this week's base again?"""
        if not self.base_window_open(w):
            return False
        b = w.get("base") or {}
        if b.get("listed") or b.get("held") or b.get("stopped"):
            return False
        if b.get("pr") and not b.get("prPaused"):
            return False  # on its way: the PR merges by itself
        checked = b.get("checkedAt")
        return not checked or (self.now() - dt.datetime.fromisoformat(checked)).total_seconds() >= BASE_CHECK_S

    def look_at_testing(self, w: dict[str, Any]) -> dict[str, Any]:
        """Read Release Testing for the week's RC into w["base"]. Reads only; returns the base state."""
        b: dict[str, Any] = dict(w.get("base") or {})
        cut = self.github.rc_branches(dt.date.fromisoformat(w["week"]))
        b["cut"] = sorted({c for c in cut if release.PLAIN_RC_RE.match(c)} | {w["rc"]})
        rc, t = release.week_testing(self.github, w["rc"], cut)
        if rc != w["rc"]:
            listed = release.listed_rc(self.github, b["cut"])
            if listed:
                # DRE already registered one of the day's release candidates: that's the one.
                b["listed"] = True
                rc = listed
            else:
                # Another release candidate cut that day is the one now (see
                # week_testing): feature-build requests and base follow it.
                b["switchedFrom"] = w["rc"]
            w["rc"] = rc
        b["checkedAt"] = self.now().isoformat()
        b["testing"] = {"state": t.state, "sha": t.sha, "run": t.run, "url": t.url}
        b["fresh"] = True  # not acted on yet
        w["base"] = b
        return b

    def base_turn(self, w: dict[str, Any]) -> str:
        """Add this week's base to release-index.yaml once Release Testing is green.

        Runs at the end of a turn, after every instruction in it. Looks at
        GitHub at most every BASE_CHECK_S (or when a status request just did)
        and acts only on a fresh look. Each thing it says in the thread (red,
        ready, held by an instruction, done, PR closed) it says once per run,
        commit or PR. Works on `w` in place and saves it.
        """
        if self.base_due(w):
            self.look_at_testing(w)
        b: dict[str, Any] = dict(w.get("base") or {})
        if not b.pop("fresh", False) or not self.base_window_open(w):
            return ""
        rc = w["rc"]
        t = b["testing"]

        def save() -> None:
            w["base"] = b
            self.state["weekly"] = w
            self.save_state()

        def say_once(key: str, value: str, text: str) -> None:
            if b.get(key) != value:
                b[key] = value
                save()  # recorded before it is said: at worst it's never said, never twice
                self.post(text, reply_to=w["root"])

        switched = b.pop("switchedFrom", "")
        if switched:
            say_once("saidRc", rc, f"A new release candidate, {rc}, was cut after {switched}, so I'm "
                     "following it now: I check feature-build requests against it, and base is "
                     "added once Release Testing passes on it.")
        if b.get("listed"):
            save()
            return f"{rc} is already in release-index.yaml"
        if b.get("held") or b.get("stopped"):
            save()
            return f"{rc} held"
        if t["state"] == "red":
            say_once("saidRed", t["run"], release.red_text(rc, release.Testing(**t)))
            save()
            return f"{rc} waiting, Release Testing red ({t['run']})"
        if t["state"] != "green":
            save()
            return f"{rc} waiting, Release Testing {t['state']}"
        listed = release.listed_rc(self.github, list(b.get("cut") or [rc]))
        if listed:
            b["listed"] = True
            save()
            return f"{listed} is already in release-index.yaml"
        w["base"] = b  # the rule check's facts must see this look, not the last one
        allowed, why = self.rules_allow(f"add base for {rc} ({t['sha'][:8]}) to release-index.yaml", w, b)
        if not allowed:
            say_once("saidBlocked", t["sha"], f"Release Testing passed on {rc}, but I'm holding base: {why} "
                     "(a standing instruction from DRE).")
            save()
            return f"{rc} held by a standing instruction"
        if not self.github.token:
            say_once("saidReady", t["sha"], release.ready_text(rc, t["sha"]))
            save()
            return f"{rc} ready, no GitHub token to open the PR"
        pr = release.open_base_pr(self.github, rc, t["sha"], t["url"], auto_merge=True)
        if pr.state == "listed":
            b["listed"] = True
            save()
            return f"{rc} is already in release-index.yaml"
        if pr.state == "merged":
            b["pr"] = pr.url
            save()
            return f"{pr.url} is merged"
        if pr.state == "closed":
            b["stopped"] = True
            say_once("saidClosed", pr.url, f"The base PR {pr.url} was closed without merging, so I'm "
                     f"leaving base for {rc} to DRE this week.")
            save()
            return f"{pr.url} was closed; base left to DRE"
        resumed = bool(b.pop("prPaused", False))
        b["pr"] = pr.url
        b["autoMerge"] = pr.auto_merge  # what facts may claim about it merging by itself
        save()  # before announcing: the PR is what must not be opened twice
        if not pr.auto_merge:
            say_once("saidNoAutoMerge", f"{pr.url}@{t['sha']}",
                     f"{pr.url} adds base for {rc} ({t['sha'][:8]}), but I couldn't turn on its "
                     "auto-merge: DRE please merge it.")
        elif resumed:
            say_once("saidResumed", f"{pr.url}@{t['sha']}",
                     f"Release Testing passed on {rc} ({t['sha'][:8]}): auto-merge is back on for {pr.url}.")
        else:
            say_once("saidOpened", pr.url, release.registered_text(rc, t["sha"], pr.url))
        return f"{pr.state} {pr.url}"

    def rollout_events(self, data: list[dict[str, Any]]) -> tuple[list[tuple[str, str]], dict[str, Any]]:
        """What to say about the rollouts now, and the record that goes with it (reads only)."""
        return rollouts.events(data, dict(self.state.get("rollouts") or {}), self.now())

    def pause_check(self, data: list[dict[str, Any]]) -> tuple[str, str, str] | None:
        """A reason to pause the rollout not acted on yet (rollouts.pause_reason). Reads only."""
        if not rollouts.upgraded(data, self.now()):
            return None  # no active rollout has upgraded anything: no alert to read
        look = lookups.Lookups(self.github, opener=self.opener, now=self.now)
        acted = {key for keys in self.acted_pauses().values() for key in keys}
        return rollouts.pause_reason(data, look.page_alerts(), self.now(), acted)

    def acted_pauses(self) -> dict[str, list[str]]:
        """The alerts already acted on, by rollout: {rollout name: ["pause:<rollout>:<subnet>:<alert>", …]}."""
        raw = self.state.get("pauses") or {}
        if isinstance(raw, list):  # the first release kept one list for every rollout
            grouped: dict[str, list[str]] = {}
            for key in raw:
                grouped.setdefault(rollouts.pause_key_rollout(str(key)), []).append(str(key))
            return grouped
        return {str(name): [str(k) for k in keys] for name, keys in raw.items() if isinstance(keys, list)}

    def pause_turn(self, data: list[dict[str, Any]]) -> str:
        """Pause the rollout for a new alert on an upgraded subnet, and say so; once per alert and subnet."""
        reason = self.pause_check(data)
        if reason is None:
            return ""
        key, why, link = reason
        # Every alert acted on is kept while its rollout is recent, however many: one forgotten
        # would be said again and could pause a rollout DRE resumed. Old rollouts' keys go.
        acted = self.acted_pauses()
        acted.setdefault(rollouts.pause_key_rollout(key), []).append(key)
        recent = {str(r.get("name")) for r in rollouts.recent(data, self.now())}
        self.state["pauses"] = {name: keys for name, keys in acted.items() if name in recent}
        self.save_state()  # recorded before it is acted on: never paused twice for one alert
        creds = airflow.read_credentials()
        if not PAUSE or creds is None:
            cant = "pausing is switched off" if not PAUSE else "I have no Airflow access yet"
            self.alert(f"{why} I can't pause the rollout myself ({cant}); DRE please take a look: {link}")
            return "alert said, not paused"
        dag_page = f"{airflow.BASE}/dags/{airflow.SUBNETS_DAG}/grid"
        try:
            af = airflow.Airflow(*creds, open_=self.airflow_open)
            if af.dag().get("is_paused"):
                self.alert(f"{why} The rollout is already paused in Airflow: {dag_page}")
                return "already paused"
            if af.pause():
                self.alert(f"{why} I paused the rollout: nothing new starts until DRE resumes it in Airflow "
                           f"({dag_page}). A proposal already submitted can still be adopted and executed.")
                return "paused"
            self.alert(f"{why} I tried to pause the rollout, but Airflow didn't confirm it. DRE please pause it: {dag_page}")
            return "pause not confirmed"
        except airflow.AirflowError as exc:
            self.log(f"Pause failed: {exc}")
            self.alert(f"{why} I tried to pause the rollout, but it failed ({exc}). DRE please pause it: {dag_page}")
            return "pause failed"

    def rollout_turn(self) -> str:
        """Say what changed in the rollouts, each thing once, as messages of their own in RELEASE_CHANNEL,
        and pause the rollout when a new alert fires on a subnet it upgraded."""
        data = rollouts.fetch(self.opener)
        said, record = self.rollout_events(data)
        self.state["rollouts"] = record
        self.save_state()  # recorded before it is said: at worst it's never said, never twice
        look = lookups.Lookups(self.github, opener=self.opener, now=self.now)
        for key, text in said:
            if key.startswith("held:"):
                try:  # which alerts hold it, by the rollout gate's own query
                    names = look.gate_alerts(key.split(":")[1])
                    text += f" Alerts holding it: {', '.join(names)}." if names else ""
                except (lookups.LookupFailed, ValueError) as exc:
                    self.log(f"Gate alerts not read: {exc}")
            self.alert(text)
        notes = [f"{len(said)} said"] if said else []
        try:
            paused = self.pause_turn(data)
        except lookups.LookupFailed as exc:  # the alerts couldn't be read: try again next turn
            self.log(f"Pause check failed: {exc}")
            paused = f"pause check skipped ({exc})"
        if paused:
            notes.append(paused)
        return "; ".join(notes)

    def notes_window_open(self, w: dict[str, Any]) -> bool:
        """From Friday at NOTES_HOUR_UTC until base's window closes (Sunday 18:00 UTC)."""
        if not self.base_window_open(w):
            return False
        friday = dt.date.fromisoformat(w["week"]) + dt.timedelta(days=1)
        return self.now() >= dt.datetime(friday.year, friday.month, friday.day, NOTES_HOUR_UTC,
                                         tzinfo=dt.timezone.utc)

    def notes_due(self, w: dict[str, Any]) -> bool:
        """Is it time to look at the notes PRs again? Reads the state only."""
        if not (NOTES and self.github.token and w.get("rc") and w.get("root") and self.notes_window_open(w)):
            return False
        b = w.get("base") or {}
        if b.get("held") or b.get("stopped"):
            return False
        checked = (w.get("notes") or {}).get("checkedAt")
        return not checked or (self.now() - dt.datetime.fromisoformat(checked)).total_seconds() >= BASE_CHECK_S

    def notes_turn(self, w: dict[str, Any]) -> str:
        """Merge this week's release notes PRs once their checks pass (notes.py).

        Looks at most every BASE_CHECK_S. Holds when DRE held the week's base,
        and asks DRE's standing instructions before each merge. Says each merge,
        and each PR it won't merge, once in the weekly thread. Works on `w` in
        place and saves it.
        """
        if not (NOTES and self.github.token and w.get("rc") and w.get("root") and self.notes_window_open(w)):
            return ""
        n: dict[str, Any] = dict(w.get("notes") or {})
        checked = n.get("checkedAt")
        if checked and (self.now() - dt.datetime.fromisoformat(checked)).total_seconds() < BASE_CHECK_S:
            return ""
        n["checkedAt"] = self.now().isoformat()
        said: dict[str, str] = dict(n.get("said") or {})
        rc = w["rc"]

        def save() -> None:
            n["said"] = said
            w["notes"] = n
            self.state["weekly"] = w
            self.save_state()

        def say_once(key: str, value: str, text: str) -> None:
            if said.get(key) != value:
                said[key] = value
                save()  # recorded before it is said: at worst it's never said, never twice
                self.post(text, reply_to=w["root"])

        b = w.get("base") or {}
        if b.get("held") or b.get("stopped"):
            save()
            return f"held by DRE for {rc}"
        index = release.read_index(self.github, "main")[0]
        # The RC DRE registered may be a later cut of the same day than the one
        # the question named, and the base step (which follows re-cuts) may be off.
        # Or DRE dropped Thursday's and registered a cut from later in the week.
        week = dt.date.fromisoformat(w["week"])
        cut = [c for c in self.github.rc_branches(week) if release.PLAIN_RC_RE.match(c)]
        rc = release.week_rc(index, week, cut, rc)
        if rc != w["rc"] and (release.rc_day(rc) or week) > week:
            # A later cut is the week's release now: the thread, the status and
            # the AI's lookups follow it from here on.
            old = w["rc"]
            w["rcSwitchedFrom"] = old
            w["rc"] = rc
            # The base record was about the old one; the new one is listed by definition.
            w["base"] = {"listed": True, "cut": [rc]}
            say_once("rc", rc, f"{old} isn't in release-index.yaml, and DRE registered {rc}, cut later "
                     "this week, so I'm following it now: its release notes PRs are the ones I merge.")
        versions = notes.week_versions(index, rc)
        if not versions:
            save()
            return f"{rc} isn't in release-index.yaml on main yet"
        wanted = notes.expected(versions)
        prs = [p for p in notes.open_notes_prs(self.github) if (p.version, p.os_kind) in wanted]
        done: list[str] = []
        waiting: list[str] = []
        for pr in prs:
            label = f"{pr.os_kind} {pr.version[:8]}"
            state = notes.readiness(self.github, pr)
            if state == "waiting":
                waiting.append(f"{label} (checks running)")
                continue
            if state != "ready":
                say_once(f"refused:{pr.number}", pr.head_sha, notes.refused_text(pr, state))
                waiting.append(f"{label} ({state})")
                continue
            # Each PR's decision is kept on its own: a "no" stands for the hour, but
            # a merge is final, so it never rides on a "yes" from an earlier look.
            checks: dict[str, Any] = dict(n.get("ruleChecks") or {})
            check: dict[str, Any] = dict(checks.get(str(pr.number)) or {})
            if (check.get("ruleCheck") or {}).get("allow"):
                check.pop("ruleCheck")
            allowed, why = self.rules_allow(
                f"merge the {pr.os_kind} release notes PR for {pr.version[:8]} ({pr.url}), "
                "which makes the release controller submit its proposal", {**w, "rc": rc}, check)
            checks[str(pr.number)] = check
            n["ruleChecks"] = checks
            if not self.notes_window_open(w):
                # The look took long enough to cross Sunday's cutoff: no proposal after it.
                waiting.append(f"{label} (Sunday's cutoff passed)")
                break
            if not allowed:
                say_once(f"held:{pr.number}", pr.head_sha,
                         f"The {pr.os_kind} release notes for {pr.version[:8]} ({pr.url}) are ready, but I'm "
                         f"not merging them: {why} (a standing instruction from DRE).")
                waiting.append(f"{label} (held by a standing instruction)")
                continue
            if not notes.merge(self.github, pr):
                waiting.append(f"{label} (GitHub refused the merge)")
                continue
            n["merged"] = [*(n.get("merged") or []), pr.url]
            save()  # before announcing: a merge is what must not be retried
            say_once(f"merged:{pr.number}", pr.head_sha, notes.merged_text(pr))
            done.append(f"merged {pr.url}")
        open_now = {(p.version, p.os_kind) for p in prs}
        merged_now = {(p.version, p.os_kind) for p in prs if p.url in (n.get("merged") or [])}
        missing = [f"{os_kind} {v[:8]}" for v, os_kind in wanted
                   if (v, os_kind) not in open_now and not notes.published(self.github, v, os_kind)]
        # The week's notes not merged yet (open PRs, and those with no PR yet), for next_steps.
        n["left"] = [f"{os_kind} {v[:8]}" for v, os_kind in wanted
                     if (v, os_kind) in open_now - merged_now] + missing
        save()
        parts = done + [f"waiting: {', '.join(waiting)}"] * bool(waiting)
        parts += [f"no notes PR yet for {', '.join(missing)}"] * bool(missing)
        return "; ".join(parts) or f"all notes for {rc} merged"

    def rules_allow(self, step: str, w: dict[str, Any], b: dict[str, Any]) -> tuple[bool, str]:
        """Do DRE's standing instructions allow `step` now? Fails closed.

        Asks the AI at most hourly per question. With the AI switched off
        (no operators) or failing, standing instructions can't be checked:
        the answer is no, and it is kept for the hour like any other.
        """
        rules = list(self.state.get("rules") or [])
        if not rules:
            return True, ""
        key = f"{step}|{'|'.join(rules)}"
        last = b.get("ruleCheck") or {}
        if last.get("key") == key and (self.now() - dt.datetime.fromisoformat(last["at"])).total_seconds() < 3600:
            return bool(last.get("allow")), str(last.get("why", ""))
        if not OPERATORS:
            allow, why = False, "DRE's standing instructions can't be checked while AI use is switched off"
        else:
            try:
                allow, why = think.parse_decision(self.think(think.decision_prompt(step, self.facts(w), rules)))
            except CallError as exc:
                self.log(f"Standing instructions not checked: {str(exc)[:300]}")
                allow, why = False, "I couldn't check DRE's standing instructions just now (AI unavailable)"
                self.ai_unavailable(exc)
        b["ruleCheck"] = {"key": key, "at": self.now().isoformat(), "allow": allow, "why": why}
        return allow, why

    def facts(self, w: dict[str, Any]) -> str:
        """What the bot knows about this week's release, from its own checks. For the AI and for status."""
        # The time, so standing instructions like "not after 11:00 UTC" can be judged.
        now = f"Now: {self.now():%A %Y-%m-%d %H:%M} UTC."
        if not w.get("week"):
            return f"{now}\nThere's no weekly release thread yet."
        b = w.get("base") or {}
        t = b.get("testing") or {}
        lines = [now, f"Week of Thursday {w['week']}. Release candidate: {w.get('rc') or 'not cut yet'}."]
        if t:
            lines.append(f"Release Testing: {t['state']} on {str(t['sha'])[:8]} ({t['url']}), "
                         f"checked {b.get('checkedAt', '')[:16]} UTC.")
        else:
            lines.append("Release Testing: not checked yet.")
        if b.get("pr") and b.get("prMerged"):
            lines.append(f"Base: in release-index.yaml ({b['pr']}, merged).")
        elif b.get("pr"):
            lines.append(f"Base: PR opened, {b['pr']}, not merged yet; {self.base_pr_merging(b)}.")
        elif b.get("listed"):
            lines.append("Base: already in release-index.yaml.")
        elif b.get("held"):
            lines.append("Base: held by DRE until they say to resume.")
        elif not w.get("rc"):
            lines.append("Base: waits for this week's release candidate.")
        elif self.past_cutoff(w):
            lines.append("Base: not in release-index.yaml, and Sunday's 18:00 UTC cutoff has passed.")
        elif self.auto_base():
            lines.append("Base: added to release-index.yaml automatically once Release Testing is green.")
        else:
            lines.append(f"Base: not in release-index.yaml yet; DRE adds it once Release Testing is green "
                         f"({self.why_no_auto_base()}).")
        merged_notes = (w.get("notes") or {}).get("merged") or []
        if NOTES:
            if not self.github.token:
                notes_line = "Release notes PRs: DRE merges them (I have no GitHub token to merge them)"
            elif not self.past_cutoff(w):
                notes_line = (f"Release notes PRs: merged automatically from Friday {NOTES_HOUR_UTC:02d}:00 UTC "
                              "once their checks pass, which submits the proposals")
            else:
                notes_line = ("Release notes PRs: no longer merged automatically (Sunday's 18:00 UTC cutoff "
                              "has passed); DRE merges any still open")
            left = (w.get("notes") or {}).get("left")
            if left == []:  # by me or by DRE
                notes_line += "; all of this week's are merged"
                notes_line += f" ({', '.join(merged_notes)} by me)" if merged_notes else ""
            else:
                notes_line += f"; merged so far: {', '.join(merged_notes)}" if merged_notes else ""
                notes_line += f"; not merged yet: {', '.join(left)}" if left else ""
            lines.append(notes_line + ".")
        lines.append(f"Feature-build requests: {'closed' if w.get('closed') else 'open until Friday'} "
                     f"({weekly.CLOSE_HOUR_UTC:02d}:00 UTC).")
        lines.append(f"Automatic base step: {'on' if BASE else 'off'}; "
                     f"GitHub token to open PRs: {'yes' if self.github.token else 'no'}.")
        pins = self.state.get("pins") or {}
        this_week = pins.get("week") == w.get("week") or pins.get("rc") == w.get("rc")
        for sid, p in sorted((pins.get("subnets") or {}).items() if this_week else []):
            lines.append(f"Pinned for the rollout of {pins.get('rc')}: {sid[:5]} to {p.get('name')} "
                         f"({str(p.get('version'))[:8]}); {PIN_OUTCOMES.get(p.get('outcome', ''), 'not applied yet')}.")
        lines.append(f"Next: {self.next_steps(w)}")
        return "\n".join(lines)

    def next_steps(self, w: dict[str, Any]) -> str:
        """What happens next this week, and who does it. From the bot's state only (no calls)."""
        b = w.get("base") or {}
        t = b.get("testing") or {}
        rc = w.get("rc") or ""
        merged_notes = (w.get("notes") or {}).get("merged") or []
        if NOTES and self.github.token and not self.past_cutoff(w):
            proposals = (f"from Friday {NOTES_HOUR_UTC:02d}:00 UTC I merge them once their checks pass, "
                         "which makes the release controller submit the proposals")
        elif NOTES and self.github.token:
            # notes_turn merges nothing after Sunday's cutoff.
            proposals = ("DRE merges them (Sunday's 18:00 UTC cutoff for my merges has passed), which makes "
                         "the release controller submit the proposals")
        else:
            proposals = "DRE merges them, which makes the release controller submit the proposals"
        after = ("then trusted neurons vote on the proposals, and on Sunday at 18:00 UTC the rollout plan "
                 "is computed from release-index.yaml")
        if not rc:
            return "wait for this week's release candidate to be cut, then for Release Testing on it."
        if b.get("held") or b.get("stopped"):
            return "nothing from me until DRE says to resume: the week's base and release notes are on hold."
        if b.get("listed") or b.get("prMerged"):
            left = (w.get("notes") or {}).get("left")
            if left == []:
                # Every note the week needs is merged, by me or by DRE: only the proposals and the vote are left.
                mine = f" ({', '.join(merged_notes)} by me)" if merged_notes else ""
                return (f"all of this week's release notes are merged{mine}, and each merge makes the "
                        f"release controller submit that version's proposal; {after}.")
            if merged_notes:
                # Some merged, not necessarily all: the rest still follow the usual path.
                rest = f"the rest ({', '.join(left)})" if left else "this week's other notes PRs"
                return (f"the release controller submits the proposals for the notes merged so far "
                        f"({', '.join(merged_notes)}); for {rest}, {proposals}; {after}.")
            return ("the release controller drafts the release notes and opens a PR for each "
                    f"(GuestOS for every version, HostOS for base); {proposals}; {after}.")
        if b.get("pr"):
            return (f"the base PR {b['pr']} has to merge ({self.base_pr_merging(b)}); then the release "
                    f"controller opens the release notes PRs, and {proposals}; {after}.")
        if self.past_cutoff(w):
            return (f"nothing from me on base: Sunday's 18:00 UTC cutoff passed without base for {rc} in "
                    "release-index.yaml, so whether it still goes in is DRE's call.")
        if self.auto_base():
            adds = "I add base to release-index.yaml"
        else:
            adds = f"DRE adds base to release-index.yaml ({self.why_no_auto_base()})"
        if t.get("state") == "green":
            when = " at my next check" if self.auto_base() else ""
            return f"Release Testing is green on {rc}: {adds}{when}; then the release notes and proposals."
        return f"wait for Release Testing to pass on {rc}; then {adds}; then the release notes and proposals."

    def auto_base(self) -> bool:
        """Does the bot add base itself (step on, and a token to open the PR)?"""
        return BASE and bool(self.github.token)

    def why_no_auto_base(self) -> str:
        if not BASE:
            return "my automatic base step is switched off"
        return "I have no GitHub token to open the PR"

    @staticmethod
    def base_pr_merging(b: dict[str, Any]) -> str:
        """What's known about the open base PR merging, never more."""
        if b.get("prPaused"):
            return "its auto-merge is off while DRE holds base"
        if b.get("autoMerge") is True:
            return "GitHub's auto-merge is on, so it merges by itself once CI passes"
        if b.get("autoMerge") is False:
            return "I couldn't turn its auto-merge on, so DRE has to merge it"
        return "merge not confirmed yet"

    def instruction(self, m: dict[str, Any], w: dict[str, Any]) -> str:
        """Act on a DRE operator's message. Returns the answer. Changes `w` and the rules in place.

        The AI picks the action; this code checks and does it. The effect and
        the answer are saved, keyed by the message id, before the answer goes
        out: after a crash the same answer is posted and nothing is applied
        twice. A failed AI call gets an answer saying so, not a retry.
        """
        done: dict[str, str] = dict(self.state.get("instructions") or {})
        mid = str(m.get("id", ""))
        if mid in done:
            return done[mid]
        self.actor = None
        text = self.apply_instruction(m, w)
        text = self.with_act_notes(text, m)
        done[mid] = text
        self.state["instructions"] = dict(list(done.items())[-50:])
        self.state["weekly"] = w
        self.save_state()
        return text

    def refresh_base_pr(self, w: dict[str, Any]) -> None:
        """Note whether the base PR has merged, so facts and the AI see it. One read; failures are ignored."""
        b = dict(w.get("base") or {})
        if not b.get("pr") or b.get("prMerged") or not self.github.token:
            return
        try:
            merged = release.pr_merged(self.github, b["pr"])
        except weekly.GitHubError as exc:
            self.log(f"Base PR not checked: {str(exc)[:200]}")
            return
        if merged:
            b["prMerged"] = True
            w["base"] = b

    def with_act_notes(self, text: str, m: dict[str, Any]) -> str:
        """The answer, with what the open tools did for the message (PRs opened) and what waits for an
        approver, said by the code whatever the AI wrote; each queued change journaled with who asked."""
        actor, self.actor = self.actor, None
        if actor is None:
            return text
        opened = [u for u in actor.opened if u not in text]
        queued = actor.queued_text()
        who = m.get("author", "?")
        self.state["unjournaled"] = [*(self.state.get("unjournaled") or []),
                                     *(f"{who} opened {u.rsplit('/', 1)[-1]}" for u in actor.opened),
                                     *(f"{who} queued {pid}" for pid in actor.queued)]
        extra = ([f"Opened {', '.join(opened)}."] if opened else []) + ([queued] if queued else [])
        return "\n\n".join([text, *extra]) if extra else text

    def approval(self, m: dict[str, Any], verb: str, pid: str) -> str:
        """An approver's "approve A3" or "reject A3": no AI involved. The approval is saved before
        the change runs, so a crash in between never runs it twice (it's left for DRE to check)."""
        who = str(m.get("author", "?"))
        actor = act.Act(self.github, self.state, now=self.now, airflow_session=self.act_airflow, run=self.dre_run,
                        asked_by=who, message=str(m.get("id", "")), time_left=self.act_time_left)
        answer = actor.decide(verb, pid, who, APPROVERS)
        if answer:
            if answer.startswith("Rejected"):
                self.state["unjournaled"] = [*(self.state.get("unjournaled") or []), f"{who} rejected {pid}"]
            return answer
        self.state["unjournaled"] = [*(self.state.get("unjournaled") or []), f"{who} approved {pid}"]
        self.save_state()
        return actor.execute(pid)

    def apply_instruction(self, m: dict[str, Any], w: dict[str, Any]) -> str:
        if ACT:
            asked = act.parse_approval(str(m.get("text", "")))
            if asked:
                return self.approval(m, *asked)
        rules = list(self.state.get("rules") or [])
        self.refresh_base_pr(w)
        # Fresh facts before the AI words its answer. Reads only: anything the look
        # leads to (base, a re-cut announcement) happens after every instruction.
        pre = w.get("base") or {}
        if BASE and self.base_window_open(w) and not (pre.get("pr") or pre.get("listed")):
            try:
                self.look_at_testing(w)
            except weekly.GitHubError as exc:
                self.log(f"Release Testing not checked: {str(exc)[:200]}")
        try:
            choice = self.decide(m, w, rules)
        except CallError as exc:
            self.log(f"Instruction not understood: {str(exc)[:300]}")
            if isinstance(exc, LimitReached):
                return LIMIT_TEXT  # the AI answered every call: nothing for the channel to hear
            return BUDGET_SPENT_TEXT if self.ai_unavailable(exc) == "budget" else THINK_FAILED_TEXT
        action = choice["action"]
        # Who asked for what, kept with the effect (instruction() saves both)
        # until a journal row records it: see iteration().
        self.state["unjournaled"] = [*(self.state.get("unjournaled") or []), f"{m.get('author', '?')} {action}"]
        rc = w.get("rc") or ""
        b: dict[str, Any] = dict(w.get("base") or {})
        if action in ("hold_base", "resume_base", "register_base") and not rc:
            return "There's no release candidate for this week yet, so there's no base to act on."
        if action == "status":
            return choice.get("reply") or self.facts(w).replace("\n", " ")
        if action == "hold_base":
            b["held"] = True
            w["base"] = b
            base_in = b.get("listed") or (b.get("pr") and self.github.token and release.pr_merged(self.github, b["pr"]))
            if base_in:
                if NOTES:
                    return (f"Holding the release for {rc}: base is already in release-index.yaml, and I won't "
                            "merge its release notes PRs (which submit the proposals) until DRE tells me to resume.")
                return f"Base for {rc} is already in release-index.yaml; DRE merges the release notes PRs."
            if b.get("pr"):
                if self.github.token and release.pr_auto_merge(self.github, b["pr"], False):
                    b["prPaused"] = True
                    return (f"Holding base for {rc}: I turned off auto-merge on {b['pr']}, so it won't merge "
                            "until DRE merges it or tells me to resume.")
                return (f"I can't stop {b['pr']} myself: it's open and merges once CI passes. "
                        "Close it, or turn off its auto-merge, to hold base.")
            return f"Holding base for {rc}: I won't add it to release-index.yaml until DRE tells me to resume."
        if action in ("resume_base", "register_base"):
            b.pop("held", None)
            b.pop("checkedAt", None)  # look again this turn
            w["base"] = b
            if not BASE:
                return "Adding base automatically is switched off (RELEASE_BOT_BASE), so DRE adds it for now."
            if b.get("pr") and b.get("prPaused"):
                return (f"OK: I'll turn auto-merge back on for {b['pr']} once Release Testing is green on "
                        "the branch's tip and DRE's standing instructions allow it.")
            if b.get("pr"):
                return f"Base for {rc} is already on its way: {b['pr']}."
            if b.get("stopped"):
                return f"DRE closed the base PR for {rc}, so base is DRE's this week."
            return (f"OK: I'll add base for {rc} to release-index.yaml as soon as Release Testing passes "
                    "on the branch's tip, and say so here. I check every few minutes.")
        if action == "add_rule":
            if choice["rule"] in rules:
                return f"I already keep that as standing instruction {rules.index(choice['rule']) + 1}."
            if len(rules) >= think.MAX_RULES:
                return f"I already keep {think.MAX_RULES} standing instructions; ask me to remove one first."
            rules.append(choice["rule"])
            self.state["rules"] = rules
            b.pop("ruleCheck", None)
            w["base"] = b
            return f"Noted as standing instruction {len(rules)}: {choice['rule']} I check it before every automatic step."
        if action == "remove_rule":
            n = choice["rule_number"]
            if not 1 <= n <= len(rules):
                return f"There's no standing instruction {n}. I keep {len(rules)}."
            gone = rules.pop(n - 1)
            self.state["rules"] = rules
            b.pop("ruleCheck", None)
            w["base"] = b
            return f"Removed standing instruction {n}: {gone}"
        if action == "check_prs":
            if not rc:
                return "There's no release candidate for this week yet, so I can't check PRs against it."
            text = str(m.get("text", ""))
            if not weekly.pr_numbers(text):
                # "check this" under a PR link: the latest earlier message (of those the AI saw) that
                # names PRs, whole, not the AI's cut.
                earlier = [t for _, t in self.earlier_in_thread(m)][-think.MAX_THREAD_MESSAGES:]
                text = next((t for t in reversed(earlier) if weekly.pr_numbers(t)), text)
            return weekly.answer_text(text, rc, self.github)
        if action == "reschedule":
            return self.reschedule(choice, m, w)
        if action == "pin":
            return self.pin(choice, m, w)
        return choice.get("reply") or ("I'm not sure what you'd like me to do. I can report status, add or "
                                       "hold base, check PRs, move or add subnets in the rollout, "
                                       "or keep a standing instruction.")

    def reschedule(self, choice: dict[str, Any], m: dict[str, Any], w: dict[str, Any]) -> str:
        """Put subnets in another batch of the rollout in progress, or add new ones to it (reschedule.py).
        Starts the replacement run and returns the answer; reschedule_turn finishes the swap.

        Never the NNS subnet, uzr34 or pzp6e; never a subnet already upgraded or on its way; only into a
        batch still to come; not while a batch is being upgraded or the next one starts within
        RESCHEDULE_CLEAR; one change at a time; and only if DRE's standing instructions allow it.
        """
        by_hand = f"DRE can change it in Airflow ({airflow.BASE}/dags/{airflow.SUBNETS_DAG}/grid)."
        if not RESCHEDULE:
            return f"Changing the rollout is switched off for me (RELEASE_BOT_RESCHEDULE). {by_hand}"
        creds = airflow.read_credentials()
        if creds is None:
            return f"I have no Airflow access yet, so I can't change the rollout. {by_hand}"
        pending = self.state.get("reschedule") or {}
        if pending.get("phase") == "checking":
            return f"I'm already changing the rollout ({pending.get('what')}); please ask again once I've said it's done."
        now = self.now()
        try:
            data = rollouts.fetch(self.opener)
        except rollouts.Unavailable as exc:
            return f"I couldn't read the rollout dashboard ({exc}), so I haven't changed anything. Please ask again shortly."
        if len(rollouts.in_progress(data, now)) > 1:
            return f"Two rollouts are in progress, so I won't change either. {by_hand}"
        r = rollouts.active(data, now)
        rev = str(((r or {}).get("conf") or {}).get("git_revision", ""))
        if r is None or not re.fullmatch(r"[0-9a-f]{40}", rev):
            return "There's no rollout in progress (simulated ones don't count), so there's nothing to change."
        if not rollouts.batches(r) or r.get("state") == "preparing":
            return "The rollout is still being prepared and its plan isn't out yet. Please ask again shortly."
        try:
            left = reschedule.remaining(r)
        except reschedule.Refused as exc:
            return str(exc)
        target = int(choice["batch"])
        look = lookups.Lookups(self.github, opener=self.opener, now=self.now)
        moves: list[tuple[str, str, int]] = []
        changes: list[tuple[str, int | None, int]] = []
        said: list[str] = []
        for name in choice["subnets"]:
            if name[:5] in reschedule.PROTECTED:
                said.append(reschedule.PROTECTED[name[:5]])
                continue
            found = rollouts.in_plan(r, name)
            if len(found) > 1:
                said.append(f"{name} matches more than one subnet; please give more of its id.")
                continue
            if found:
                n, sub = found[0]
                sid = str(sub.get("subnet_id", ""))
                if sub.get("state") == reschedule.DONE:
                    said.append(f"{sid[:5]} is already upgraded (batch {n}).")
                    continue
                if n == target:
                    said.append(f"{sid[:5]} is already in batch {n}.")
                    continue
                if n not in left:
                    said.append(f"{sid[:5]} is being upgraded right now (batch {n}).")
                    continue
                moves.append((sid, str(sub.get("git_revision") or rev), target))
                changes.append((sid, n, target))
                continue
            try:
                ids = look.mainnet_subnets(name)
            except (lookups.LookupFailed, ValueError) as exc:
                said.append(f"I couldn't look {name} up ({exc}).")
                continue
            if len(ids) != 1:
                said.append(f"{name} matches more than one subnet; please give more of its id." if ids
                            else f"I can't find a subnet {name} on IC mainnet.")
                continue
            if ids[0][:5] in reschedule.PROTECTED:
                said.append(reschedule.PROTECTED[ids[0][:5]])
                continue
            moves.append((ids[0], rev, target))
            changes.append((ids[0], None, target))
        if not moves:
            return " ".join(said) or "There's nothing to change."
        try:
            new_batches = reschedule.apply(left, moves)
            plan = reschedule.plan(new_batches, now)
        except reschedule.Refused as exc:
            return " ".join([*said, str(exc)])
        soonest = min(when for when, _ in left.values())
        if soonest - now < RESCHEDULE_CLEAR:
            return (f"The next batch starts at {rollouts.short(soonest)}, too soon to swap the rollout's run safely; "
                    "please ask again once it has started.")
        what = reschedule.describe(changes)
        allowed, why = self.rules_allow(f"change the rollout {r['name']} in progress: {what}, by replacing its "
                                        "Airflow run, as an operator asked in #eng-release", w, {})
        if not allowed:
            return f"DRE's standing instructions don't allow that now: {why}"
        new_run = f"{r['name']}_rescheduled_at_{now:%Y-%m-%d_%H-%M}"
        _started, said_instead = self.replace_run(creds, r, new_run, new_batches, plan, what,
                                                 str(m.get("replyTo") or m.get("id") or ""), by_hand)
        if said_instead:
            return said_instead
        first = min(new_batches)
        said.insert(0, (f"Changing this week's rollout: {what}. I started {new_run} with the plan from batch {first} "
                        f"on ({rollouts.short(new_batches[first][0])}); once Airflow shows it planned right, I stop "
                        f"{r['name']} and the new run carries on. DRE still votes on every proposal. I'll confirm here: "
                        f"{airflow.run_page(airflow.SUBNETS_DAG, new_run)}"))
        return " ".join(said)

    def pin(self, choice: dict[str, Any], m: dict[str, Any], w: dict[str, Any]) -> str:
        """Remember which GuestOS version subnets get in the rollout of this week's release candidate.

        The version must be one of that release candidate's builds in release-index.yaml on main. pin_turn
        applies it to the rollout's plan once it runs, by replacing its run as reschedule does. Never the NNS
        subnet, uzr34 or pzp6e, and only if DRE's standing instructions allow it.
        """
        grid = f"{airflow.BASE}/dags/{airflow.SUBNETS_DAG}/grid"
        by_hand = f"DRE can set a subnet's version in the rollout's plan in Airflow ({grid})."
        if not RESCHEDULE:
            return f"Changing the rollout is switched off for me (RELEASE_BOT_RESCHEDULE). {by_hand}"
        rc = str(w.get("rc") or "")
        if not rc or not w.get("week"):
            return "There's no release candidate for this week yet, so there's no version to pin."
        index = release.read_index(self.github, "main")[0]
        week = dt.date.fromisoformat(w["week"])
        cuts = [c for c in self.github.rc_branches(week) if release.PLAIN_RC_RE.match(c)]
        rc = release.week_rc(index, week, cuts, rc)
        builds = release.week_builds(index, rc)
        if not builds:
            return f"{rc} isn't in release-index.yaml on main yet, so there's no version of it to pin."
        listed = ", ".join(f"{n} ({v[:8]})" for n, v in builds)
        found = [(n, v) for n, v in builds if choice["version"] in (n, v)]
        if not found:
            return f"{choice['version']} isn't one of {rc}'s builds in release-index.yaml ({listed})."
        name, version = found[0]
        base = builds[0][1]
        look = lookups.Lookups(self.github, opener=self.opener, now=self.now)
        ids: list[str] = []
        said: list[str] = []
        for asked in choice["subnets"]:
            if asked[:5] in reschedule.PROTECTED:
                said.append(reschedule.PROTECTED[asked[:5]])
                continue
            try:
                matches = look.mainnet_subnets(asked)
            except (lookups.LookupFailed, ValueError) as exc:
                said.append(f"I couldn't look {asked} up ({exc}).")
                continue
            if len(matches) != 1:
                said.append(f"{asked} matches more than one subnet; please give more of its id." if matches
                            else f"I can't find a subnet {asked} on IC mainnet.")
                continue
            if matches[0][:5] in reschedule.PROTECTED:
                said.append(reschedule.PROTECTED[matches[0][:5]])
                continue
            ids.append(matches[0])
        if not ids:
            return " ".join(said) or "There's nothing to pin."
        names = ", ".join(sid[:5] for sid in ids)
        allowed, why = self.rules_allow(f"pin {names} to {name} ({version[:8]}) in the rollout of {rc}, as an "
                                        "operator asked in #eng-release", w, {})
        if not allowed:
            return f"DRE's standing instructions don't allow that now: {why}"
        pins = dict(self.state.get("pins") or {})
        if pins.get("rc") != rc:
            pins = {"rc": rc, "base": base, "subnets": {}, "tries": 0}
        pins["week"] = w["week"]
        subnets = dict(pins.get("subnets") or {})
        root = str(m.get("replyTo") or m.get("id") or "")
        for sid in ids:
            subnets[sid] = {"version": version, "name": name, "by": str(m.get("author", "")),
                            "at": self.now().isoformat(), "root": root}
        pins["subnets"] = subnets
        pins["tries"] = 0  # a new ask gets fresh tries
        self.state["pins"] = pins
        self.save_state()
        what = f"{names} {'goes back to' if version == base else 'gets'} {name} ({version[:8]})"
        said.insert(0, (f"Noted: in the rollout of {rc}, {what}; the other subnets keep base. I set it in the "
                        "rollout's plan once it runs (Sunday's plan starts it at 18:00 UTC), or within minutes if it "
                        "runs already, and say here when it's done. DRE still votes on every proposal, and a version "
                        "is only rolled out once its election proposal is adopted."))
        return " ".join(said)

    def pin_turn(self) -> str:
        """Apply the pins (Bot.pin) to the rollout of their release candidate once it runs and its plan is out.

        Sets each pinned subnet's revision in the batches still to come, by replacing the run as reschedule
        does (reschedule_turn checks the new run and swaps it in, or cancels it). A pinned subnet that isn't
        in the plan, or whose batch has started, is said once and left. Gives up after PIN_TRIES runs that
        didn't take, and says so. Returns the journal note.
        """
        pins = dict(self.state.get("pins") or {})
        subnets = {sid: dict(p) for sid, p in (pins.get("subnets") or {}).items()}
        todo = {sid: p for sid, p in subnets.items() if not (p.get("outcome") or p.get("done"))}
        if not todo:
            return ""
        if (self.state.get("reschedule") or {}).get("phase") == "checking":
            return "waiting for the rollout change under way"
        creds = airflow.read_credentials()
        if creds is None:
            return "waiting for Airflow access"
        now = self.now()
        rc, base = str(pins.get("rc")), str(pins.get("base"))
        data = rollouts.fetch(self.opener)
        listed = [r for r in rollouts.in_progress(data, now)
                  if str((r.get("conf") or {}).get("git_revision", "")) == base]
        if not listed:
            return f"waiting for the rollout of {rc}"
        # The dashboard can still list a run that's been stopped or cancelled (a replacement that didn't
        # take): only a run Airflow says is running counts, and never a choice between two.
        af = airflow.Airflow(*creds, open_=self.airflow_open)
        going = [r for r in listed if af.dag_run(str(r["name"])).get("state") == "running"]
        if not going:
            return f"waiting for the rollout of {rc} to run in Airflow"
        if len(going) > 1:
            return f"waiting: {len(going)} runs of the rollout of {rc} are running, so I won't pick one"
        r = going[0]
        if not rollouts.batches(r) or r.get("state") == "preparing":
            return f"waiting for the plan of the rollout of {rc}"

        def save() -> None:
            pins["subnets"] = subnets
            self.state["pins"] = pins
            self.save_state()

        def settle(sid: str, outcome: str, text: str) -> None:
            subnets[sid] = {**subnets[sid], "outcome": outcome}
            save()  # recorded before it's said: never said twice
            if text:
                self.post(text, reply_to=str(subnets[sid].get("root", "")))

        def roots(sids: Iterable[str]) -> list[str]:
            """The threads the pins of `sids` were asked in, each once, in order."""
            return list(dict.fromkeys(str(subnets[sid].get("root", "")) for sid in sids))

        try:
            left = reschedule.remaining(r)
        except reschedule.Refused:
            return "waiting for the batch being upgraded"
        wanted: dict[str, str] = {}
        for sid, p in todo.items():
            label = f"{sid[:5]} to {p.get('name')} ({str(p.get('version'))[:8]})"
            found = rollouts.in_plan(r, sid)
            if not found:
                settle(sid, "absent", f"I didn't pin {label}: it isn't in the plan of the rollout of {rc}. "
                                      "DRE can add it "
                            "(or ask me to put it in a batch), then ask me to pin it again.")
                continue
            n, sub = found[0]
            current = str(sub.get("git_revision") or (r.get("conf") or {}).get("git_revision", ""))
            if current == p["version"]:
                settle(sid, "applied", "")  # planned so: done, and said by reschedule_turn
                continue
            if n not in left:
                settle(sid, "started", f"I didn't pin {label}: its batch {n} of the rollout of {rc} has "
                                       "already started, on "
                            f"{current[:8]}.")
                continue
            wanted[sid] = str(p["version"])
        if not wanted:
            return "settled"
        if int(pins.get("tries", 0)) >= PIN_TRIES:
            threads = roots(wanted)
            for sid in wanted:
                settle(sid, "gave_up", "")
            grid = f"{airflow.BASE}/dags/{airflow.SUBNETS_DAG}/grid"
            for root in threads:
                mine = ", ".join(f"{sid[:5]} to {subnets[sid].get('name')}" for sid in wanted
                                 if str(subnets[sid].get("root", "")) == root)
                self.post(f"I couldn't set the pinned versions in the rollout of {rc} ({mine}) after {PIN_TRIES} "
                          f"tries, so I've stopped trying. DRE please set them in Airflow ({grid}).", reply_to=root)
            return "given up"
        soonest = min(when for when, _ in left.values())
        if soonest - now < RESCHEDULE_CLEAR:
            return "waiting: the next batch starts too soon to swap the run"
        names = ", ".join(f"{sid[:5]} to {subnets[sid].get('name')}" for sid in wanted)
        # Checked again now, not only when asked: the instructions may have changed since, or say when.
        allowed, why = self.rules_allow(f"change the rollout {r['name']} in progress by pinning {names}, by "
                                        "replacing its Airflow run, as operators asked in #eng-release",
                                        dict(self.state.get("weekly") or {}), pins)
        if not allowed:
            save()  # keeps the check for the hour
            return f"waiting: DRE's standing instructions don't allow it now ({why[:120]})"
        new_batches, changes = reschedule.pin(left, wanted)
        try:
            plan = reschedule.plan(new_batches, now)
        except reschedule.Refused as exc:
            return f"can't plan it ({exc})"
        what = "pinning " + ", ".join(f"{sid[:5]} to {subnets[sid].get('name')} ({new[:8]}, batch {n})"
                                      for sid, n, _, new in changes)
        threads = roots(wanted)
        root = threads[0]
        new_run = f"{r['name']}_rescheduled_at_{now:%Y-%m-%d_%H-%M}"
        by_hand = f"DRE can set it in Airflow ({airflow.BASE}/dags/{airflow.SUBNETS_DAG}/grid)."
        started, instead = self.replace_run(creds, r, new_run, new_batches, plan, what, root, by_hand)
        if not started:
            return f"waiting ({instead[:120]})"  # paused, or the run isn't running: try again later
        pins["tries"] = int(pins.get("tries", 0)) + 1
        save()
        text = instead or (f"Applying the pins to the rollout of {rc}: {what}. I started {new_run} with the "
                           f"updated plan; once Airflow shows it planned right, I stop {r['name']} and the new "
                           f"run carries on. I'll confirm here: {airflow.run_page(airflow.SUBNETS_DAG, new_run)}")
        self.post(text, reply_to=root)
        for other in threads[1:]:  # reschedule_turn says how it ends in the first thread
            self.post(f"{text} (The outcome is said in the thread of the first request.)", reply_to=other)
        return f"started {new_run}"

    def replace_run(self, creds: tuple[str, str], r: dict[str, Any], new_run: str,
                    new_batches: dict[int, tuple[dt.datetime, list[tuple[str, str]]]], plan: dict[str, Any],
                    what: str, root: str, by_hand: str) -> tuple[bool, str]:
        """Start `new_run` of the rollout DAG with `plan` and `r`'s other params, for reschedule_turn to
        check and swap in. Returns (started, what to say instead of the usual): (True, "") once started;
        (True, text) when the start gave an error but the run may exist (reschedule_turn checks it);
        (False, why not) otherwise, for people."""
        now = self.now()
        try:
            af = airflow.Airflow(*creds, open_=self.airflow_open)
            if af.dag(airflow.SUBNETS_DAG).get("is_paused"):
                return False, f"The rollout is paused in Airflow, so I won't change it until DRE resumes it. {by_hand}"
            old = af.dag_run(str(r["name"]))
            if old.get("state") != "running":
                return False, (f"The rollout's Airflow run is {old.get('state')}, not running, so I won't change "
                               f"it. {by_hand}")
            conf = dict(old.get("conf") or {})
            conf["plan"] = reschedule.plan_text(plan)
            # Recorded before the run starts: a crash after it never leaves a second one unwatched.
            self.state["reschedule"] = {"phase": "checking", "old": str(r["name"]), "new": new_run, "what": what,
                                        "expected": reschedule.expected(new_batches), "at": now.isoformat(),
                                        "root": root}
            self.save_state()
            af.trigger(new_run, conf, airflow.SUBNETS_DAG)
        except airflow.AirflowError as exc:
            self.log(f"Rollout not changed: {exc}")
            if (self.state.get("reschedule") or {}).get("new") == new_run:
                # The run may exist even though the call failed (a timeout): then it's checked as usual,
                # and swapped in or cancelled; a run left unwatched would go on once the old one ends.
                try:
                    exists = bool(af.dag_run(new_run).get("state"))
                except airflow.AirflowError:
                    exists = True  # can't tell: keep checking; cancelling a run that isn't there is harmless
                if exists:
                    return True, (f"Starting the new rollout run gave an error ({exc}), but it may have started: "
                                  f"I'm checking it ({airflow.run_page(airflow.SUBNETS_DAG, new_run)}) and will say "
                                  "here how it ends.")
                self.state["reschedule"] = {**self.state["reschedule"], "phase": "failed"}
            return False, f"I couldn't change the rollout in Airflow ({exc}); it goes on as it was. {by_hand}"
        return True, ""

    def reschedule_turn(self) -> str:
        """Finish a rollout change: once the new run's schedule checks out, stop the old run; if it doesn't
        (or takes too long), cancel the new run and leave the old one going. Says the outcome in the thread."""
        rs = dict(self.state.get("reschedule") or {})
        if rs.get("phase") != "checking":
            return ""
        creds = airflow.read_credentials()
        if creds is None:
            return "waiting for Airflow access"
        af = airflow.Airflow(*creds, open_=self.airflow_open)
        old, new = rs["old"], rs["new"]
        late = self.now() - dt.datetime.fromisoformat(rs["at"]) > RESCHEDULE_TIMEOUT

        def end(phase: str, text: str) -> str:
            self.state["reschedule"] = {**rs, "phase": phase}
            self.save_state()  # recorded before it's said: never said twice
            self.post(text, reply_to=rs.get("root", ""))
            return phase

        def cancel(why: str) -> str:
            try:
                af.set_run_state(new, "failed")
                stopped = f"I stopped {new}"
            except airflow.AirflowError as exc:
                stopped = f"I couldn't stop {new} ({exc}); DRE please mark it failed in Airflow"
            return end("failed", f"I didn't change the rollout: {why}. {stopped}, and {old} goes on as it was.")

        state = af.task_state(new, "schedule")
        if state in ("failed", "upstream_failed", "skipped"):
            return cancel(f"the new run's plan was refused by Airflow (schedule {state})")
        if state != "success":
            return cancel("the new run's plan didn't come out in time") if late else "waiting for the new run's plan"
        data = rollouts.fetch(self.opener)
        new_view = next((x for x in data if x.get("name") == new), None)
        old_view = next((x for x in data if x.get("name") == old), None)
        if new_view is None or not rollouts.batches(new_view):
            return cancel("the rollout dashboard didn't show the new run in time") if late else "waiting for the dashboard"
        problem = reschedule.mismatch(new_view, rs["expected"])
        if problem is None and old_view is not None:
            try:
                reschedule.remaining(old_view)
            except reschedule.Refused:
                problem = "a batch of the old run started meanwhile"
        if problem:
            return cancel(f"the new run isn't planned as asked ({problem})")
        # The old run turning "failed" is this change, not trouble: the rollout watch says nothing about it.
        seen = dict(self.state.get("rollouts") or {})
        rec = dict(seen.get(old) or {})
        rec["said"] = [*(rec.get("said") or []), "state:failed", "state:problem"]
        seen[old] = rec
        self.state["rollouts"] = seen
        try:
            stopped = af.set_run_state(old, "failed")
        except airflow.AirflowError as exc:
            stopped = False
            self.log(f"Old run not stopped: {exc}")
        if not stopped:
            return cancel(f"I couldn't stop {old}")
        return end("done", (f"Done: {rs['what']}. {new} now runs the rollout and goes on from its next batch; "
                            f"{old} is stopped. {airflow.run_page(airflow.SUBNETS_DAG, new)}"))

    def turn(self) -> str:
        """One turn: read the bot's mentions and answer those in RELEASE_CHANNEL.

        Returns the journal note. With REPLY off, it only reads and reports.
        """
        acc = self.messaging_access()
        if not acc.get("role"):
            return "dry-run: no Open Messaging role yet, so nothing was read."
        self.replies_left = MAX_REPLIES_PER_TURN
        weekly_on = THREAD and REPLY
        weekly_note = ""
        # If the weekly step fails, which thread it owns may be unknown: hold
        # back mentions that are thread replies (they may be in it) rather than
        # answer them generically. Top-level mentions still get their reply.
        hold_thread_mentions = False
        self.outcomes = {}
        if weekly_on:
            try:
                weekly_note = self.weekly_turn()
                self.outcome("weekly")
            except Exception as exc:  # GitHub or a canister call failed: mentions still go on
                self.state = dict(self.committed)
                self.log(f"Weekly thread failed: {str(exc)[:300]}")
                weekly_note = f"skipped this turn ({journal_reason(exc)})"
                hold_thread_mentions = True
                self.outcome("weekly", exc)
        rollout_note = ""
        if ROLLOUTS and REPLY:
            try:
                rollout_note = self.rollout_turn()
                self.outcome("rollouts")
            except rollouts.Unavailable as exc:
                self.log(f"Rollout watch failed: {exc}")
                rollout_note = f"skipped this turn ({exc})"
                self.outcome("rollouts", exc)
        # Only while the weekly thread is on does it own its threads' mentions:
        # this week's, and the closed ones of earlier weeks.
        weekly_roots: set[str] = set()
        if weekly_on:
            weekly_roots = {r for r in [*self.state.get("weeklyRoots", []),
                                        (self.state.get("weekly") or {}).get("root")] if r}
        rows, fresh = self.fetch_mentions()
        handled: list[str] = []
        ignored = skipped = left = already = in_weekly = 0
        for i, r in enumerate(fresh):
            if r.get("channelId") != RELEASE_CHANNEL:
                ignored += 1  # DMs and any other channel: never processed
            elif weekly_roots & {r.get("id"), r.get("replyTo")}:
                in_weekly += 1  # the weekly thread answers these itself
            elif hold_thread_mentions and r.get("replyTo"):
                left = len(fresh) - i  # may be in the weekly thread: wait for it to be known
                break
            elif not is_person(r.get("author", "")):
                skipped += 1  # never answer agents, integrations or itself: no loops
            elif REPLY:
                if self.replies_left <= 0:
                    left = len(fresh) - i  # the cursor stops here: next turn takes them
                    break
                # A DRE operator's mention is an instruction; it is worked out only
                # if reply() decides to answer, so a repeat costs no AI call.
                instruct: Callable[[], str] | None = None
                if may_instruct(r):
                    instruct = functools.partial(self.instruction, r, self.state.setdefault("weekly", {}))
                if self.reply(r, instruct):
                    handled.append(r.get("id", "?"))
                else:
                    already += 1
                self.mark_handled(r)
                self.state.pop("inflight", None)
                # The reply is out: commit now, so it is never sent twice.
                self.save_state()
                continue
            else:
                handled.append(r.get("id", "?"))
            # Other mentions are committed with the turn, once it is journaled.
            self.mark_handled(r)
        # After the mentions (people who asked the bot come first), the rest of the channel.
        watch_note = ""
        if WATCH and REPLY and not hold_thread_mentions:
            try:
                watch_note = self.watch_turn()
            except CallError as exc:  # a canister call failed: the cursor stays, next turn tries again
                self.log(f"Watching the channel failed: {str(exc)[:300]}")
                watch_note = f"skipped this turn ({journal_reason(exc)})"
        # A rollout change under way: check the new run, and swap or cancel (reschedule_turn).
        reschedule_note = ""
        if RESCHEDULE and REPLY and (self.state.get("reschedule") or {}).get("phase") == "checking":
            try:
                reschedule_note = self.reschedule_turn()
            except (airflow.AirflowError, rollouts.Unavailable, CallError) as exc:
                self.log(f"Rollout change not checked: {str(exc)[:300]}")
                reschedule_note = f"not checked this turn ({journal_reason(exc)})"
        # Pinned versions for the week's rollout: applied once it runs (pin_turn).
        pin_note = ""
        if RESCHEDULE and REPLY and (self.state.get("pins") or {}).get("subnets"):
            try:
                pin_note = self.pin_turn()
            except (airflow.AirflowError, rollouts.Unavailable, CallError) as exc:
                self.log(f"Pins not applied: {str(exc)[:300]}")
                pin_note = f"not applied this turn ({journal_reason(exc)})"
        ids = ", ".join(handled[:10])
        if REPLY:
            note = f"replied in thread to {len(handled)} mention(s) in {RELEASE_CHANNEL}"
        else:
            note = f"dry-run: {len(handled)} new mention(s) in {RELEASE_CHANNEL}"
        note += ((f" ({ids})" if ids else "")
                 + (f"; {already} already answered in their thread" if already else "")
                 + (f"; {skipped} from agents or integrations skipped" if skipped else "")
                 + (f"; {ignored} elsewhere ignored" if ignored else "")
                 + (f"; {in_weekly} in the weekly thread" if in_weekly else "")
                 + (f"; {left} left for the next turn" if left else ""))
        note += "." if REPLY else ". Replies are off; nothing was posted."
        if weekly_note:
            note += f" Weekly thread: {weekly_note}."
        if rollout_note:
            note += f" Rollouts: {rollout_note}."
        if watch_note:
            note += f" Channel: {watch_note}."
        if reschedule_note:
            note += f" Rollout change: {reschedule_note}."
        if pin_note:
            note += f" Pins: {pin_note}."
        if weekly_on and BASE and not hold_thread_mentions and self.replies_left <= 0:
            note += " Base release: waits for the messages still to answer."
        elif weekly_on and BASE and not hold_thread_mentions:
            try:
                base_note = self.base_turn(self.state.setdefault("weekly", {}))
            except Exception as exc:  # GitHub or the AI failed: try again next turn
                self.state = dict(self.committed)
                self.log(f"Base step failed: {str(exc)[:300]}")
                base_note = f"skipped this turn ({journal_reason(exc)})"
                self.outcome("weekly", exc)
            if base_note:
                note += f" Base release: {base_note}."
        if weekly_on and NOTES and not hold_thread_mentions and self.replies_left <= 0:
            note += " Release notes: wait for the messages still to answer."
        elif weekly_on and NOTES and not hold_thread_mentions:
            try:
                notes_note = self.notes_turn(self.state.setdefault("weekly", {}))
            except Exception as exc:  # GitHub or the AI failed: try again next turn
                self.state = dict(self.committed)
                self.log(f"Notes step failed: {str(exc)[:300]}")
                notes_note = f"skipped this turn ({journal_reason(exc)})"
                self.outcome("weekly", exc)
            if notes_note:
                note += f" Release notes: {notes_note}."
        # listMentions returns only the NEWEST mentions after the cursor, one
        # page at most, and cannot page back. A full page may hide older ones
        # that the cursor now moves past: say so in the journal.
        if len(rows) >= MENTIONS_PAGE:
            note += (f" The page was full ({len(rows)}): mentions older than these"
                     " may not have been listed.")
        return note

    @contextlib.contextmanager
    def shielded(self) -> Iterator[None]:
        """Hold off a stop (SIGTERM) while the block runs: claiming or ending a turn must finish.

        The stop is honored by honor_stop(), at a point where the turn will still be ended.
        """
        self.shield += 1
        try:
            yield
        finally:
            self.shield -= 1

    def honor_stop(self) -> None:
        """Exit now if a stop came while shielded."""
        if self.stop_pending and not self.shield:
            raise SystemExit(0)

    def iteration(self, heartbeat: bool = True, next_run_ns: int | None = None) -> int:
        """Check in and, unless paused, take one turn. Returns the spec's interval in seconds.

        Raises on a failed canister call outside the turn itself; `run` backs off.
        Early turns (someone is waiting) skip the heartbeat, a journal write, and
        pass `next_run_ns`, the scheduled turn's time: it stays when it was, and
        Open Agents is told so. Otherwise the next run is one interval from now.
        """
        self.refusal = None
        ci = self.check_in()
        if not ci.get("ok"):
            message = str(ci.get("message", ""))
            self.log(f"Not checked in: {message}")
            self.refusal = (PAUSED if "paused" in message else
                            CallError(f"agentCheckIn refused: {message}", safe="agentCheckIn refused"))
            return NOT_LINKED_SLEEP_S
        spec = first(ci.get("spec", [])) or {}
        interval = parse_schedule(spec.get("schedule", ""))
        if spec.get("paused"):
            self.log("Paused in Open Agents; sleeping.")
            self.refusal = PAUSED
            return min(interval, 900)
        with self.shielded():  # a stop waits until it's known whether the turn is ours
            begin = self.call(OPEN_AGENTS, "agentBeginTurn")
        self.turn_began = self.clock()
        if not begin.get("ok"):
            self.log(f"Open Agents declined the turn: {begin.get('message', '')}")
            if "already claimed" in str(begin.get("message", "")):
                self.refusal = CLAIMED  # it expires by itself; see stop_on_sigterm for the cause
            else:
                self.refusal = CallError(f"agentBeginTurn refused: {begin.get('message', '')}",
                                         safe="Open Agents declined the turn")
            self.honor_stop()
            return interval
        # Mentions not answered are committed only once the turn is journaled: if
        # journaling fails, the next turn sees them again. A failure rolls back
        # to the state on disk, which already holds every reply that went out.
        try:
            self.honor_stop()  # a stop that came while claiming: inside the try, so the turn is ended
            turn_failure: Exception | None = None
            try:
                note = self.turn()
                kind = "turn"  # Open Agents accepts turn|alert|error|heartbeat|proposal
            except Exception as exc:  # report, never crash the loop
                self.state = dict(self.committed)
                # Full detail in the runner's own log; the journal gets no response data.
                self.log(f"Turn failed: {str(exc)[:300]}")
                note = f"turn failed: {journal_reason(exc)}"
                kind = "error"
                turn_failure = exc
            # Who asked for which action, by member id, until a row records it:
            # kept on disk with each instruction's effect, so a failed turn or a
            # refused row still gets it journaled next time. Never the message text.
            # At most 20 a row; the rest wait for the next row.
            unjournaled = list(self.state.get("unjournaled") or [])[:20]
            if unjournaled:
                note += f" Instructions: {', '.join(unjournaled)}."
            try:
                appended = self.call(OPEN_AGENTS, "journalAppend", f"({candid_text(kind)}, {candid_text(note)})")
                if not appended.get("ok"):
                    raise CallError(f"journalAppend refused: {appended.get('message', '')}",
                                    safe="journalAppend refused")
            except Exception:
                self.state = dict(self.committed)
                raise
            if unjournaled:
                rest = list(self.state.get("unjournaled") or [])[len(unjournaled):]
                if rest:
                    self.state["unjournaled"] = rest
                else:
                    self.state.pop("unjournaled", None)
            self.save_state()
            # Journaled and saved: now the turn's failures may be counted (and saved) too.
            self.count_outcomes(turn_failure)
            if heartbeat:
                beat = self.call(OPEN_AGENTS, "agentHeartbeat", f"({candid_text(note[:200])})")
                if not beat.get("ok"):
                    self.log(f"Open Agents refused the heartbeat: {beat.get('message', '')}")
        finally:
            # A begun turn is always ended, so Open Agents schedules the next one.
            next_ns = next_run_ns if next_run_ns is not None else self.now_ns() + interval * 1_000_000_000
            try:
                with self.shielded():  # a stop waits for the turn to be ended
                    ended = self.call(OPEN_AGENTS, "agentEndTurn", f"(opt ({next_ns} : int))")
                if not ended.get("ok"):
                    self.log(f"Open Agents refused to end the turn: {ended.get('message', '')}")
            except Exception as exc:
                self.log(f"Could not end the turn: {str(exc)[:300]}")
            self.honor_stop()
        self.log(note)
        return interval

    def pause(self, seconds: float) -> bool:
        """Wait up to `seconds`. True when the webhook woke the bot in the meantime."""
        if self.sleep is not None:
            self.sleep(seconds)
            woke = self.wake.is_set()
        else:
            woke = self.wake.wait(seconds)
        if woke:
            # Cleared only when seen set, and before the look that follows: a
            # delivery arriving from here on stays pending for the next wait.
            self.wake.clear()
        return woke

    def run(self, once: bool = False) -> None:
        """Take a turn on the spec's schedule, and early when someone is waiting.

        Between turns, every POLL_S seconds, `has_news` looks for a mention or a
        thread reply to answer (queries only). Early turns are at least
        MIN_TURN_GAP_S after any other turn, fit in the hour's journal budget
        with room left for the next scheduled turn, and none are taken while
        backing off from failures.
        """
        self.load_state()
        failures = 0
        next_turn = self.clock()  # the first turn is now
        last_turn: float | None = None
        interval = DEFAULT_INTERVAL_S  # the spec's, as of the last scheduled turn
        early_turns: list[float] = []  # when the last hour's early turns ended

        def budget_allows_early(now: float) -> bool:
            early_turns[:] = [t for t in early_turns if now - t < 3600]
            scheduled_writes = math.ceil(3600 / interval) * SCHEDULED_TURN_WRITES
            early_writes = (len(early_turns) + 1) * EARLY_TURN_WRITES
            return scheduled_writes + early_writes <= JOURNAL_WRITES_PER_HOUR

        while True:
            now = self.clock()
            scheduled = now >= next_turn
            early = False
            if (not scheduled and failures == 0
                    and (last_turn is None or now - last_turn >= MIN_TURN_GAP_S)
                    and budget_allows_early(now)):
                try:
                    early = self.has_news()
                except Exception as exc:  # reads only: the scheduled turn still comes
                    self.log(f"Looking for news failed: {str(exc)[:300]}")
            if scheduled or early:
                try:
                    if scheduled:
                        interval = self.iteration(heartbeat=True)
                    else:
                        # An early turn leaves the schedule alone: the scheduled
                        # turn and its heartbeat still come when they were due.
                        # The scheduled time as a fixed point, so a slow turn reports it unchanged.
                        due_ns = self.now_ns() + int(max(next_turn - self.clock(), 0) * 1_000_000_000)
                        self.iteration(heartbeat=False, next_run_ns=due_ns)
                    failures = 0
                    backoff = None
                    if isinstance(self.refusal, CallError):
                        self.trouble("loop", self.refusal)  # Open Agents refused: no turn was taken
                    elif self.refusal is None:
                        self.trouble_over("loop")
                except Exception as exc:  # a transient failure must not stop the runner
                    failures += 1
                    backoff = min(BACKOFF_BASE_S * 2 ** (failures - 1), BACKOFF_MAX_S)
                    self.log(f"Iteration failed ({failures} in a row), retrying in {backoff}s: {str(exc)[:300]}")
                    self.trouble("loop", exc)
                # Measured from when the attempt ended: slow calls don't eat the wait.
                after = self.clock()
                last_turn = after
                if not scheduled:
                    early_turns.append(after)  # counted even if it failed early: an upper bound
                if backoff is not None:
                    next_turn = after + backoff  # after any failed turn, the full wait
                elif scheduled:
                    next_turn = after + interval
                if once:
                    return
            wait = min(POLL_S, next_turn - self.clock())
            if last_turn is not None and self.clock() - last_turn < MIN_TURN_GAP_S:
                # Inside the gap after a turn: look again the moment it ends, not a
                # whole poll later (and at once if a webhook woke the bot meanwhile).
                wait = min(wait, MIN_TURN_GAP_S - (self.clock() - last_turn))
            self.pause(max(wait, 1))  # a webhook ends it early


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="first start: create the key, redeem the invite code, link")
    sub.add_parser("status", help="show the bot's identity, spec and access")
    run = sub.add_parser("run", help="run the dry-run loop")
    run.add_argument("--once", action="store_true", help="one turn, then exit")
    args = parser.parse_args(argv)

    if args.command == "setup":
        ensure_identity(IDENTITY)
    bot = Bot(call=Dfx(IDENTITY).call)
    if args.command == "setup":
        ok = bot.setup(lambda: getpass.getpass("Invite code (hidden, never stored): "))
        if ok:
            bot.status()
        return 0 if ok else 1
    if args.command == "status":
        bot.status()
        return 0
    if not args.once:
        start_hook(bot)
    stop_on_sigterm(bot)
    bot.run(once=args.once)
    return 0


def stop_on_sigterm(bot: Bot) -> None:
    """Exit cleanly when Kubernetes stops the pod.

    By default SIGTERM ends Python at once, mid-turn, and the turn is never ended: Open Agents
    then holds its lease for 15 minutes and refuses the next pod's turns. Now the signal becomes
    SystemExit, which unwinds through iteration's finally and ends the turn (agentEndTurn). While
    the bot is claiming or ending a turn (Bot.shielded), the stop waits for that call to finish.
    """
    def stop(_signum: int, _frame: Any) -> None:
        bot.stop_pending = True
        if not bot.shield:
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)


def start_hook(bot: Bot) -> None:
    """Listen for Open Messaging's webhook when its signing secret is mounted."""
    if not HOOK_SECRET_FILE:
        bot.log("hook: no RELEASE_BOT_HOOK_SECRET_FILE; polling only.")
        return
    try:
        secret = Path(HOOK_SECRET_FILE).read_text().strip()
    except OSError as exc:
        bot.log(f"hook: secret unreadable ({type(exc).__name__}); polling only.")
        return
    if not secret:
        bot.log("hook: secret file is empty; polling only.")
        return
    hook.Hook(secret, bot.wake, log=bot.log).serve(HOOK_PORT)


def ensure_identity(name: str) -> None:
    """Create the bot's dfx identity if it does not exist. Never touches the default."""
    listed = subprocess.run([DFX, "identity", "list"], capture_output=True, text=True, check=True)
    names = {line.strip().rstrip(" *") for line in listed.stdout.splitlines()}
    if name not in names:
        subprocess.run([DFX, "identity", "new", name, "--storage-mode", "plaintext"], check=True)
    principal = subprocess.run([DFX, "identity", "get-principal", "--identity", name],
                               capture_output=True, text=True, check=True).stdout.strip()
    print(f"Bot key: dfx identity '{name}', principal {principal}")


if __name__ == "__main__":
    sys.exit(main())
