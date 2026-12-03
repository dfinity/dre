"""
Validation of feature-builds.yaml and feature-owners.yaml.

feature-builds.yaml (repository root) lists the feature builds the weekly IC OS
release ships besides `base`: which dfinity/ic commits, on which subnets, until
when, and who confirmed it. feature-owners.yaml lists, per team, the Open Team
members who may confirm such a request.

Entries are added by pull request, normally by the release bot, and only after
a listed owner confirmed the request in #eng-release on Open Messaging. The
release planner and the weekly rollout read the file. This module only checks
the two files, as parsed from YAML; it never changes them.
"""

from __future__ import annotations

import datetime
import re
import typing

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}\Z")
TEAM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}\Z")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}\Z")
# A person's Open Team member id, the author id Open Messaging shows on a
# message. Agents have A-... ids and may never confirm a request.
MEMBER_RE = re.compile(r"^M-[0-9]+\Z")
AGENT_RE = re.compile(r"^A-[0-9]+\Z")
# A subnet principal in text form: ten groups of five characters, then three.
SUBNET_RE = re.compile(r"^(?:[a-z2-7]{5}-){10}[a-z2-7]{3}\Z")

# `base` is the release index's name for the build without features.
RESERVED_NAMES = frozenset({"base"})
BUILD_KEYS = frozenset({"name", "team", "pr", "commits", "targets", "until", "confirmed_by", "confirmed_at", "thread"})
TARGET_KEYS = frozenset({"subnets", "engines"})
THURSDAY = 3  # datetime.date.weekday()
# A confirmation stamped a little ahead of the CI runner's clock is fine.
CLOCK_SKEW = datetime.timedelta(minutes=5)


def check_owners(data: typing.Any) -> tuple[dict[str, set[str]], list[str]]:
    """Return each team's members allowed to confirm its builds, and the errors in the file."""
    errors: list[str] = []
    members: dict[str, set[str]] = {}
    if not isinstance(data, dict):
        return members, ["feature-owners.yaml: expected a mapping with a `teams` key"]
    unknown = set(data) - {"teams"}
    if unknown:
        errors.append(f"feature-owners.yaml: unknown top-level keys {sorted(unknown)}")
    teams = data.get("teams")
    if teams is None:
        teams = {}
    if not isinstance(teams, dict):
        return members, errors + ["feature-owners.yaml: `teams` must map team names to lists of member ids"]
    for team, team_members in teams.items():
        where = f"feature-owners.yaml: team {team!r}"
        if not isinstance(team, str) or not TEAM_RE.match(team):
            errors.append(f"{where}: team names use lowercase letters, digits and dashes")
        if not isinstance(team_members, list) or not team_members:
            errors.append(f"{where}: expected a non-empty list of member ids")
            continue
        seen: set[str] = set()
        for member in team_members:
            if not isinstance(member, str) or not MEMBER_RE.match(member):
                hint = " (agents cannot confirm requests)" if isinstance(member, str) and AGENT_RE.match(member) else ""
                errors.append(f"{where}: {member!r} is not an Open Team member id like M-8000342{hint}")
                continue
            if member in seen:
                errors.append(f"{where}: {member} is listed twice")
            seen.add(member)
        if isinstance(team, str):
            members[team] = seen
    return members, errors


