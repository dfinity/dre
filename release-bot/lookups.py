"""Read-only lookups the AI can ask for while it works out its answer to DRE.

think.py offers them to the AI as tools, and release_bot.py runs the ones it
asks for and hands back the results, until the AI answers. Every lookup only
reads: release-index.yaml, the release notes PRs, Release Testing and PRs on
GitHub, and the NNS's public list of proposals. None can change anything,
whatever the AI asks for.

Results are short JSON built from structured fields. PR titles are cut short
and the proposals' summaries are left out, so little text written by others
reaches the AI, and what does is data to it, never an instruction.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable

import notes
import release
import rollouts
import weekly

# The ICP dashboard's public API: the NNS proposals, as the dashboard shows them.
NNS_PROPOSALS = "https://ic-api.internetcomputer.org/api/v3/proposals"
PROPOSAL_PAGE = "https://dashboard.internetcomputer.org/proposal/"
ELECTION_TOPIC = "TOPIC_IC_OS_VERSION_ELECTION"
MAX_RESULT_CHARS = 4000
MAX_PER_STEP = 6  # lookups run for one AI call; any more are answered "not looked up"
MAX_VERSIONS = 6
MAX_PRS = 10
HEX_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
RC_RE = re.compile(r"^rc--\d{4}-\d{2}-\d{2}_\d{2}-\d{2}(-[a-z0-9-]+)?\Z")
NAME_RE = re.compile(r"^\s*- name:\s*(\S+)\s*$")
VERSION_RE = re.compile(r"^\s*version:\s*([0-9a-f]{40})\s*$")
CHECKS = {
    "ready": "all checks passed",
    "waiting": "checks still running",
    "failed": "a check failed",
    "unexpected": "changes more than its notes file",
}

RC_PROPERTY = {"type": "string", "description": "a release candidate branch, e.g. rc--2026-12-03_11-52; "
                                               "omit for this week's"}
TOOLS: list[dict[str, Any]] = [
    {
        "name": "nns_proposals",
        "description": "The NNS proposals that elect IC OS versions (GuestOS and HostOS), newest first: "
                       "number, status (OPEN, ADOPTED, EXECUTED, REJECTED or FAILED), when it was "
                       "submitted, decided and executed, the votes so far and its link. Use it for any "
                       "question about proposals: submitted yet, adopted, executed.",
        "input_schema": {
            "type": "object",
            "properties": {"versions": {"type": "array", "items": {"type": "string"},
                                        "description": "commit hashes (7 to 40 characters) to look for; "
                                                       "omit for the latest proposals"}},
        },
    },
    {
        "name": "release_index",
        "description": "release-index.yaml on dre's main branch: the newest release candidates listed, "
                       "and the versions (base and feature builds) listed for one of them. Airflow "
                       "computes Sunday's rollout from this file.",
        "input_schema": {"type": "object", "properties": {"rc": RC_PROPERTY}},
    },
    {
        "name": "release_notes",
        "description": "The release notes the week needs (GuestOS for every version, HostOS for base) "
                       "and where each stands: merged, an open PR and its checks, or no PR yet. A merged "
                       "notes PR makes the release controller submit that version's election proposal.",
        "input_schema": {"type": "object", "properties": {"rc": RC_PROPERTY}},
    },
    {
        "name": "release_testing",
        "description": "The latest Release Testing run on a release candidate branch in dfinity/ic: "
                       "green, red, running or none, and whether it tested the branch's tip.",
        "input_schema": {"type": "object", "properties": {"rc": RC_PROPERTY}},
    },
    {
        "name": "rc_branches",
        "description": "The rc-- branches cut in dfinity/ic on a day: the release candidates, and "
                       "feature builds (with a suffix).",
        "input_schema": {"type": "object", "properties": {
            "date": {"type": "string", "description": "YYYY-MM-DD; omit for this week's Thursday"}}},
    },
    {
        "name": "ic_prs_in_rc",
        "description": "Whether dfinity/ic pull requests are in a release candidate.",
        "input_schema": {"type": "object", "required": ["prs"], "properties": {
            "prs": {"type": "array", "items": {"type": "integer"}, "description": "PR numbers"},
            "rc": RC_PROPERTY}},
    },
    {
        "name": "rollouts",
        "description": "The latest IC OS rollouts that Airflow runs (from the rollout dashboard), newest first: "
                       "state (preparing, waiting, upgrading_subnets, problem, complete, failed), the GuestOS "
                       "revision, and each batch's planned time and its subnets by state (waiting, proposing, "
                       "waiting_for_election, waiting_for_adoption, waiting_for_alerts_gone, complete, error). "
                       "Use it for anything about the rollout: what's upgraded, what's next, what's stuck.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "dre_pr",
        "description": "One dfinity/dre pull request (the base PR or a release notes PR, say): title, "
                       "state, whether it merged and when, and whether auto-merge is on.",
        "input_schema": {"type": "object", "required": ["number"], "properties": {
            "number": {"type": "integer"}}},
    },
]
NAMES = {t["name"] for t in TOOLS}


class LookupFailed(Exception):
    pass


def utc(seconds: Any) -> str | None:
    """'2026-12-04 10:02 UTC' for epoch seconds; None for 0 or nothing."""
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return None
    if s <= 0:
        return None
    return f"{dt.datetime.fromtimestamp(s, dt.timezone.utc):%Y-%m-%d %H:%M} UTC"


def share(part: Any, total: Any) -> str:
    try:
        return f"{100 * int(part) / int(total):.2f}%"
    except (TypeError, ValueError, ZeroDivisionError):
        return "?"


def proposal_row(p: dict[str, Any]) -> dict[str, Any]:
    """One election proposal, from the dashboard's fields; its free text left out."""
    payload = p.get("payload") or {}
    if "hostos_version_to_elect" in payload:
        os_kind, version = "HostOS", payload.get("hostos_version_to_elect")
    elif "replica_version_to_elect" in payload:
        os_kind, version = "GuestOS", payload.get("replica_version_to_elect")
    else:
        os_kind, version = "?", None  # unelects only, say
    number = p.get("proposal_id")
    tally = p.get("latest_tally") or {}
    row: dict[str, Any] = {
        "number": number,
        "os": os_kind,
        "version": str(version or ""),
        "status": p.get("status"),
        "submitted": utc(p.get("proposal_timestamp_seconds")),
        "votes": f"yes {share(tally.get('yes'), tally.get('total'))}, "
                 f"no {share(tally.get('no'), tally.get('total'))} of all voting power",
        "link": f"{PROPOSAL_PAGE}{number}",
    }
    for key, field in (("decided", "decided_timestamp_seconds"), ("executed", "executed_timestamp_seconds"),
                       ("failed", "failed_timestamp_seconds")):
        when = utc(p.get(field))
        if when:
            row[key] = when
    if p.get("status") == "OPEN":
        row["deadline"] = utc(p.get("deadline_timestamp_seconds"))
    if p.get("failure_reason"):
        row["failure_reason"] = weekly.plain(str(p.get("failure_reason")), 160)
    return row


