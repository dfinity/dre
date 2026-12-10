#!/usr/bin/env python3
import fnmatch
import functools
import logging
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import typing
from dataclasses import dataclass
from typing import Any

from util import resolve_binary

mydir = os.path.join(os.path.dirname(__file__))
if mydir not in sys.path:
    sys.path.append(mydir)

import markdown  # noqa: E402
from commit_annotation import (  # noqa: E402
    COMMIT_BELONGS,
    ChangeDeterminatorProtocol,
)
from const import (  # noqa: E402
    GUESTOS,
    HOSTOS,
    OsKind,
)
from git_repo import FileChange, GitRepo  # noqa: E402
from util import auto_progressbar_with_item_descriptions  # noqa: E402

_LOGGER = logging.getLogger(__name__)

COMMIT_HASH_LENGTH = 9

REPLICA_TEAMS = set(
    [
        "consensus-owners",
        "consensus",
        "core-protocol",
        "crypto-team",
        "dept-crypto-library",
        "execution-owners",
        "execution",
        "ic-interface-owners",
        "ic-message-routing-owners",
        "interface-owners",
        "message-routing-owners",
        "networking-team",
        "networking",
        "node-team",
        "node",
        "Orchestrator",
        "runtime-owners",
        "runtime",
        "ic-owners-owners",
        "team-dsm",
    ]
)


class Change(typing.TypedDict):
    """Change dataclass."""

    commit: str
    teams: typing.List[str]
    type: str
    scope: str
    message: str
    commiter: str
    exclusion_reason: typing.Optional[str]
    belongs_to_this_release: bool


@dataclass
class Team:
    """Team dataclass."""

    name: str
    google_docs_handle: str
    send_announcement: bool


RELEASE_NOTES_REVIEWERS: dict[OsKind, list[Team]] = {
    GUESTOS: [
        Team("core-protocol", "@team-core-protocol", False),
        Team("node", "@node-team", False),
    ],
    # No team blocks HostOS notes either: the reconciler opens the notes PR as
    # soon as they're drafted, as for GuestOS.
    HOSTOS: [
        Team("node", "@node-team", False),
    ],
}

TYPE_PRETTY_MAP = {
    "feat": ("Features", 0),
    "fix": ("Bugfixes", 1),
    "docs": ("Documentation", 6),
    "refactor": ("Refactoring", 4),
    "perf": ("Performance improvements", 2),
    "test": ("Tests", 5),
    "chore": ("Chores", 3),
    "other": ("Other changes", 7),
    "excluded": ("Excluded changes", 8),
}


TEAM_PRETTY_MAP = {
    "boundary-node": "Boundary Nodes",
    "boundarynode-team": "Boundary Nodes",
    "consensus-owners": "Consensus",
    "consensus": "Consensus",
    "core-protocol": "Core Protocol",
    "cross-chain-team": "Cross Chain",
    "crypto-team": "Crypto",
    "dept-crypto-library": "Crypto",
    "docs-owners": "Docs",
    "dre": "DRE",
    "DRE": "DRE",
    "execution-owners": "Execution",
    "execution": "Execution",
    "financial-integrations": "Financial Integrations",
    "finint": "Financial Integrations",
    "ghost": "Ghost",
    "ic-interface-owners": "Interface",
    "ic-message-routing-owners": "Message Routing",
    "ic-owners-owners": "Owners",
    "ic-support-eu": "SupportEU",
    "ic-support-na": "SupportNA",
    "ic-support": "Support",
    "ic-testing-verification": "T&V",
    "idx": "IDX",
    "interface-owners": "Interface",
    "message-routing-owners": "Message Routing",
    "networking-team": "Networking",
    "networking": "Networking",
    "nns-team": "NNS",
    "node-team": "Node",
    "node": "Node",
    "owners-owners": "Owners",
    "platform-operations": "Platform Ops",
    "prodsec": "Prodsec",
    "product-security": "Prodsec",
    "runtime-owners": "Runtime",
    "runtime": "Runtime",
    "sdk-team": "SDK",
    "trust-team": "Trust",
    "utopia": "Utopia",
    "pocket-ic": "Pocket IC",
    "defi-team": "Defi team",
    "defi": "Defi",
    "team-dsm": "DSM",
    "governance-team": "Governance",
    "sdk": "SDK",
    "infrasec": "Infrasec",
    "research": "Research",
    "formal-models": "Formal models",
}


