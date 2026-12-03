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


def registered(index_text: str, rc: str) -> bool:
    """Is `rc` already listed in release-index.yaml?"""
    return rc in RC_NAME_RE.findall(index_text)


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


def read_index(gh: GitHub, ref: str = "main") -> tuple[str, str]:
    """release-index.yaml at `ref`: (its text, its blob sha)."""
    data = gh.get(f"{DRE_REPO}/contents/{INDEX}?ref={ref}")
    if not data:
        raise GitHubError(f"{INDEX} not found at {ref}")
    return base64.b64decode(data["content"]).decode(), str(data["sha"])


def index_lists(gh: GitHub, rc: str) -> bool:
    """Does release-index.yaml on main already list `rc`?"""
    return registered(read_index(gh)[0], rc)


def open_base_pr(gh: GitHub, rc: str, sha: str, testing_url: str) -> str:
    """Open the PR adding `rc`'s base to release-index.yaml, with auto-merge. Returns its URL.

    Safe to run again: an existing PR for the same branch is returned as is,
    and a branch left by an interrupted run is reused. Returns "" when main
    already lists `rc` (someone registered it by hand).
    """
    branch = BRANCH_PREFIX + rc
    existing = gh.get(f"{DRE_REPO}/pulls?head=dfinity:{branch}&state=all&per_page=1") or []
    if existing:
        return str(existing[0]["html_url"])
    if index_lists(gh, rc):
        return ""
    main = gh.get(f"{DRE_REPO}/git/ref/heads/main")
    if not main:
        raise GitHubError("dfinity/dre has no main branch")
    try:
        gh.send("POST", f"{DRE_REPO}/git/refs", {"ref": f"refs/heads/{branch}", "sha": main["object"]["sha"]})
    except GitHubError as exc:
        if exc.status != 422:  # 422: the branch exists, from an earlier try
            raise
    text, blob = read_index(gh, branch)
    if not registered(text, rc):
        gh.send("PUT", f"{DRE_REPO}/contents/{INDEX}", {
            "message": f"Add new release entry for {rc}",
            "content": base64.b64encode(with_base(text, rc, sha).encode()).decode(),
            "sha": blob,
            "branch": branch,
        })
    pr = gh.send("POST", f"{DRE_REPO}/pulls", {
        "title": f"Add new release entry for {rc}",
        "head": branch,
        "base": "main",
        "body": (f"Release Testing passed on `{rc}` at `{sha}` ({testing_url}).\n\n"
                 "Opened by the Release Agent; it merges once CI passes. The release "
                 "controller then drafts the release notes."),
    })
    try:
        gh.send("POST", "graphql", {
            "query": "mutation($id: ID!) { enablePullRequestAutoMerge("
                     "input: {pullRequestId: $id, mergeMethod: SQUASH}) { clientMutationId } }",
            "variables": {"id": pr["node_id"]},
        })
    except GitHubError:
        pass  # the PR is open either way; DRE can merge it
    return str(pr["html_url"])


def red_text(rc: str, t: Testing) -> str:
    return (f"Release Testing failed on {rc} ({t.url}), so I'm not adding base to "
            "release-index.yaml yet. I'll add it as soon as a run passes on the branch's tip.")


def ready_text(rc: str, sha: str) -> str:
    return (f"Release Testing passed on {rc}: base ({sha[:8]}) is ready for release-index.yaml. "
            "I can't open the PR myself yet (no GitHub token), so DRE please add it.")


def registered_text(rc: str, sha: str, url: str) -> str:
    return (f"Release Testing passed on {rc}: I opened {url} to add base ({sha[:8]}) to "
            "release-index.yaml. It merges once CI passes; the release controller takes it from there.")