def entry_versions(index_text: str, rc: str) -> list[dict[str, str]]:
    """The named versions listed under `rc` in release-index.yaml: [{name, version}], base first."""
    out: list[dict[str, str]] = []
    inside = False
    name = ""
    for line in index_text.splitlines():
        if line.startswith("  - rc_name:"):
            inside = line.split(":", 1)[1].strip() == rc
            continue
        if not inside:
            continue
        if line and not line.startswith(" "):
            break  # the next top-level key
        m = NAME_RE.match(line)
        if m:
            name = m.group(1)
            continue
        v = VERSION_RE.match(line)
        if v and name:
            out.append({"name": name, "version": v.group(1)})
            name = ""
    return out


class Lookups:
    """Runs the lookups the AI asks for, for one week (`rc`, `week`: its Thursday, YYYY-MM-DD)."""

    def __init__(self, github: weekly.GitHub, rc: str = "", week: str = "",
                 opener: Callable[..., Any] = urllib.request.urlopen,
                 now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)) -> None:
        self.github = github
        self.rc = rc
        self.week = week
        self.opener = opener
        self.now = now

    def run(self, name: str, args: Any) -> tuple[str, bool]:
        """(result, failed). Never raises: a lookup that fails is reported to the AI as failed."""
        if name not in NAMES:
            return f"There's no lookup named {weekly.plain(str(name), 40)!r}.", True
        try:
            out = getattr(self, name)(args if isinstance(args, dict) else {})
        except Exception as exc:  # GitHub, the NNS API or the AI's arguments: say so, don't crash the turn
            return f"The lookup failed: {weekly.plain(str(exc), 200)}", True
        text = json.dumps(out, separators=(",", ":"))
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + " (cut short)"
        return text, False

    def rc_of(self, args: dict[str, Any]) -> str:
        rc = str(args.get("rc") or self.rc or "")
        if rc and not RC_RE.match(rc):
            raise ValueError(f"not a release candidate branch: {weekly.plain(rc, 60)}")
        if not rc:
            raise ValueError("there's no release candidate for this week yet")
        return rc

    def fetch_json(self, url: str) -> Any:
        req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "dfinity-dre-release-bot"})
        try:
            with self.opener(req, timeout=20) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            exc.close()
            raise LookupFailed(f"the NNS proposal list answered HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            raise LookupFailed(f"couldn't read the NNS proposal list ({type(exc).__name__})") from exc

    def nns_proposals(self, args: dict[str, Any]) -> dict[str, Any]:
        wanted = [str(v).lower() for v in args.get("versions") or [] if HEX_RE.match(str(v).lower())]
        wanted = wanted[:MAX_VERSIONS]
        limit = 50 if wanted else 8
        data = self.fetch_json(f"{NNS_PROPOSALS}?include_topic={ELECTION_TOPIC}&limit={limit}")
        rows = [proposal_row(p) for p in (data or {}).get("data") or [] if isinstance(p, dict)]
        if not wanted:
            return {"proposals": rows}
        rows = [r for r in rows if any(r["version"].startswith(v) for v in wanted)]
        missing = [v for v in wanted if not any(r["version"].startswith(v) for r in rows)]
        return {"proposals": rows, "no_proposal_found_for": missing,
                "searched": f"the latest {limit} election proposals"}

    def registered_rc(self, index_text: str) -> str:
        """This week's release candidate as release-index.yaml lists it, as the notes step finds it.

        DRE may cut another the same day and register that one; the bot's own
        record can still name the morning's (with the base step off, say). So:
        the first of the day's cuts that the index lists, else the recorded one.
        """
        if not self.rc:
            raise ValueError("there's no release candidate for this week yet")
        cuts: set[str] = set()
        if DATE_RE.match(self.week):
            day = dt.date.fromisoformat(self.week)
            cuts = {c for c in self.github.rc_branches(day) if release.PLAIN_RC_RE.match(c)}
        return next((c for c in sorted(cuts | {self.rc}) if release.registered(index_text, c)), self.rc)

    def week_rc(self, args: dict[str, Any], index_text: str) -> str:
        """The release candidate the AI named, else this week's registered one."""
        return self.rc_of(args) if args.get("rc") else self.registered_rc(index_text)

    def release_index(self, args: dict[str, Any]) -> dict[str, Any]:
        text = release.read_index(self.github, "main")[0]
        out: dict[str, Any] = {"newest_listed": release.RC_NAME_RE.findall(text)[:3]}
        if args.get("rc") or self.rc:
            rc = self.week_rc(args, text)
            out["rc"] = rc
            out["listed"] = release.registered(text, rc)
            out["versions"] = entry_versions(text, rc)
        return out

    def release_notes(self, args: dict[str, Any]) -> dict[str, Any]:
        text = release.read_index(self.github, "main")[0]
        rc = self.week_rc(args, text)
        versions = notes.week_versions(text, rc)
        if not versions:
            return {"rc": rc, "notes": [], "why": "it isn't in release-index.yaml on main yet, so no notes "
                                                  "are due yet"}
        open_prs = {(p.version, p.os_kind): p for p in notes.open_notes_prs(self.github)}
        rows: list[dict[str, Any]] = []
        for version, os_kind in notes.expected(versions):
            row: dict[str, Any] = {"os": os_kind, "version": version}
            pr = open_prs.get((version, os_kind))
            if pr:
                state = notes.readiness(self.github, pr)
                row.update({"state": "open PR", "pr": pr.url, "checks": CHECKS.get(state, state)})
            elif notes.published(self.github, version, os_kind):
                row["state"] = "merged"
            else:
                row["state"] = "no PR yet"
            rows.append(row)
        return {"rc": rc, "notes": rows}

    def release_testing(self, args: dict[str, Any]) -> dict[str, Any]:
        rc = self.rc_of(args)
        t = release.release_testing(self.github, rc)
        tip = self.github.rc_tip(rc)
        return {"rc": rc, "state": t.state, "tested_commit": t.sha, "branch_tip": tip,
                "tested_the_tip": bool(t.sha) and t.sha == tip, "run": t.url}

    def rc_branches(self, args: dict[str, Any]) -> dict[str, Any]:
        day = str(args.get("date") or self.week or "")
        if not DATE_RE.match(day):
            raise ValueError("the date must be YYYY-MM-DD")
        return {"date": day, "branches": self.github.rc_branches(dt.date.fromisoformat(day))}

    def ic_prs_in_rc(self, args: dict[str, Any]) -> dict[str, Any]:
        rc = self.rc_of(args)
        numbers = [n for n in args.get("prs") or [] if isinstance(n, int) and not isinstance(n, bool) and n > 0]
        if not numbers:
            raise ValueError("no PR numbers given")
        answers = []
        for n in numbers[:MAX_PRS]:
            try:
                answers.append(self.github.pr_status(n, rc))
            except weekly.GitHubError:
                answers.append(f"#{n}: couldn't check it on GitHub just now.")
        return {"rc": rc, "prs": answers}

    def rollouts(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"rollouts": rollouts.summary(rollouts.fetch(self.opener), self.now())}

    def dre_pr(self, args: dict[str, Any]) -> dict[str, Any]:
        n = args.get("number")
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            raise ValueError("needs a PR number")
        pr = self.github.get(f"{release.DRE_REPO}/pulls/{n}")
        if pr is None:
            return {"number": n, "found": False}
        return {"number": n, "title": weekly.plain(str(pr.get("title", "")), 100),
                "author": (pr.get("user") or {}).get("login"), "state": pr.get("state"),
                "merged": bool(pr.get("merged")), "merged_at": pr.get("merged_at"),
                "auto_merge": pr.get("auto_merge") is not None, "link": pr.get("html_url")}
