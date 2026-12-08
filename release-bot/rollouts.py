"""The IC OS rollouts, as the rollout dashboard shows them, and what to say about them.

Airflow runs each week's rollout (rollout_ic_os_to_mainnet_subnets) from Sunday 18:00 UTC.
The rollout dashboard in dm1-dre1 reads Airflow and serves each rollout's batches and the
state of every subnet in them, with no credentials. The bot reads it to answer questions
(lookups.py) and to say in #eng-release when a rollout starts, when a subnet is held by
alerts after its upgrade, when one fails, and when the rollout finishes (Bot.rollout_turn).

Reads only: pausing the rollout and upgrading a subnet outside it go through Airflow (airflow.py).
The dashboard's comments are Airflow's own task lines ("Task batch_7.wait_until_start_time.0 in
state Failed"), cut short.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable, Collection, Sequence

# In-cluster: the dashboard's service in dm1-dre1. People open the ingress instead.
API = os.environ.get("RELEASE_BOT_ROLLOUT_DASHBOARD",
                     "http://rollout-dashboard.rollout-dashboard.svc.cluster.local/api/v1/rollouts")
PAGE = "https://rollout-dashboard.dm1-dre1.dfinity.network/"
ACTIVE_SKIP = {"complete", "failed"}
# A subnet in these states hasn't been started on by its batch yet: listed, or waiting for its start time.
NOT_STARTED = {"pending", "waiting"}
# A subnet still waiting for its alerts to clear this long after the bot first saw it is said.
HOLD_SAY_S = 20 * 60
# A rollout dispatched this recently, when the bot first sees it, is announced as started.
STARTED_SAY_S = 6 * 3600
# Rollouts older than this are ignored altogether.
MAX_AGE_S = 21 * 86400
# A page alert on a subnet the rollout already upgraded, started after that upgrade, firing this
# long: the rollout is paused (Bot.pause_turn).
PAUSE_AFTER_S = 10 * 60
# The alerts Airflow's rollout gate ignores (WaitUntilNoAlertsOnSubnet in dre-airflow).
GATE_IGNORES = ("PrometheusTargetMissing", "IC_Subnet_HttpRequest_ResponseTooSlow", "ICCloudEngineSubnetInhibitor")


class Unavailable(Exception):
    """The dashboard couldn't be read. The message names how, never response text."""


