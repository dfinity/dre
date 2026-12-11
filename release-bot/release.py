"""This week's base release: add the release candidate to release-index.yaml once
Release Testing passes on it.

Release Testing is dfinity/ic's release-testing.yml workflow, run on the RC
branch. Only its latest run counts, and only for the commit at the branch's tip:
a new commit on the branch starts a new run. A green run is what DRE waits for
before registering the release by hand; the release controller takes it from
there (release notes, then proposals once the notes PR merges).

Writing to dfinity/dre needs a GitHub token with contents and pull-request write
access. Without one, the bot only says when base is ready.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
from dataclasses import dataclass

from weekly import GitHub, GitHubError, IC_REPO

WORKFLOW = "release-testing.yml"
DRE_REPO = "repos/dfinity/dre"
INDEX = "release-index.yaml"
BRANCH_PREFIX = "release-bot/base-"

RC_NAME_RE = re.compile(r"^\s*- rc_name:\s*(\S+)\s*$", re.M)
RELEASES_RE = re.compile(r"^releases:[ \t]*\n", re.M)
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
# A release candidate's own branch; feature builds add a suffix (rc--2026-11-20_03-19-enable-heap-limits).
PLAIN_RC_RE = re.compile(r"^rc--\d{4}-\d{2}-\d{2}_\d{2}-\d{2}\Z")


@dataclass(frozen=True)
class Testing:
    """The latest Release Testing run on a release candidate branch."""

    state: str  # "green", "red", "running" or "none" (no run yet)
    sha: str = ""  # the commit it tested
    run: str = ""  # run id and attempt, e.g. "47027813732/3"
    url: str = ""


def release_testing(gh: GitHub, rc: str) -> Testing:
    runs = gh.get(f"{IC_REPO}/actions/workflows/{WORKFLOW}/runs?branch={rc}&per_page=1") or {}
    rows = runs.get("workflow_runs") or []
    if not rows:
        return Testing("none")
    r = rows[0]
    if r.get("status") != "completed":
        state = "running"
    else:
        state = "green" if r.get("conclusion") == "success" else "red"
    return Testing(state, str(r.get("head_sha", "")), f"{r.get('id', '')}/{r.get('run_attempt', 1)}",
                   str(r.get("html_url", "")))


def tip_testing(gh: GitHub, rc: str) -> Testing:
    """Release Testing on `rc`, counted green only if it tested the branch's tip."""
    t = release_testing(gh, rc)
    if t.state == "green" and t.sha != gh.rc_tip(rc):
        return Testing("running", t.sha, t.run, t.url)  # the tip moved on: wait for its run
    return t


def week_testing(gh: GitHub, rc: str, branches: list[str]) -> tuple[str, Testing]:
    """Which of the day's release candidates to release, and its Release Testing.

    When Release Testing fails on the morning's release candidate, DRE cuts
    another one the same day (rc--2026-12-03_11-52 after rc--2026-12-03_03-27).
    The first, in cut order, that passed at its tip is the one to release;
    with none passed yet, the latest cut is the one being worked on. `rc` is
    the one the week's question named; `branches` are the day's rc-- branches
    (feature builds, with a suffix, are left out).
    """
    rcs = sorted({b for b in branches if PLAIN_RC_RE.match(b)} | {rc})
    latest = (rc, Testing("none"))
    for name in rcs:
        t = tip_testing(gh, name)
        if t.state == "green":
            return name, t
        latest = (name, t)
    return latest


def listed_rc(gh: GitHub, rcs: list[str]) -> str | None:
    """The first of `rcs` that release-index.yaml on main lists, if any."""
    text = read_index(gh, "main")[0]
    return next((rc for rc in rcs if registered(text, rc)), None)


def registered(index_text: str, rc: str) -> bool:
    """Is `rc` already listed in release-index.yaml?"""
    return rc in RC_NAME_RE.findall(index_text)


def rc_day(rc: str) -> dt.date | None:
    """The day a plain release candidate was cut (rc--YYYY-MM-DD_HH-MM), else None."""
    if not PLAIN_RC_RE.match(rc):
        return None
    try:
        return dt.date.fromisoformat(rc[4:14])
    except ValueError:
        return None