EXCLUDE_CHANGES_FILTERS = [
    r"sns",
    r"ckbtc",
    r"cketh",
    r"rs\/nns.+",
    r"test",
    r"^bazel",
    r"rosetta",
    r"pocket[_-]ic",
    r"^Cargo.lock$",
    r"registry\/admin",
    r"canister(?!_(state|manager|snapshot|sandbox))",
]

EXCLUDED_SCOPES = [
    "ic-admin",
    "nns",
    "sns",
    "PocketIC",
    "registry",
]

INCLUDE_CHANGES = ["bazel/external_crates.bzl"]

NON_REPLICA_TEAMS = sorted(list(set(TEAM_PRETTY_MAP.keys()) - REPLICA_TEAMS))

# Ownership threshold for analyzing which teams were
# involved in the commit
MAX_OWNERSHIP_AREA = 0.5

branch = "master"


def branch_strip_remote(branch: str) -> str:
    return branch.split("/", 1)[1]


def get_rc_branch(repo_dir: str, commit_hash: str) -> str:
    """Get the branch name for a commit hash."""
    all_branches = (
        subprocess.check_output(
            [
                "git",
                "branch",
                "--contains",
                commit_hash,
                "--remote",
            ],
            cwd=repo_dir,
        )
        .decode("utf-8")
        .strip()
        .splitlines()
    )
    all_branches = [branch.strip() for branch in all_branches]
    rc_branches = [
        branch
        for branch in all_branches
        if branch_strip_remote(branch).startswith("rc--20")
    ]
    if rc_branches:
        return rc_branches[0]
    return ""


class ConventionalCommit(typing.TypedDict):
    type: str
    scope: str | None
    message: str


def parse_conventional_commit(
    message: str, pattern: re.Pattern[str]
) -> ConventionalCommit:
    match = pattern.match(message)

    if match:
        commit_type = match.group(1)
        commit_scope = match.group(2)[1:-1] if match.group(2) else None
        commit_message = match.group(3)
        return {"type": commit_type, "scope": commit_scope, "message": commit_message}
    return {"type": "other", "scope": None, "message": message}


def matched_patterns(file_path: str, patterns: typing.Iterator[str]) -> str | None:
    matches = [
        match
        for match, did_match in [(p, fnmatch.fnmatch(file_path, p)) for p in patterns]
        if did_match
    ]
    return matches[-1] if matches else None


def release_changes(
    ic_repo: GitRepo,
    base_release_commit: str,
    release_commit: str,
    belongs_determinator: ChangeDeterminatorProtocol,
    os_kind: OsKind,
    max_commits: int = 1000,
) -> dict[str, list[Change]]:
    changes: dict[str, list[Change]] = {}

    commits = ic_repo.get_commits_info("%h", base_release_commit, release_commit)
    assert isinstance(commits, list), "Commits is not a list: %r" % (commits,)

    if len(commits) >= max_commits:
        print("WARNING: max commits limit reached, increase depth")
        exit(1)

    for i, _ in enumerate(
        auto_progressbar_with_item_descriptions(
            [(i[:8], i) for i in commits], "Commit "
        )
    ):
        change = get_change_description_for_commit(
            commit_hash=commits[i],
            ic_repo=ic_repo,
            belongs=belongs_determinator.commit_changes_artifact(commits[i], os_kind)
            in [COMMIT_BELONGS],
        )
        if change is None:
            continue

        commit_type = change["type"]
        if commit_type not in changes:
            changes[commit_type] = []
        changes[commit_type].append(change)

    return changes


class ReleaseNotesRequest(object):
    def __init__(self, release_tag: str, release_commit: str, os_kind: OsKind):
        self.release_tag = release_tag
        self.release_commit = release_commit
        self.os_kind = os_kind


class SecurityReleaseNotesRequest(ReleaseNotesRequest):
    pass