def fetch(opener: Callable[..., Any] = urllib.request.urlopen, url: str = API) -> list[dict[str, Any]]:
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "dfinity-dre-release-bot"})
    try:
        with opener(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        raise Unavailable(f"rollout dashboard: HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        raise Unavailable(f"rollout dashboard: {type(exc).__name__}") from exc
    if not isinstance(data, list):
        raise Unavailable("rollout dashboard: not a list of rollouts")
    return [r for r in data if isinstance(r, dict) and r.get("name")]


def when(value: Any) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def short(when_: dt.datetime | None) -> str:
    return f"{when_:%a %d %b %H:%M} UTC" if when_ else "?"


def batches(rollout: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """The rollout's batches in order, numbered from 1 as Airflow names them (batch_1 …)."""
    raw = rollout.get("batches") or {}
    items = raw.items() if isinstance(raw, dict) else enumerate(raw)
    out = []
    for key, batch in items:
        try:
            out.append((int(key), batch))
        except (TypeError, ValueError):
            continue
    return sorted(out, key=lambda kb: kb[0])


def subnets(rollout: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    return [(n, s) for n, b in batches(rollout) for s in (b.get("subnets") or []) if isinstance(s, dict)]


def comment(subnet: dict[str, Any]) -> str:
    return " ".join(str(subnet.get("comment", "")).split())[:120]


def recent(rollouts: list[dict[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    out = []
    for r in rollouts:
        started = when(r.get("dispatch_time"))
        if started and (now - started).total_seconds() <= MAX_AGE_S:
            out.append(r)
    return out


def summary(rollouts: list[dict[str, Any]], now: dt.datetime, limit: int = 3) -> list[dict[str, Any]]:
    """The latest rollouts for the AI. A finished one is counted; an active one lists its unfinished batches."""
    out = []
    for r in recent(rollouts, now)[:limit]:
        plan = batches(r)
        done = [n for n, b in plan if all(s.get("state") == "complete" for s in b.get("subnets") or [])]
        item: dict[str, Any] = {"name": r.get("name"), "state": r.get("state"),
                                "guestos": str((r.get("conf") or {}).get("git_revision", ""))[:8],
                                "dispatched": short(when(r.get("dispatch_time"))), "note": r.get("note"),
                                "batches": len(plan), "batches_complete": len(done)}
        if r.get("state") not in ACTIVE_SKIP:
            rows = []
            for n, b in plan:
                if n in done:
                    continue
                states: dict[str, list[str]] = {}
                for s in b.get("subnets") or []:
                    states.setdefault(str(s.get("state")), []).append(str(s.get("subnet_id", ""))[:5])
                row: dict[str, Any] = {"batch": n, "planned": short(when(b.get("planned_start_time"))), "subnets": states}
                problems = [comment(s) for s in b.get("subnets") or [] if s.get("state") in ("error", "waiting_for_alerts_gone")]
                if problems:
                    row["airflow"] = problems[0]
                rows.append(row)
            item["unfinished"] = rows[:12]
            item["airflow"] = r.get("display_url")
        out.append(item)
    return out


def events(rollouts: list[dict[str, Any]], seen: dict[str, Any], now: dt.datetime) -> tuple[list[tuple[str, str]], dict[str, Any]]:
    """What to say about the rollouts since the bot last looked, and what it has seen now.

    `seen` is the bot's record ({rollout name: {"state", "held": {subnet: since}, "said": [keys]}});
    the result's record replaces it. Each event is (key, text), said once: on first sight a rollout
    is only announced if it was dispatched within STARTED_SAY_S, and only a failure is said then.
    """
    out: list[tuple[str, str]] = []
    record: dict[str, Any] = {}
    for r in recent(rollouts, now):
        name = str(r["name"])
        state = str(r.get("state", ""))
        rev = str((r.get("conf") or {}).get("git_revision", ""))[:8]
        before = dict(seen.get(name) or {})
        first = not before
        said = list(before.get("said") or [])
        held = dict(before.get("held") or {})
        mine: list[tuple[str, str]] = []
        subs = subnets(r)
        if first and state not in ACTIVE_SKIP:
            dispatched = when(r.get("dispatch_time"))
            if dispatched and (now - dispatched).total_seconds() <= STARTED_SAY_S:
                plan = batches(r)
                start = when(plan[0][1].get("planned_start_time")) if plan else None
                mine.append(("started", f"The rollout of {name} has started: GuestOS {rev} to {len(subs)} subnets in "
                                        f"{len(plan)} batches, the first on {short(start)}. Dashboard: {PAGE}"))
        if not first and state != before.get("state"):
            if state == "complete":
                mine.append(("complete", f"The rollout of {name} is complete: {len(subs)} subnets on GuestOS {rev}."))
            elif state in ("failed", "problem"):
                why = "failed or was stopped" if state == "failed" else "hit a problem Airflow is retrying"
                mine.append((f"state:{state}", f"The rollout of {name} {why}. DRE please take a look: "
                                               f"{r.get('display_url') or PAGE}"))
        # An active rollout, or one seen before it finished: a hold it had must still be closed.
        if state not in ACTIVE_SKIP or not first:
            for n, s in subs:
                sid = str(s.get("subnet_id", ""))
                st = s.get("state")
                if st == "error":
                    mine.append((f"error:{sid}:{comment(s)}",
                                 f"The rollout of {name} hit an error on subnet {sid[:5]} (batch {n}): {comment(s)}. "
                                 f"DRE please take a look: {s.get('display_url') or r.get('display_url') or PAGE}"))
                if st == "waiting_for_alerts_gone":
                    since = when(held.get(sid)) or now
                    held[sid] = since.isoformat()
                    if (now - since).total_seconds() >= HOLD_SAY_S:
                        mine.append((f"held:{sid}:{n}",
                                     f"The rollout of {name} is held: subnet {sid[:5]} (batch {n}) was upgraded, but "
                                     f"alerts on it haven't cleared for {int((now - since).total_seconds() // 60)} "
                                     f"minutes, and the rollout waits for them. Airflow: "
                                     f"{s.get('display_url') or r.get('display_url') or PAGE}"))
                elif sid in held:
                    if f"held:{sid}:{n}" in said and st == "complete":
                        goes_on = "" if state == "complete" else "; the rollout goes on"
                        mine.append((f"cleared:{sid}:{n}", f"Subnet {sid[:5]} (batch {n}) of {name} is upgraded and "
                                                           f"its alerts have cleared{goes_on}."))
                    held.pop(sid)
        fresh = [(k, t) for k, t in mine if k not in said]
        out.extend(fresh)
        # Every key for the rollout's lifetime: recent() drops the whole record once the rollout is old.
        record[name] = {"state": state, "held": held, "said": said + [k for k, _ in fresh]}
    return out, record


def upgraded(rollouts: list[dict[str, Any]], now: dt.datetime) -> dict[str, tuple[dict[str, Any], int, dt.datetime]]:
    """Subnets an active rollout has already upgraded: {subnet id: (rollout, batch, when the batch started)}."""
    out: dict[str, tuple[dict[str, Any], int, dt.datetime]] = {}
    for r in recent(rollouts, now):
        if r.get("state") in ACTIVE_SKIP:
            continue
        for n, b in batches(r):
            started = when(b.get("actual_start_time"))
            for s in b.get("subnets") or []:
                if started and s.get("state") == "complete":
                    out[str(s.get("subnet_id", ""))] = (r, n, started)
    return out


def in_progress(rollouts: list[dict[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    """The recent rollouts still in progress that upgrade for real (not simulated)."""
    return [r for r in recent(rollouts, now) if r.get("state") not in ACTIVE_SKIP
            and (r.get("conf") or {}).get("simulate") is False]


def active(rollouts: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any] | None:
    """The newest recent rollout still in progress that upgrades for real (not simulated), or None."""
    going = in_progress(rollouts, now)
    if not going:
        return None
    return max(going, key=lambda r: when(r.get("dispatch_time")) or now)


def in_plan(rollout: dict[str, Any], name: str) -> list[tuple[int, dict[str, Any]]]:
    """The rollout's subnets whose id is `name` or starts with it: (batch, subnet) each."""
    return [(n, s) for n, s in subnets(rollout) if str(s.get("subnet_id", "")).startswith(name)]


def planned(rollout: dict[str, Any], batch: int) -> str:
    """When a batch of the rollout is planned to start, for people."""
    return short(when(dict(batches(rollout)).get(batch, {}).get("planned_start_time")))


def pause_key_rollout(key: str) -> str:
    """The rollout a pause key ("pause:<rollout>:<subnet>:<alert>") is about. Rollout names may hold
    colons (manual__2026-11-25T11:07:06+00:00); subnet ids and alert names don't."""
    return key.removeprefix("pause:").rsplit(":", 2)[0]


def pause_reason(rollouts: list[dict[str, Any]], alerts: Sequence[tuple[str, str, float]],
                 now: dt.datetime, acted: Collection[str] = ()) -> tuple[str, str, str] | None:
    """Why to pause the rollout now, if at all: (key, why, Airflow link).

    `alerts` are the page alerts firing on IC mainnet, as (alert name, subnet id, seconds
    active), those the gate ignores left out. A reason is one on a subnet the active rollout
    already upgraded, that started after its batch started (an alert older than the upgrade,
    like a subnet stalled for weeks, isn't the release's) and has been active PAUSE_AFTER_S.
    The oldest such alert not in `acted` (keys already paused for or said) wins, so a new
    alert still counts while an old one keeps firing after DRE resumed the rollout.
    """
    done = upgraded(rollouts, now)
    found = []
    for name, sid, active_s in alerts:
        if sid not in done or name in GATE_IGNORES:
            continue
        r, n, started = done[sid]
        since = now - dt.timedelta(seconds=active_s)
        if since > started and active_s >= PAUSE_AFTER_S and f"pause:{r['name']}:{sid}:{name}" not in acted:
            found.append((active_s, name, sid, r, n))
    if not found:
        return None
    active_s, name, sid, r, n = max(found, key=lambda f: f[0])
    why = (f"{name} has been firing for {int(active_s // 60)} minutes on subnet {sid[:5]}, which the rollout "
           f"of {r['name']} upgraded in batch {n}; it started after that upgrade.")
    return f"pause:{r['name']}:{sid}:{name}", why, str(r.get("display_url") or PAGE)