def _as_date(value: typing.Any) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return None  # a date is expected, not a date and time
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _as_utc_datetime(value: typing.Any) -> datetime.datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is None:  # PyYAML may drop the zone of a "...Z" timestamp
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def check_builds(
    data: typing.Any,
    owners: dict[str, set[str]],
    known_subnets: set[str] | None,
    now: datetime.datetime,
) -> list[str]:
    """
    Return the errors in feature-builds.yaml.

    owners: each team's members, from feature-owners.yaml. A build's confirmer
    must be listed for that build's own team.

    known_subnets: the subnets in the registry, or None to skip that check.
    now: the current time, timezone-aware.
    """
    today = now.astimezone(datetime.timezone.utc).date()
    if not isinstance(data, dict):
        return ["feature-builds.yaml: expected a mapping with a `builds` key"]
    errors: list[str] = []
    unknown = set(data) - {"builds"}
    if unknown:
        errors.append(f"feature-builds.yaml: unknown top-level keys {sorted(unknown)}")
    builds = data.get("builds")
    if not isinstance(builds, list):
        return errors + ["feature-builds.yaml: `builds` must be a list (use `builds: []` for none)"]

    names: set[str] = set()
    subnet_owner: dict[str, str] = {}
    for index, build in enumerate(builds):
        label = f"build #{index + 1}"
        if isinstance(build, dict) and isinstance(build.get("name"), str):
            label = f"build {build['name']!r}"
        where = f"feature-builds.yaml: {label}"
        if not isinstance(build, dict):
            errors.append(f"{where}: expected a mapping")
            continue
        missing = BUILD_KEYS - set(build)
        if missing:
            errors.append(f"{where}: missing {sorted(missing)}")
        extra = set(build) - BUILD_KEYS
        if extra:
            errors.append(f"{where}: unknown keys {sorted(extra)}")

        name = build.get("name")
        if "name" in build:
            if not isinstance(name, str) or not NAME_RE.match(name):
                errors.append(
                    f"{where}: name must be 1-41 lowercase letters, digits or dashes, starting with a letter or digit"
                )
            elif name in RESERVED_NAMES:
                errors.append(f"{where}: {name!r} is reserved for the release without features")
            elif name in names:
                errors.append(f"{where}: another build already uses this name")
            else:
                names.add(name)

        team = build.get("team")
        if "team" in build:
            if not isinstance(team, str) or not TEAM_RE.match(team):
                errors.append(f"{where}: team must be a team name from feature-owners.yaml")
                team = None
            elif team not in owners:
                errors.append(f"{where}: team {team!r} is not in feature-owners.yaml")
                team = None

        pr = build.get("pr")
        if "pr" in build and (isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0):
            errors.append(f"{where}: pr must be a dfinity/ic pull request number")

        commits = build.get("commits")
        if "commits" in build:
            if not isinstance(commits, list) or not commits:
                errors.append(f"{where}: commits must be a non-empty list of full commit hashes")
            else:
                for commit in commits:
                    if not isinstance(commit, str) or not COMMIT_RE.match(commit):
                        errors.append(f"{where}: {commit!r} is not a full 40-character lowercase commit hash")
                if len({str(c) for c in commits}) != len(commits):
                    errors.append(f"{where}: a commit is listed twice")

        targets = build.get("targets")
        if "targets" in build:
            if not isinstance(targets, dict):
                errors.append(f"{where}: targets must be a mapping with a `subnets` list")
            else:
                extra_t = set(targets) - TARGET_KEYS
                if extra_t:
                    errors.append(f"{where}: unknown target keys {sorted(extra_t)}")
                if targets.get("engines"):
                    errors.append(f"{where}: engine targets are not supported yet; leave `engines` empty")
                subnets = targets.get("subnets")
                if not isinstance(subnets, list) or not subnets:
                    errors.append(f"{where}: targets.subnets must be a non-empty list of full subnet ids")
                else:
                    seen: set[str] = set()
                    for subnet in subnets:
                        if not isinstance(subnet, str) or not SUBNET_RE.match(subnet):
                            errors.append(f"{where}: {subnet!r} is not a full subnet id")
                            continue
                        if subnet in seen:
                            errors.append(f"{where}: subnet {subnet} is listed twice")
                            continue
                        seen.add(subnet)
                        if known_subnets is not None and subnet not in known_subnets:
                            errors.append(f"{where}: subnet {subnet} is not in the registry")
                        other = subnet_owner.get(subnet)
                        if other is not None:
                            errors.append(
                                f"{where}: subnet {subnet} is also targeted by build {other!r};"
                                " a subnet runs one build at a time"
                            )
                        elif isinstance(name, str):
                            subnet_owner[subnet] = name

        if "until" in build:
            until = _as_date(build.get("until"))
            if until is None:
                errors.append(f"{where}: until must be a date (YYYY-MM-DD)")
            else:
                if until.weekday() != THURSDAY:
                    errors.append(f"{where}: until {until} is not a Thursday, the day releases are cut")
                if until < today:
                    errors.append(f"{where}: until {until} has passed; remove the entry")

        confirmed_by = build.get("confirmed_by")
        if "confirmed_by" in build:
            if isinstance(confirmed_by, str) and AGENT_RE.match(confirmed_by):
                errors.append(f"{where}: confirmed_by {confirmed_by} is an agent; only a person can confirm")
            elif not isinstance(confirmed_by, str) or not MEMBER_RE.match(confirmed_by):
                errors.append(f"{where}: confirmed_by must be an Open Team member id like M-8000342")
            elif isinstance(team, str) and confirmed_by not in owners[team]:
                errors.append(
                    f"{where}: confirmed_by {confirmed_by} is not listed for team {team!r} in feature-owners.yaml"
                )

        if "confirmed_at" in build:
            confirmed_at = _as_utc_datetime(build.get("confirmed_at"))
            if confirmed_at is None:
                errors.append(f"{where}: confirmed_at must be a UTC timestamp like 2026-11-24T10:42:00Z")
            elif confirmed_at > now + CLOCK_SKEW:
                errors.append(f"{where}: confirmed_at {confirmed_at.isoformat()} is in the future")

        thread = build.get("thread")
        if "thread" in build and (
            not isinstance(thread, (str, int)) or isinstance(thread, bool) or str(thread).strip() == ""
        ):
            errors.append(f"{where}: thread must be the Open Messaging id of the confirming message")

    return errors


def check_all(
    builds: typing.Any,
    owners_data: typing.Any,
    known_subnets: set[str] | None,
    now: datetime.datetime,
) -> list[str]:
    """Check both files, as parsed from YAML."""
    owners, errors = check_owners(owners_data)
    return errors + check_builds(builds, owners, known_subnets, now)


def target_subnets(data: typing.Any) -> set[str]:
    """Every subnet id the builds target, for fetching the registry only when needed."""
    out: set[str] = set()
    if isinstance(data, dict) and isinstance(data.get("builds"), list):
        for build in data["builds"]:
            if isinstance(build, dict) and isinstance(build.get("targets"), dict):
                subnets = build["targets"].get("subnets")
                if isinstance(subnets, list):
                    out.update(s for s in subnets if isinstance(s, str))
    return out