class OrdinaryReleaseNotesRequest(ReleaseNotesRequest):
    def __init__(
        self,
        release_tag: str,
        release_commit: str,
        base_release_tag: str,
        base_release_commit: str,
        os_kind: OsKind,
        changes_since_commit: str | None = None,
    ):
        super().__init__(release_tag, release_commit, os_kind)
        self.base_release_tag = base_release_tag
        self.base_release_commit = base_release_commit
        # Commit the list of changes is computed from.  Defaults to the base
        # release commit; differs from it only when the base release commit is
        # not in the history of the release commit (e.g. after a rewrite of the
        # IC repository history), in which case it is the base release's
        # equivalent in the current history.
        self.changes_since_commit = changes_since_commit or base_release_commit


class PreparedReleaseNotes(str):
    pass


def prepare_release_notes(
    request: SecurityReleaseNotesRequest | OrdinaryReleaseNotesRequest,
    ic_repo: GitRepo,
    os_change_determinator: ChangeDeterminatorProtocol,
    max_commits: int = 1000,
) -> PreparedReleaseNotes:
    if isinstance(request, SecurityReleaseNotesRequest):
        # Special case to avoid generation of any release notes in the case of security fixes.
        # It would be impossible anyway since policy prohibits it, and the repository containing
        # the fixes is private.
        return PreparedReleaseNotes(
            textwrap.dedent(
                f"""\
                # Release Notes for [{request.release_tag}](https://github.com/dfinity/ic/tree/{request.release_tag}) (`{request.release_commit}`)

                In accordance with the Security Patch Policy and Procedure that was adopted in
                [proposal 48792](https://dashboard.internetcomputer.org/proposal/48792),
                the source code that was used to build this release will be disclosed at the latest
                10 days after the fix is rolled out to all subnets.

                The community will then be able to retroactively verify the binaries that were rolled out.
                """
            )
        )

    return PreparedReleaseNotes(
        release_notes_markdown(
            ic_repo,
            request.base_release_tag,
            request.base_release_commit,
            request.release_tag,
            request.release_commit,
            request.os_kind,
            release_changes(
                ic_repo,
                request.changes_since_commit,
                request.release_commit,
                os_change_determinator,
                request.os_kind,
                max_commits,
            ),
            changes_since_commit=request.changes_since_commit,
        )
    )


