import typing

import pytest
from pytest_mock import MockerFixture

import commit_annotator
from commit_annotator import BranchesNotAnnotated, annotate_branches
from const import GUESTOS, HOSTOS, OsKind


class FakeWatchdog:
    def __init__(self) -> None:
        self.fed = 0

    def report_healthy(self) -> None:
        self.fed += 1


def _annotate(mocker: MockerFixture, bad: set[str]) -> list[tuple[str, OsKind]]:
    """Stand in for annotate_object: commits in `bad` fail, the others are recorded."""
    done: list[tuple[str, OsKind]] = []

    def annotate_object(annotator: typing.Any, object: str, os_kind: OsKind) -> None:
        if object in bad:
            raise RuntimeError(f"bazel cannot analyse the parent of {object}")
        done.append((object, os_kind))

    mocker.patch.object(commit_annotator, "annotate_object", side_effect=annotate_object)
    return done


def test_a_failing_branch_does_not_block_the_ones_after_it(mocker: MockerFixture) -> None:
    done = _annotate(mocker, bad={"stale"})
    watchdog = FakeWatchdog()
    plan: dict[str, dict[OsKind, list[str]]] = {
        # An abandoned feature build whose commit can't be annotated, sorted
        # before this week's feature build.
        "rc--2026-12-10_10-40-prefer-post-quantum": {GUESTOS: ["stale"], HOSTOS: ["stale"]},
        "rc--2026-12-11_03-25-prefer-post-quantum": {GUESTOS: ["new"], HOSTOS: ["new"]},
    }

    failed = annotate_branches(typing.cast(typing.Any, None), plan, typing.cast(typing.Any, watchdog), False)

    assert failed == [
        "rc--2026-12-10_10-40-prefer-post-quantum (GuestOS)",
        "rc--2026-12-10_10-40-prefer-post-quantum (HostOS)",
    ]
    assert done == [("new", GUESTOS), ("new", HOSTOS)]
    assert watchdog.fed >= 2  # fed after each failure too, so a slow failure isn't taken for a hang


def test_commits_shared_by_branches_are_annotated_once(mocker: MockerFixture) -> None:
    done = _annotate(mocker, bad=set())
    plan: dict[str, dict[OsKind, list[str]]] = {
        "rc--a": {GUESTOS: ["c2", "c1"]},
        "rc--b": {GUESTOS: ["c3", "c2", "c1"]},
    }

    failed = annotate_branches(typing.cast(typing.Any, None), plan, typing.cast(typing.Any, FakeWatchdog()), False)

    assert failed == []
    assert done == [("c1", GUESTOS), ("c2", GUESTOS), ("c3", GUESTOS)]


def test_a_failed_commit_is_tried_again_by_a_later_branch_that_has_it(mocker: MockerFixture) -> None:
    done = _annotate(mocker, bad={"c1"})
    plan: dict[str, dict[OsKind, list[str]]] = {
        "rc--a": {GUESTOS: ["c1"]},
        "rc--b": {GUESTOS: ["c2", "c1"]},
    }

    failed = annotate_branches(typing.cast(typing.Any, None), plan, typing.cast(typing.Any, FakeWatchdog()), False)

    # c2 sits on top of c1, which can't be annotated, so rc--b fails as well
    # and nothing is wrongly marked annotated.
    assert failed == ["rc--a (GuestOS)", "rc--b (GuestOS)"]
    assert done == []


def test_commits_annotated_before_a_failure_are_not_annotated_again(mocker: MockerFixture) -> None:
    done = _annotate(mocker, bad={"bad"})
    plan: dict[str, dict[OsKind, list[str]]] = {
        # Oldest last: "base" is annotated, then "bad" fails.
        "rc--a": {GUESTOS: ["bad", "base"]},
        "rc--b": {GUESTOS: ["tip", "base"]},
    }

    failed = annotate_branches(typing.cast(typing.Any, None), plan, typing.cast(typing.Any, FakeWatchdog()), False)

    assert failed == ["rc--a (GuestOS)"]
    assert done == [("base", GUESTOS), ("tip", GUESTOS)]


def test_backlog_gauge_keeps_a_failed_kind(mocker: MockerFixture) -> None:
    _annotate(mocker, bad={"g1"})
    plan: dict[str, dict[OsKind, list[str]]] = {
        "rc--gauge": {GUESTOS: ["g2", "g1"], HOSTOS: ["h1"]},
    }

    annotate_branches(typing.cast(typing.Any, None), plan, typing.cast(typing.Any, FakeWatchdog()), False)

    # HostOS succeeding last must not reset the branch's backlog to zero
    # while both GuestOS commits are still unannotated.
    assert commit_annotator.COMMITS_BEHIND.labels("rc--gauge")._value.get() == 2


def test_failures_are_reported_as_one_error() -> None:
    with pytest.raises(BranchesNotAnnotated, match="rc--a \\(GuestOS\\), rc--b \\(HostOS\\)"):
        raise BranchesNotAnnotated(["rc--a (GuestOS)", "rc--b (HostOS)"])
