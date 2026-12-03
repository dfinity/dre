"""The weekly feature-build thread in #eng-release, and the GitHub reads it needs.

On Thursday, once that day's release candidate is cut, the bot asks in
#eng-release whether anyone needs a feature build. Until Friday afternoon
(14:00 UTC by default) it answers each reply in that thread: for every
dfinity/ic PR the reply names, it says whether the PR is already in this week's
release candidate. Then it closes the thread.

Nothing here decides what ships. Confirming a request is still DRE's job until
the request tools exist. Message text is untrusted: only PR numbers are taken
from it, and it is never echoed or journaled.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable

QUESTION_PREFIX = "This week's release candidate is cut"
CLOSING_PREFIX = "Requests for this week are closed"
CLOSING_TEXT = (f"{CLOSING_PREFIX}. Thanks! DRE takes it from here for the builds "
                "asked for in this thread.")
# The answer to a mention in the thread that names no PR.
NO_PR_TEXT = ("I can't act on that yet. In this thread I check whether a dfinity/ic PR is already "
              "in this release candidate: reply with the PR (a link or #1234). DRE handles "
              "everything else for now.")
NEXT_STEP_TEXT = "I can't confirm feature builds yet: DRE does that for now."
MAX_PRS_PER_REPLY = 3
# Requests close on Friday afternoon: 14:00 UTC unless RELEASE_BOT_CLOSE_HOUR_UTC says otherwise.
CLOSE_HOUR_UTC = int(os.environ.get("RELEASE_BOT_CLOSE_HOUR_UTC", "14"))

# A dfinity/ic PR: a link to it, or "#1234" standing on its own.
PR_RE = re.compile(r"github\.com/dfinity/ic/pull/(\d{3,6})\b|(?<![\w/#])#(\d{3,6})\b")

GITHUB_API = "https://api.github.com/"
IC_REPO = "repos/dfinity/ic"
IC_GIT_URL = "https://github.com/dfinity/ic.git"


def week_of(now: dt.datetime) -> dt.date | None:
    """The Thursday whose request window (Thursday to Friday CLOSE_HOUR_UTC) holds `now`."""
    if now.weekday() == 3:
        return now.date()
    if now.weekday() == 4 and now.hour < CLOSE_HOUR_UTC:
        return now.date() - dt.timedelta(days=1)
    return None


def last_thursday(day: dt.date) -> dt.date:
    """The latest Thursday on or before `day`."""
    return day - dt.timedelta(days=(day.weekday() - 3) % 7)


# Each answer ends with the id of the reply it answers, so the thread itself
# records which replies are answered (crashes, lost state, deleted replies).
ANSWER_REF_RE = re.compile(r"\(re ([A-Za-z0-9-]+)\)\s*\Z")


def answer_ref(reply_id: str) -> str:
    return f"(re {reply_id})"


def answered_ids(bot_texts: Iterable[str]) -> set[str]:
    """The reply ids named by the bot's answers in a thread."""
    found: set[str] = set()
    for text in bot_texts:
        m = ANSWER_REF_RE.search(text)
        if m:
            found.add(m.group(1))
    return found


def closes_at(week: dt.date) -> dt.datetime:
    """When the request window of the week starting on Thursday `week` closes."""
    friday = week + dt.timedelta(days=1)
    return dt.datetime(friday.year, friday.month, friday.day, CLOSE_HOUR_UTC, tzinfo=dt.timezone.utc)


def rc_in_question(text: str) -> str | None:
    """The release candidate named in one of the bot's weekly questions."""
    m = re.match(re.escape(QUESTION_PREFIX) + r" \((rc--[A-Za-z0-9_.-]+)\)", text)
    return m.group(1) if m else None


def question_text(rc: str) -> str:
    return (f"{QUESTION_PREFIX} ({rc}). Does anyone need a feature build? Reply in this "
            f"thread with the dfinity/ic PR by Friday {CLOSE_HOUR_UTC:02d}:00 UTC, and I'll tell you whether "
            "it's already in this release candidate.")


def pr_numbers(text: str) -> list[int]:
    """dfinity/ic PR numbers named in a message, in order, without repeats."""
    found: list[int] = []
    for m in PR_RE.finditer(text or ""):
        n = int(m.group(1) or m.group(2))
        if n not in found:
            found.append(n)
    return found[:MAX_PRS_PER_REPLY]


def plain(text: str, limit: int = 80) -> str:
    """A GitHub title fit to quote: one line, no @ (no pings), bounded."""
    one_line = " ".join(str(text).split()).replace("@", "")
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status, when GitHub answered


