"""Changing the week's rollout: moving subnets into another batch, or adding new ones (Bot.reschedule).

A running Airflow rollout can't have its plan edited: the plan is the run's conf, read once by its
`schedule` task. So the bot replaces the run. It writes the plan of what's left (every batch not
started yet, with its number, time and per-subnet revisions) with the change applied, starts a new
run of `rollout_ic_os_to_mainnet_subnets` with it and the old run's other params, checks that the
new run's `schedule` produced exactly that, and only then marks the old run failed; the new run's
`wait_for_other_rollouts` then lets it go on. Subnets already upgraded are simply left out.

This module only plans and checks, from the rollout dashboard's view of a rollout; it calls nothing.
The plan follows dre-airflow's format (rollout_planner, week_planner in shared/dfinity/ic_os_rollout.py),
written as YAML text. Not JSON: the DAG renders its params as native objects
(render_template_as_native_obj), and a JSON plan reads as a Python dict literal, so `schedule` would get
a dict instead of the text yaml.safe_load needs. Block-style YAML isn't a Python literal: it stays text.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import rollouts

UTC = dt.timezone.utc
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
# Subnets the bot never moves, and why. The NNS subnet goes last and with care; the rollout keeps
# the signing subnet and its backup at least a day apart (check_plan and WaitForPreconditions).
PROTECTED = {
    "tdb26": "I don't move the NNS subnet (tdb26); DRE plans it.",
    "uzr34": "I don't move the signing subnet uzr34: it and its backup pzp6e must stay a day apart; DRE plans them.",
    "pzp6e": "I don't move pzp6e, the signing subnet's backup: it and uzr34 must stay a day apart; DRE plans them.",
}
DONE = "complete"


class Refused(Exception):
    """The change can't be made; the message says why, for people."""


def week_days(now: dt.datetime) -> dict[str, dt.date]:
    """dre-airflow's week_planner: each day name (and "<day> next week") to its date, as the new run's
    `schedule` task will resolve it when it runs at `now` (UTC). On a weekend, every day is next week's."""
    monday = now.date() - dt.timedelta(days=now.weekday())
    days = {name: monday + dt.timedelta(days=i) for i, name in enumerate(DAYS)}
    days |= {f"{name} next week": d + dt.timedelta(days=7) for name, d in list(days.items())}
    if now.weekday() >= 5:
        days = {name: d + dt.timedelta(days=7) for name, d in days.items()}
    return days


def day_name(day: dt.date, now: dt.datetime) -> str:
    """The plan's name for `day`, as resolved at `now`: a plain day name when it has one."""
    names = [name for name, d in week_days(now).items() if d == day]
    if not names:
        raise Refused(f"{day:%a %d %b} is too far from today for a rollout plan.")
    return min(names, key=len)  # "Wednesday" over "Wednesday next week"


def remaining(rollout: dict[str, Any]) -> dict[int, tuple[dt.datetime, list[tuple[str, str]]]]:
    """The batches not started yet: number -> (planned start, [(subnet id, git revision)]). Batches done
    are left out. A batch on its way (proposing, waiting for votes or alerts, or in error) is refused:
    replacing the run then would cut it short."""
    default = str((rollout.get("conf") or {}).get("git_revision", ""))
    out: dict[int, tuple[dt.datetime, list[tuple[str, str]]]] = {}
    for n, batch in rollouts.batches(rollout):
        subnets = [s for s in batch.get("subnets") or [] if isinstance(s, dict)]
        states = {str(s.get("state")) for s in subnets}
        if states <= {DONE}:
            continue
        if not states <= rollouts.NOT_STARTED:
            raise Refused(f"Batch {n} is being upgraded right now, so I can't change the rollout until it's done.")
        when = rollouts.when(batch.get("planned_start_time"))
        if when is None:
            raise Refused(f"I can't read when batch {n} is planned, so I can't rewrite the plan.")
        out[n] = (when.astimezone(UTC), [(str(s.get("subnet_id")), str(s.get("git_revision") or default))
                                         for s in subnets])
    return out


def apply(batches: dict[int, tuple[dt.datetime, list[tuple[str, str]]]], moves: list[tuple[str, str, int]]
          ) -> dict[int, tuple[dt.datetime, list[tuple[str, str]]]]:
    """The batches with each (subnet id, git revision, batch) move applied: taken out of its batch, if it
    has one, and put in the target batch, which must be one of them. Batches left empty go."""
    out = {n: (when, list(subnets)) for n, (when, subnets) in batches.items()}
    for sid, rev, target in moves:
        if target not in out:
            open_ = ", ".join(str(n) for n in sorted(out)) or "none"
            raise Refused(f"Batch {target} has already started or isn't in the plan; batches still to come: {open_}.")
        for n, (_, subnets) in out.items():
            out[n] = (out[n][0], [(s, r) for s, r in subnets if s != sid])
        out[target][1].append((sid, rev))
    out = {n: b for n, b in out.items() if b[1]}
    starts = {}
    for _, (when, subnets) in out.items():
        for sid, _ in subnets:
            starts[sid[:5]] = when
    if "uzr34" in starts and "pzp6e" in starts and starts["pzp6e"] - starts["uzr34"] < dt.timedelta(days=1):
        raise Refused("That would bring pzp6e within a day of uzr34, which the rollout doesn't allow.")
    return out


