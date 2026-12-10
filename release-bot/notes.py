"""This week's release notes PRs: merged on Friday, so the release is proposed.

The release controller drafts each version's release notes and opens a PR in
dfinity/dre that adds them (author sa-github-api, title "chore(release): Elect
version <commit> as <GuestOS|HostOS> candidate for rollout"). Merging that PR
is what makes the release controller submit the NNS proposal. DRE merged them
by hand; the bot merges the ones for this week's versions from Friday, once
their checks pass.

A PR is merged only if it is exactly that: opened by the release controller,
for a version listed under this week's release candidate in release-index.yaml
on main, adding that version's notes file and nothing else, with every check
passed. Anything else is left to DRE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from release import DRE_REPO
from weekly import GitHub, GitHubError

AUTHOR = "sa-github-api"
TITLE_RE = re.compile(r"^chore\(release\): Elect version ([0-9a-f]{40}) as (GuestOS|HostOS) candidate for rollout$")
NOTES_DIRS = {"GuestOS": "replica-releases", "HostOS": "hostos-releases"}
PASSED = frozenset({"success", "skipped", "neutral"})
VERSION_RE = re.compile(r"^        version: ([0-9a-f]{40})\s*$")


def week_versions(index_text: str, rc: str) -> list[str]:
    """The versions listed under `rc` in release-index.yaml, base first. Empty if it isn't listed."""
    versions: list[str] = []
    inside = False
    for line in index_text.splitlines():
        if line.startswith("  - rc_name:"):
            inside = line.split(":", 1)[1].strip() == rc
            continue
        if inside and line and not line.startswith(" "):
            break  # the next top-level key
        m = VERSION_RE.match(line) if inside else None
        if m:
            versions.append(m.group(1))
    return versions


def expected(versions: list[str]) -> list[tuple[str, str]]:
    """The notes the week needs: GuestOS for every version, HostOS for base (the reconciler's rule)."""
    return [(v, "GuestOS") for v in versions] + ([(versions[0], "HostOS")] if versions else [])


@dataclass(frozen=True)
class NotesPR:
    number: int
    url: str
    version: str
    os_kind: str
    head_sha: str

    @property
    def path(self) -> str:
        return f"{NOTES_DIRS[self.os_kind]}/{self.version}.md"


# The bot's own branches (the base PR, the open tools' PRs): never the release controller's notes.
BOT_BRANCHES = "release-bot/"


def open_notes_prs(gh: GitHub) -> list[NotesPR]:
    """The release controller's open notes PRs against main."""
    rows = gh.get(f"{DRE_REPO}/pulls?state=open&base=main&per_page=100") or []
    found = []
    for p in rows:
        m = TITLE_RE.match(str(p.get("title", "")))
        if not m or (p.get("user") or {}).get("login") != AUTHOR:
            continue
        if str((p.get("head") or {}).get("ref", "")).startswith(BOT_BRANCHES):
            continue  # opened by the bot itself (act.py), whatever its title: never merged without approval
        found.append(NotesPR(int(p["number"]), str(p["html_url"]), m.group(1), m.group(2),
                             str((p.get("head") or {}).get("sha", ""))))
    return found


def published(gh: GitHub, version: str, os_kind: str) -> bool:
    """Are `version`'s notes for `os_kind` on main already (its PR merged)?"""
    return gh.get(f"{DRE_REPO}/contents/{NOTES_DIRS[os_kind]}/{version}.md?ref=main") is not None


def readiness(gh: GitHub, pr: NotesPR) -> str:
    """"ready", "waiting" (checks still running), "failed" (a check failed) or "unexpected" (more than its notes)."""
    files = gh.get(f"{DRE_REPO}/pulls/{pr.number}/files?per_page=10") or []
    if [(f.get("filename"), f.get("status")) for f in files] != [(pr.path, "added")]:
        return "unexpected"
    runs = (gh.get(f"{DRE_REPO}/commits/{pr.head_sha}/check-runs?per_page=100") or {}).get("check_runs") or []
    if not runs or any(r.get("status") != "completed" for r in runs):
        return "waiting"  # no checks yet: CI hasn't started
    if any(r.get("conclusion") not in PASSED for r in runs):
        return "failed"
    status: dict[str, Any] = gh.get(f"{DRE_REPO}/commits/{pr.head_sha}/status") or {}
    if status.get("total_count"):
        if status.get("state") == "pending":
            return "waiting"
        if status.get("state") != "success":
            return "failed"
    return "ready"


def merge(gh: GitHub, pr: NotesPR) -> bool:
    """Squash-merge `pr` at the commit that was checked. False if GitHub refuses (it moved, or can't merge)."""
    try:
        res = gh.send("PUT", f"{DRE_REPO}/pulls/{pr.number}/merge", {"merge_method": "squash", "sha": pr.head_sha})
    except GitHubError as exc:
        if exc.status in (405, 409, 422):  # not mergeable, or the head moved since the checks
            return False
        raise
    return isinstance(res, dict) and bool(res.get("merged"))


def merged_text(pr: NotesPR) -> str:
    return (f"I merged the {pr.os_kind} release notes for {pr.version[:8]} ({pr.url}). "
            "The release controller submits the proposal next.")


def refused_text(pr: NotesPR, state: str) -> str:
    why = "a check failed on it" if state == "failed" else "it changes more than its notes file"
    return f"I'm not merging the {pr.os_kind} release notes PR {pr.url}: {why}. DRE please take a look."