def git_ls_remote(url: str, pattern: str) -> str:
    """`git ls-remote --heads url pattern`; raises on failure."""
    proc = subprocess.run(["git", "ls-remote", "--heads", url, pattern],
                          capture_output=True, text=True, timeout=60, check=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return proc.stdout


class GitHub:
    """Calls to the GitHub REST API. Reads work without a token; writes need one."""

    def __init__(self, token: str | None = None,
                 opener: Callable[..., Any] = urllib.request.urlopen,
                 ls_remote: Callable[[str, str], str] | None = None) -> None:
        self.token = token if token is not None else (os.environ.get("GITHUB_TOKEN") or None)
        self.opener = opener
        self.ls_remote = ls_remote or git_ls_remote

    def get(self, path: str) -> Any:
        """GET; None when GitHub answers 404."""
        try:
            return self.send("GET", path)
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise

    def send(self, method: str, path: str, body: Any = None) -> Any:
        """One API call; raises GitHubError, with the HTTP status when there is one."""
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(GITHUB_API + path, data=data, method=method, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "dfinity-dre-release-bot",
            **({"Content-Type": "application/json"} if data is not None else {}),
            **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
        })
        try:
            with self.opener(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            exc.close()
            raise GitHubError(f"GitHub {method} {path.split('?')[0]}: HTTP {exc.code}", exc.code) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            # Includes a truncated body (http.client.IncompleteRead) and timeouts.
            raise GitHubError(f"GitHub {method} {path.split('?')[0]}: {type(exc).__name__}") from exc

    def rc_tip(self, rc: str) -> str | None:
        """The commit at the tip of release candidate branch `rc`, or None if there's no such branch."""
        try:
            out = self.ls_remote(IC_GIT_URL, rc)
            for line in out.splitlines():
                sha, _, name = line.partition("\t")
                if name == f"refs/heads/{rc}":
                    return sha
            return None
        except (OSError, subprocess.SubprocessError):
            found = self.get(f"{IC_REPO}/git/ref/heads/{rc}")
            return str(found["object"]["sha"]) if found else None

    def rc_branches(self, day: dt.date) -> list[str]:
        """Every branch named rc--<day>_*, sorted: the day's release candidates and their feature builds.

        Asks git first: `git ls-remote` doesn't count against the GitHub API's
        rate limit, which the cluster shares with other workloads. Falls back
        to the API when git isn't available or fails.
        """
        pattern = f"rc--{day.isoformat()}_*"
        try:
            out = self.ls_remote(IC_GIT_URL, pattern)
            return sorted(line.split("\t", 1)[1].removeprefix("refs/heads/")
                          for line in out.splitlines() if "\t" in line)
        except (OSError, subprocess.SubprocessError):
            refs = self.get(f"{IC_REPO}/git/matching-refs/heads/rc--{day.isoformat()}_") or []
            return sorted(str(r["ref"]).removeprefix("refs/heads/") for r in refs)

    def rc_branch(self, day: dt.date) -> str | None:
        """The release candidate cut on `day` (the earliest, if several), or None yet."""
        names = self.rc_branches(day)
        return names[0] if names else None

    def pr_status(self, number: int, rc: str) -> str:
        """One sentence: is PR `number` in release candidate `rc`?"""
        pr = self.get(f"{IC_REPO}/pulls/{number}")
        if pr is None:
            return f"#{number}: there's no such PR in dfinity/ic."
        name = f"#{number} ({plain(pr.get('title', ''))})"
        if pr.get("merged"):
            cmp = self.get(f"{IC_REPO}/compare/{rc}...{pr['merge_commit_sha']}")
            if cmp is None:
                # The RC or the merge commit couldn't be resolved: don't guess.
                raise GitHubError(f"GitHub could not compare {rc} with #{number}'s merge commit")
            status = cmp.get("status")
            if status in ("identical", "behind"):
                return f"{name} is already in {rc}: no feature build needed."
            if status == "ahead":
                return (f"{name} was merged after the cut, so it isn't in {rc}: it ships next "
                        "week, or needs a feature build this week.")
            # "diverged" (the RC has its own commits) or anything else: it isn't
            # in the RC, but when it was merged relative to the cut isn't known.
            return (f"{name} is merged but isn't in {rc}: it needs a feature build to ship "
                    "this week.")
        if pr.get("state") == "open":
            return f"{name} is still open, so it isn't in {rc}: it would need a feature build."
        return f"{name} was closed without being merged."


def answer_text(message_text: str, rc: str, github: GitHub) -> str:
    """The bot's answer to one reply in the weekly thread."""
    numbers = pr_numbers(message_text)
    if not numbers:
        return NO_PR_TEXT
    lines = []
    for n in numbers:
        try:
            lines.append(github.pr_status(n, rc))
        except GitHubError:
            # GitHub unreachable or rate-limited: say so rather than stay silent.
            lines.append(f"#{n}: I couldn't check it on GitHub just now; DRE will look at it.")
    return " ".join(lines + [NEXT_STEP_TEXT])