def pin(batches: dict[int, tuple[dt.datetime, list[tuple[str, str]]]], wanted: dict[str, str]
        ) -> tuple[dict[int, tuple[dt.datetime, list[tuple[str, str]]]], list[tuple[str, int, str, str]]]:
    """The batches with each subnet of `wanted` (subnet id -> git revision) set to that revision, and the
    changes made: (subnet id, batch, old revision, new revision). Subnets already on it, or not in a batch
    still to come, are left as they are (the caller tells which)."""
    out: dict[int, tuple[dt.datetime, list[tuple[str, str]]]] = {}
    changes: list[tuple[str, int, str, str]] = []
    for n, (when, subnets) in batches.items():
        row = []
        for sid, rev in subnets:
            new = wanted.get(sid, rev)
            if new != rev:
                changes.append((sid, n, rev, new))
            row.append((sid, new))
        out[n] = (when, row)
    return out, changes


def plan(batches: dict[int, tuple[dt.datetime, list[tuple[str, str]]]], now: dt.datetime) -> dict[str, Any]:
    """The rollout plan for these batches, as the new run will read it at `now`: each batch keeps its
    number and time, and each subnet its revision."""
    out: dict[str, dict[str, Any]] = {}
    for n, (when, subnets) in sorted(batches.items()):
        day = out.setdefault(day_name(when.date(), now), {})
        slot = f"{when:%H:%M}"
        if slot in day:
            raise Refused(f"Two batches start at {rollouts.short(when)}; the plan can't say that.")
        day[slot] = {"batch": n, "subnets": [{"subnet": sid, "git_revision": rev} for sid, rev in subnets]}
    return out


def plan_text(p: dict[str, Any]) -> str:
    """The plan as block-style YAML, every key and value but batch numbers quoted (JSON strings are valid
    YAML double-quoted scalars). It must never read as a Python literal: see the module's docstring."""
    q = json.dumps
    lines = []
    for day, slots in p.items():
        lines.append(f"{q(day)}:")
        for slot, spec in slots.items():
            lines += [f"  {q(slot)}:", f"    batch: {int(spec['batch'])}", "    subnets:"]
            for entry in spec["subnets"]:
                lines += [f"      - subnet: {q(entry['subnet'])}", f"        git_revision: {q(entry['git_revision'])}"]
    return "\n".join(lines) + "\n"


def expected(batches: dict[int, tuple[dt.datetime, list[tuple[str, str]]]]) -> dict[str, Any]:
    """What the new run's schedule must show, kept in the bot's state: batch -> [start, sorted [subnet id, revision]]."""
    return {str(n): [when.isoformat(), sorted([sid, rev] for sid, rev in subnets)] for n, (when, subnets) in batches.items()}


def mismatch(rollout: dict[str, Any], want: dict[str, Any]) -> str | None:
    """Why the new run's schedule (from the dashboard) isn't the plan that was asked for, or None."""
    got = {n: b for n, b in rollouts.batches(rollout) if any(isinstance(s, dict) for s in b.get("subnets") or [])}
    if sorted(str(n) for n in got) != sorted(want):
        return (f"its batches are {', '.join(str(n) for n in sorted(got)) or 'none'}, "
                f"not {', '.join(sorted(want, key=int))}")
    for n, batch in got.items():
        start, ids = want[str(n)]
        when = rollouts.when(batch.get("planned_start_time"))
        if when is None or when != dt.datetime.fromisoformat(start):
            return f"batch {n} is planned for {rollouts.short(when)}, not {rollouts.short(dt.datetime.fromisoformat(start))}"
        default = str((rollout.get("conf") or {}).get("git_revision", ""))
        got_ids = sorted([str(s.get("subnet_id")), str(s.get("git_revision") or default)] for s in batch.get("subnets") or [])
        if [i for i, _ in got_ids] != [i for i, _ in ids]:
            return f"batch {n} doesn't hold the subnets it should"
        if got_ids != ids:
            return f"batch {n} has a subnet on another GuestOS revision than asked"
    return None


def describe(moves: list[tuple[str, int | None, int]]) -> str:
    """'qj5wi added to batch 7, pae4o moved from batch 9 to batch 7', for people."""
    parts = [f"{sid[:5]} added to batch {to}" if frm is None else f"{sid[:5]} moved from batch {frm} to batch {to}"
             for sid, frm, to in moves]
    return ", ".join(parts)
