import datetime
import typing

import feature_builds
import pytest

# Friday 2026-11-27, 12:00 UTC.
NOW = datetime.datetime(2026, 11, 27, 12, 0, tzinfo=datetime.timezone.utc)
SHEFU = "shefu-t3kr5-t5q3w-mqmdq-jabyv-vyvtf-cyyey-3kmo4-toyln-emubw-4qe"
IO67A = "io67a-2jmkw-zup3h-snbwi-g6a5n-rm5dn-b6png-lvdpl-nqnto-yih6l-gqe"
REGISTRY = {SHEFU, IO67A}
OWNER = "M-8000342"
OTHER_TEAM_OWNER = "M-9"
OWNERS = {"consensus": {OWNER}, "nns": {OTHER_TEAM_OWNER}}


def build(**overrides: typing.Any) -> dict[str, typing.Any]:
    b: dict[str, typing.Any] = {
        "name": "enable-heap-limits",
        "team": "consensus",
        "pr": 1234,
        "commits": ["f80a8c35b50d6b155be5ba3a8803f68162d5c52a"],
        "targets": {"subnets": [SHEFU], "engines": []},
        "until": datetime.date(2026, 12, 17),  # a Thursday
        "confirmed_by": OWNER,
        "confirmed_at": datetime.datetime(2026, 11, 24, 10, 42, tzinfo=datetime.timezone.utc),
        "thread": "m-1234",
    }
    b.update(overrides)
    return b


def errors_for(*builds: dict[str, typing.Any], registry: set[str] | None = REGISTRY) -> list[str]:
    return feature_builds.check_builds({"builds": list(builds)}, OWNERS, registry, NOW)


def assert_one_error(errors: list[str], fragment: str) -> None:
    assert len(errors) == 1, errors
    assert fragment in errors[0], errors


def test_valid_build_passes() -> None:
    assert errors_for(build()) == []


def test_no_builds_pass() -> None:
    assert feature_builds.check_builds({"builds": []}, {}, None, NOW) == []


def test_builds_must_be_a_list() -> None:
    assert_one_error(feature_builds.check_builds({"builds": None}, OWNERS, None, NOW), "must be a list")


def test_unknown_top_level_key() -> None:
    errors = feature_builds.check_builds({"builds": [], "extra": 1}, OWNERS, None, NOW)
    assert_one_error(errors, "unknown top-level keys")


@pytest.mark.parametrize("name", ["Enable", "-lead", "has_underscore", "x" * 42, 7])
def test_bad_names(name: typing.Any) -> None:
    assert_one_error(errors_for(build(name=name)), "name must be")


def test_base_is_reserved() -> None:
    assert_one_error(errors_for(build(name="base")), "reserved")


def test_names_are_unique() -> None:
    errors = errors_for(build(), build(targets={"subnets": [IO67A]}))
    assert_one_error(errors, "already uses this name")


def test_missing_and_unknown_keys() -> None:
    b = build(extra=True)
    del b["thread"]
    errors = errors_for(b)
    assert any("missing ['thread']" in e for e in errors), errors
    assert any("unknown keys ['extra']" in e for e in errors), errors


@pytest.mark.parametrize("pr", [0, -3, "1234", True])
def test_bad_pr(pr: typing.Any) -> None:
    assert_one_error(errors_for(build(pr=pr)), "pr must be")


@pytest.mark.parametrize(
    "commits",
    [[], "f80a8c35b50d6b155be5ba3a8803f68162d5c52a", ["f80a8c3"], ["F80A8C35B50D6B155BE5BA3A8803F68162D5C52A"]],
)
def test_bad_commits(commits: typing.Any) -> None:
    errors = errors_for(build(commits=commits))
    assert len(errors) == 1 and "commit" in errors[0], errors


def test_duplicate_commit() -> None:
    c = "f80a8c35b50d6b155be5ba3a8803f68162d5c52a"
    assert_one_error(errors_for(build(commits=[c, c])), "listed twice")


def test_short_subnet_id_is_rejected() -> None:
    assert_one_error(errors_for(build(targets={"subnets": ["shefu"]})), "not a full subnet id")


def test_subnet_must_be_in_registry() -> None:
    other = "pzp6e-ekpqk-3c5x7-2h6so-njoeq-mt45d-h3h6c-q3mxf-vpeq5-fk5o7-yae"
    assert_one_error(errors_for(build(targets={"subnets": [other]})), "not in the registry")


def test_registry_check_can_be_skipped() -> None:
    other = "pzp6e-ekpqk-3c5x7-2h6so-njoeq-mt45d-h3h6c-q3mxf-vpeq5-fk5o7-yae"
    assert errors_for(build(targets={"subnets": [other]}), registry=None) == []


def test_subnet_in_two_builds() -> None:
    errors = errors_for(build(), build(name="other", targets={"subnets": [IO67A, SHEFU]}))
    assert_one_error(errors, "also targeted by build 'enable-heap-limits'")