def week_rc(index_text: str, week: dt.date, cuts: list[str], rc: str) -> str:
    """The week's release candidate as release-index.yaml lists it.

    The first of Thursday's cuts (and `rc`, the one the bot recorded) that the
    index lists. Else the newest one the index lists that was cut later that
    week: DRE may drop Thursday's and register a later cut instead. Else `rc`.
    """
    listed = RC_NAME_RE.findall(index_text)
    first = next((c for c in sorted(set(cuts) | {rc}) if c in listed), None)
    if first:
        return first
    later = [c for c in listed if (d := rc_day(c)) and week < d < week + dt.timedelta(days=7)]
    return max(later) if later else rc


BUILD_NAME_RE = re.compile(r"^      - name: ([a-z0-9-]{1,41})\s*$")
BUILD_VERSION_RE = re.compile(r"^        version: ([0-9a-f]{40})\s*$")


def week_builds(index_text: str, rc: str) -> list[tuple[str, str]]:
    """(name, commit) of each version release-index.yaml lists under `rc`, base first. Empty if it isn't listed."""
    builds: list[tuple[str, str]] = []
    inside, name = False, ""
    for line in index_text.splitlines():
        if line.startswith("  - rc_name:"):
            inside = line.split(":", 1)[1].strip() == rc
            name = ""
            continue
        if inside and line and not line.startswith(" "):
            break  # the next top-level key
        if not inside:
            continue
        m = BUILD_NAME_RE.match(line)
        if m:
            name = m.group(1)
            continue
        m = BUILD_VERSION_RE.match(line)
        if m and name:
            builds.append((name, m.group(1)))
            name = ""
    return builds


def with_base(index_text: str, rc: str, sha: str) -> str:
    """release-index.yaml with `rc`'s base version added at the top of `releases:`.

    A text edit, not a YAML round trip: the file's comments and layout stay as they are.
    """
    if not SHA_RE.match(sha):
        raise ValueError(f"not a full commit hash: {sha!r}")
    m = RELEASES_RE.search(index_text)
    if not m:
        raise ValueError("release-index.yaml has no top-level `releases:` list")
    entry = (f"  - rc_name: {rc}\n"
             "    versions:\n"
             "      - name: base\n"
             f"        version: {sha}\n")
    return index_text[:m.end()] + entry + index_text[m.end():]


def read_index(gh: GitHub, ref: str) -> tuple[str, str]:
    """release-index.yaml at `ref`: (its text, its blob sha)."""
    data = gh.get(f"{DRE_REPO}/contents/{INDEX}?ref={ref}")
    if not data:
        raise GitHubError(f"{INDEX} not found at {ref}")
    return base64.b64decode(data["content"]).decode(), str(data["sha"])


@dataclass(frozen=True)
class BasePR:
    """Where the PR adding base stands."""

    state: str  # "opened" (just now), "open", "merged", "closed" (without merging) or "listed"
    url: str = ""
    auto_merge: bool = False  # whether GitHub took auto-merge on (asked for "opened" and "open")


AUTO_MERGE = ("mutation($id: ID!) { enablePullRequestAutoMerge("
              "input: {pullRequestId: $id, mergeMethod: SQUASH}) { clientMutationId } }")
NO_AUTO_MERGE = ("mutation($id: ID!) { disablePullRequestAutoMerge("
                 "input: {pullRequestId: $id}) { clientMutationId } }")
# The four lines the bot writes, and nothing more in that entry: a field or a
# version DRE added below them makes the entry theirs.
OUR_ENTRY_RE = (r"^  - rc_name: {rc}\n    versions:\n      - name: base\n        version: [0-9a-f]{{40}}\n"
                r"(?!        |      - )")


def pr_body(rc: str, sha: str, testing_url: str) -> str:
    return (f"Release Testing passed on `{rc}` at `{sha}` ({testing_url}).\n\n"
            "Opened by the Release Agent; it merges once CI passes. The release "
            "controller then drafts the release notes.")


def with_entry(text: str, rc: str, sha: str) -> str:
    """`text` with `rc`'s base at `sha`: added, or the bot's own entry moved to `sha`.

    An entry for `rc` the bot didn't write (DRE edited the branch) is left as is.
    """
    ours = re.compile(OUR_ENTRY_RE.format(rc=re.escape(rc)), re.M)
    if ours.search(text):
        return ours.sub(f"  - rc_name: {rc}\n    versions:\n      - name: base\n        version: {sha}\n",
                        text, count=1)
    return text if registered(text, rc) else with_base(text, rc, sha)