def compose_change_description(
    commit_hash: str,
    commit_message: str,
    commiter: str,
    file_changes: list[FileChange],
    codeowners_text: str,
    belongs: bool,
) -> Change:
    # Conventional commit regex pattern
    conv_commit_pattern = re.compile(r"^(\w+)(\([^\)]*\))?: (.+)$")
    # Jira ticket: <whitespace?><word boundary><uppercase letters><digit?><hyphen><digits><word boundary><colon?>
    jira_ticket_regex = r" *\b[A-Z]{2,}\d?-\d+\b:?"
    # Sometimes Jira tickets are in square brackets
    empty_brackets_regex = r" *\[ *\]:?"

    exclusion_reason = None
    if (
        belongs
        and not exclusion_reason
        and not any(
            f
            for f in file_changes
            if not any(
                f["file_path"] not in INCLUDE_CHANGES
                and re.search(filter, f["file_path"])
                for filter in EXCLUDE_CHANGES_FILTERS
            )
        )
    ):
        exclusion_reason = "Changed files are excluded by file path filter"

    ownership: dict[str, Any] = {}
    stripped_message = re.sub(jira_ticket_regex, "", commit_message)
    stripped_message = re.sub(empty_brackets_regex, "", stripped_message)
    # add github PR links
    stripped_message = re.sub(
        r"\(#(\d+)\)",
        r"([#\1](https://github.com/dfinity/ic/pull/\1))",
        stripped_message,
    )
    stripped_message = stripped_message.strip()

    conventional = parse_conventional_commit(stripped_message, conv_commit_pattern)

    dfinity_team_prefix = "@dfinity/"

    with tempfile.NamedTemporaryFile("w+t") as tmp_file:
        file_path = tmp_file.name
        tmp_file.write(codeowners_text)
        tmp_file.flush()

        for change in file_changes:
            try:
                result = subprocess.run(
                    [
                        resolve_binary("codeowners"),
                        "--file",
                        file_path,
                        change["file_path"],
                    ],
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
                owners_line = result.stdout
            except subprocess.CalledProcessError as e:
                _LOGGER.error(
                    "Failed to determine codeowners for %s: %s (stderr: %s)",
                    change["file_path"],
                    e,
                    e.stderr,
                )
                raise
            except subprocess.TimeoutExpired:
                _LOGGER.error(
                    "Timeout determining codeowners for %s", change["file_path"]
                )
                raise

            # Because the first thing is the path being queried
            owners_parts = owners_line.split()
            if not owners_parts:
                _LOGGER.warning("Empty codeowners output for %s", change["file_path"])
                owners = ["unknown"]
            else:
                owners = owners_parts[1:]
                owners = [
                    owner.split(dfinity_team_prefix)[1]
                    if owner.startswith(dfinity_team_prefix)
                    else owner
                    for owner in owners
                ]
                owners = [
                    "unknown" if "(unowned)" == owner else owner for owner in owners
                ]

            teams = set(owners)

            for team in teams:
                if team not in ownership:
                    ownership[team] = change["num_changes"]
                    continue
                ownership[team] += change["num_changes"]

    if (
        "ic-owners-owners" in ownership
        and len(set(ownership.keys()).intersection(REPLICA_TEAMS)) > 1
    ):
        ownership.pop("ic-owners-owners")

    if "unknown" in ownership:
        # If there are other changes and there are some uknown
        # skip all of them that are unknown.
        # This is for historical reasons, now all of the files
        # should be owned by the teams.
        if len(ownership.keys()) > 1:
            ownership.pop("unknown")
        # If the only changes that are made are not owned by
        # anyone, deem them as owned by ic-owners-owners
        elif len(ownership.keys()) == 1:
            ownership["ic-owners-owners"] = ownership.pop("unknown")

    # TODO: count max first by replica team then others
    teams = set()
    if ownership:
        replica_ownership = {
            team: lines for team, lines in ownership.items() if team in REPLICA_TEAMS
        }
        max_ownership_replica = max(
            [lines for team, lines in ownership.items() if team in REPLICA_TEAMS] or [0]
        )
        for key, value in replica_ownership.items():
            if value >= max_ownership_replica * MAX_OWNERSHIP_AREA:
                teams.add(key)
        if not teams:
            max_ownership = max(ownership.values() or [0])
            for key, value in ownership.items():
                if value >= max_ownership * MAX_OWNERSHIP_AREA:
                    teams.add(key)

    commit_type = conventional["type"].lower()
    commit_type = commit_type if commit_type in TYPE_PRETTY_MAP else "other"

    if belongs and not exclusion_reason and not REPLICA_TEAMS.intersection(teams):
        exclusion_reason = "The change is not owned by any replica or HostOS team"

    scope = conventional["scope"] if conventional["scope"] else ""
    if belongs and not exclusion_reason and scope in EXCLUDED_SCOPES:
        exclusion_reason = (
            f"Scope of the change ({scope}) is not related to the artifact"
        )

    commiter_parts = commiter.split()
    commiter = "{:<4} {:<4}".format(
        commiter_parts[0][:4],
        commiter_parts[1][:4] if len(commiter_parts) >= 2 else "",
    )

    return Change(
        commit=commit_hash,
        teams=list(sorted(list(teams))),
        type=commit_type,
        scope=scope,
        message=conventional["message"],
        commiter=commiter,
        exclusion_reason=exclusion_reason,
        belongs_to_this_release=belongs,
    )


def get_change_description_for_commit(
    commit_hash: str,
    ic_repo: GitRepo,
    belongs: bool,
) -> Change:
    @functools.cache
    def parse_and_cache_codeowners(commit_id: str) -> str:
        codeowners_text = ic_repo.file_contents(
            commit_hash,
            pathlib.Path(".github/CODEOWNERS"),
        ).decode("utf-8")
        return codeowners_text

    commit_message = ic_repo.get_commit_info("%s", commit_hash)
    committer = ic_repo.get_commit_info("%an", commit_hash)
    file_changes_for_commit = ic_repo.file_changes_for_commit(commit_hash)

    return compose_change_description(
        commit_hash,
        commit_message,
        committer,
        file_changes_for_commit,
        parse_and_cache_codeowners(commit_hash),
        belongs,
    )


def release_notes_html(notes_markdown: str, output_file: pathlib.Path) -> None:
    """Generate release notes in HTML format, typically for local testing."""
    md = markdown.Markdown(
        extensions=["pymdownx.tilde", "pymdownx.details"],
    )

    with open(output_file, "w") as output:
        output.write(md.convert(notes_markdown))
        subprocess.Popen(["open", output.name])


def release_notes_markdown(
    ic_repo: GitRepo,
    base_release_tag: str,
    base_release_commit: str,
    release_tag: str,
    release_commit: str,
    os_kind: OsKind,
    change_infos: dict[str, list[Change]],
    changes_since_commit: str | None = None,
) -> str:
    """Generate release notes in markdown format."""
    changes_since_commit = changes_since_commit or base_release_commit
    merge_base = ic_repo.merge_base(changes_since_commit, release_commit)
    # GitHub comparisons need a revision in the same history as the release;
    # the base release tag is not one when the changes are computed from an
    # override commit (e.g. after a rewrite of the IC repository history).
    compare_base = (
        base_release_tag
        if changes_since_commit == base_release_commit
        else changes_since_commit
    )

    reviewers_text = "\n".join(
        [
            f"- {t.google_docs_handle}"
            for t in RELEASE_NOTES_REVIEWERS[os_kind]
            if t.send_announcement
        ]
    )

    notes = """\
# Review checklist

<span style="color: red">Please cross-out your team once you finished the review</span>

{reviewers_text}

# Release Notes for [{release_tag}](https://github.com/dfinity/ic/tree/{release_tag}) (`{release_commit}`)
This release is based on changes since [{base_release_tag}](https://dashboard.internetcomputer.org/release/{base_release_commit}) (`{base_release_commit}`).

Please note that some commits may be excluded from this release if they're not relevant, or not modifying the {os_kind} image.
Additionally, descriptions of some changes might have been slightly modified to fit the release notes format.

To see a full list of commits added since last release, compare the revisions on [GitHub](https://github.com/dfinity/ic/compare/{compare_base}...{release_tag}).
""".format(
        compare_base=compare_base,
        base_release_tag=base_release_tag,
        base_release_commit=base_release_commit,
        release_tag=release_tag,
        release_commit=release_commit,
        reviewers_text=reviewers_text,
        os_kind=os_kind,
    )
    if merge_base != changes_since_commit:
        notes += """
This release diverges from the latest release. Merge base is [{merge_base}](https://github.com/dfinity/ic/tree/{merge_base}).
Changes [were removed](https://github.com/dfinity/ic/compare/{release_tag}...{compare_base}) from this release.
""".format(
            merge_base=merge_base,
            release_tag=release_tag,
            compare_base=compare_base,
        )

    def format_change(change: Change) -> str:
        commit_part = "[`{0}`](https://github.com/dfinity/ic/commit/{0})".format(
            change["commit"][:9]
        )
        team_part = ",".join(
            [TEAM_PRETTY_MAP.get(team, team) for team in change["teams"]]
        )
        team_part = team_part if team_part else "General"
        scope_part = (
            ":"
            if change["scope"] == "" or change["scope"].lower() == team_part.lower()
            else "({0}):".format(change["scope"])
        )
        message_part = change["message"]
        commiter_part = f"author: {change['commiter']}"

        text = "{4} | {0} {1}{2} {3}".format(
            commit_part, team_part, scope_part, message_part, commiter_part
        )
        if change["exclusion_reason"] or not change["belongs_to_this_release"]:
            text = "~~{} [AUTO-EXCLUDED:{}]~~".format(
                text,
                f"Not modifying {os_kind}"
                if not change["belongs_to_this_release"]
                else change["exclusion_reason"],
            )
        return "* " + text + "\n"

    non_belonging_change = []
    for current_type in sorted(TYPE_PRETTY_MAP, key=lambda x: TYPE_PRETTY_MAP[x][1]):
        if current_type not in change_infos or not change_infos[current_type]:
            continue
        notes += "## {0}:\n".format(TYPE_PRETTY_MAP[current_type][0])

        for change in sorted(
            change_infos[current_type], key=lambda x: ",".join(x["teams"])
        ):
            if not change["belongs_to_this_release"]:
                non_belonging_change.append(change)
                continue
            notes += format_change(change)

    if non_belonging_change:
        notes += f"## ~~Other changes not modifying {os_kind}~~\n"
        for change in non_belonging_change:
            notes += format_change(change)
    return notes