def test_subnet_listed_twice() -> None:
    assert_one_error(errors_for(build(targets={"subnets": [SHEFU, SHEFU]})), "listed twice")


def test_empty_targets() -> None:
    assert_one_error(errors_for(build(targets={"subnets": []})), "non-empty list")


def test_engine_targets_not_supported() -> None:
    errors = errors_for(build(targets={"subnets": [SHEFU], "engines": ["e-1"]}))
    assert_one_error(errors, "engine targets are not supported")


def test_until_must_be_thursday() -> None:
    assert_one_error(errors_for(build(until=datetime.date(2026, 12, 18))), "not a Thursday")


def test_until_in_the_past() -> None:
    assert_one_error(errors_for(build(until=datetime.date(2026, 11, 26))), "has passed")


def test_until_as_string_is_accepted() -> None:
    assert errors_for(build(until="2026-12-17")) == []


def test_until_must_be_a_date() -> None:
    assert_one_error(errors_for(build(until="next week")), "must be a date")


def test_unlisted_confirmer() -> None:
    assert_one_error(errors_for(build(confirmed_by="M-1")), "not listed for team 'consensus'")


def test_an_owner_of_another_team_cannot_confirm() -> None:
    assert_one_error(errors_for(build(confirmed_by=OTHER_TEAM_OWNER)), "not listed for team 'consensus'")


def test_unknown_team() -> None:
    assert_one_error(errors_for(build(team="ledger")), "team 'ledger' is not in feature-owners.yaml")


def test_team_is_required() -> None:
    b = build()
    del b["team"]
    assert_one_error(errors_for(b), "missing ['team']")


def test_agent_cannot_confirm() -> None:
    assert_one_error(errors_for(build(confirmed_by="A-0236381470000002")), "is an agent")


def test_confirmed_at_in_the_future() -> None:
    later = NOW + datetime.timedelta(hours=1)
    assert_one_error(errors_for(build(confirmed_at=later)), "in the future")


def test_confirmed_at_string_and_naive_forms() -> None:
    assert errors_for(build(confirmed_at="2026-11-24T10:42:00Z")) == []
    assert errors_for(build(confirmed_at=datetime.datetime(2026, 11, 24, 10, 42))) == []


def test_empty_thread() -> None:
    assert_one_error(errors_for(build(thread=" ")), "thread must be")


def test_owners_file() -> None:
    members, errors = feature_builds.check_owners({"teams": {"consensus": [OWNER, "M-9"], "nns": ["M-9"]}})
    assert errors == []
    assert members == {"consensus": {OWNER, "M-9"}, "nns": {"M-9"}}


@pytest.mark.parametrize(
    "data, fragment",
    [
        ([], "expected a mapping"),
        ({"teams": [], "x": 1}, "unknown top-level keys"),
        ({"teams": {"Consensus": [OWNER]}}, "team names"),
        ({"teams": {"consensus": []}}, "non-empty list"),
        ({"teams": {"consensus": ["A-0236381470000002"]}}, "agents cannot confirm"),
        ({"teams": {"consensus": [OWNER, OWNER]}}, "listed twice"),
    ],
)
def test_bad_owners_files(data: typing.Any, fragment: str) -> None:
    _, errors = feature_builds.check_owners(data)
    assert errors and any(fragment in e for e in errors), errors


def test_check_all_reports_both_files() -> None:
    errors = feature_builds.check_all({"builds": [build()]}, {"teams": {"consensus": ["A-1"]}}, REGISTRY, NOW)
    assert any("agents cannot confirm" in e for e in errors), errors
    assert any("not listed for team 'consensus'" in e for e in errors), errors


def test_target_subnets() -> None:
    data = {"builds": [build(), build(name="x", targets={"subnets": [IO67A]}), "junk"]}
    assert feature_builds.target_subnets(data) == {SHEFU, IO67A}
    assert feature_builds.target_subnets({"builds": []}) == set()


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"name": "base\n"}, "name must be"),
        ({"name": "enable-heap-limits\n"}, "name must be"),
        ({"team": "consensus\n"}, "team must be"),
        ({"commits": ["f80a8c35b50d6b155be5ba3a8803f68162d5c52a\n"]}, "full 40-character"),
        ({"confirmed_by": OWNER + "\n"}, "confirmed_by must be"),
        ({"targets": {"subnets": [SHEFU + "\n"], "engines": []}}, "not a full subnet id"),
    ],
)
def test_a_trailing_newline_is_not_accepted(overrides: dict[str, typing.Any], fragment: str) -> None:
    errors = errors_for(build(**overrides))
    assert any(fragment in e for e in errors), errors


def test_owner_ids_with_a_trailing_newline_are_rejected() -> None:
    _, errors = feature_builds.check_owners({"teams": {"consensus": [OWNER + "\n"]}})
    assert any("not an Open Team member id" in e for e in errors), errors