def open_base_pr(gh: GitHub, rc: str, sha: str, testing_url: str, auto_merge: bool = True) -> BasePR:
    """Make sure a PR adds `rc`'s base at `sha` to release-index.yaml, with auto-merge when asked.

    Safe to run again. A merged PR is done; one closed without merging is left
    alone (DRE closed it: the bot doesn't reopen it); an open one, or a branch
    left by an interrupted try, is brought to `sha`, its own entry only, and
    gets auto-merge. A new branch starts from main's commit read first, and the
    index is read at that same commit, so a concurrent edit is never undone.
    Returns "listed" when main already lists `rc` (registered by hand).
    """
    branch = BRANCH_PREFIX + rc
    existing = gh.get(f"{DRE_REPO}/pulls?head=dfinity:{branch}&state=all&per_page=1") or []
    if existing:
        pr = existing[0]
        if pr.get("merged_at"):
            return BasePR("merged", str(pr["html_url"]))
        if pr.get("state") != "open":
            return BasePR("closed", str(pr["html_url"]))
    else:
        main = gh.get(f"{DRE_REPO}/git/ref/heads/main")
        if not main:
            raise GitHubError("dfinity/dre has no main branch")
        main_sha = str(main["object"]["sha"])
        if registered(read_index(gh, main_sha)[0], rc):
            return BasePR("listed")
        try:
            gh.send("POST", f"{DRE_REPO}/git/refs", {"ref": f"refs/heads/{branch}", "sha": main_sha})
        except GitHubError as exc:
            if exc.status != 422:  # 422: the branch exists, from an interrupted try
                raise
    text, blob = read_index(gh, branch)
    desired = with_entry(text, rc, sha)
    if desired != text:
        gh.send("PUT", f"{DRE_REPO}/contents/{INDEX}", {
            "message": f"Add new release entry for {rc}",
            "content": base64.b64encode(desired.encode()).decode(),
            "sha": blob,
            "branch": branch,
        })
    if existing:
        pr = existing[0]
        gh.send("PATCH", f"{DRE_REPO}/pulls/{pr['number']}", {"body": pr_body(rc, sha, testing_url)})
        merging = auto_merge and set_auto_merge(gh, str(pr["node_id"]), True)
        return BasePR("open", str(pr["html_url"]), merging)
    pr = gh.send("POST", f"{DRE_REPO}/pulls", {
        "title": f"Add new release entry for {rc}",
        "head": branch,
        "base": "main",
        "body": pr_body(rc, sha, testing_url),
    })
    merging = auto_merge and set_auto_merge(gh, str(pr["node_id"]), True)
    return BasePR("opened", str(pr["html_url"]), merging)


def set_auto_merge(gh: GitHub, node_id: str, on: bool) -> bool:
    """Turn auto-merge on or off for a PR. True only when GitHub says it's done.

    GraphQL answers HTTP 200 with an `errors` list when a mutation fails, so
    the answer itself is checked, not just the status.
    """
    field = "enablePullRequestAutoMerge" if on else "disablePullRequestAutoMerge"
    try:
        res = gh.send("POST", "graphql", {"query": AUTO_MERGE if on else NO_AUTO_MERGE, "variables": {"id": node_id}})
    except GitHubError:
        return False
    return isinstance(res, dict) and not res.get("errors") and bool((res.get("data") or {}).get(field))


def pr_merged(gh: GitHub, url: str) -> bool:
    """Has the base PR at `url` merged?"""
    number = url.rstrip("/").rsplit("/", 1)[-1]
    pr = gh.get(f"{DRE_REPO}/pulls/{number}") if number.isdigit() else None
    return bool(pr and pr.get("merged_at"))


def pr_auto_merge(gh: GitHub, url: str, on: bool) -> bool:
    """Auto-merge on or off for the base PR at `url`. False if it can't be done."""
    number = url.rstrip("/").rsplit("/", 1)[-1]
    pr = gh.get(f"{DRE_REPO}/pulls/{number}") if number.isdigit() else None
    if not pr or pr.get("state") != "open":
        return False
    return set_auto_merge(gh, str(pr["node_id"]), on)


def red_text(rc: str, t: Testing) -> str:
    return (f"Release Testing failed on {rc} ({t.url}), so I'm not adding base to "
            "release-index.yaml yet. I'll add it as soon as a run passes on the branch's tip.")


def ready_text(rc: str, sha: str) -> str:
    return (f"Release Testing passed on {rc}: base ({sha[:8]}) is ready for release-index.yaml. "
            "I can't open the PR myself yet (no GitHub token), so DRE please add it.")


def registered_text(rc: str, sha: str, url: str) -> str:
    return (f"Release Testing passed on {rc}: I opened {url} to add base ({sha[:8]}) to "
            "release-index.yaml. It merges once CI passes; the release controller takes it from there.")
