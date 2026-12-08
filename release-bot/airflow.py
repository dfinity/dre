"""Pausing the IC OS rollout in Airflow, and starting a one-subnet upgrade: the bot's two writes there.

Airflow's REST API in dm1-dre1 takes only login sessions (the FAB auth manager, no basic
auth), so the bot logs in the way the rollout dashboard does: the login page's CSRF token,
then the login form, then API calls with the session cookie. It reads a DAG, pauses it, and
starts a run of the one-subnet DAG, nothing else. Pausing `rollout_ic_os_to_mainnet_subnets` lets
a running task finish and starts nothing new; a DRE member resumes it in Airflow. A run of
`deploy_ic_os_to_mainnet_subnet` upgrades one subnet the way a rollout batch does: it waits for the
version to be elected and for its start time, submits the subnet's proposal unless one exists
already, waits for DRE's vote and for the subnet's alerts to clear.

The credentials come from a file (the release-bot-airflow secret, a copy of the rollout
dashboard's login): a URL with them in it ("https://user:password@host/", as the dashboard
keeps it), one line "user:password", two lines (user, then password), "username=…"/"password=…"
lines, or a JSON object with "username" and "password". They're never logged or said.
"""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

BASE = os.environ.get("RELEASE_BOT_AIRFLOW_URL", "https://airflow.dm1-dre1.dfinity.network").rstrip("/")
CREDENTIALS_FILE = os.environ.get("RELEASE_BOT_AIRFLOW_CREDENTIALS_FILE", "/var/run/release-bot-airflow/credentials")
SUBNETS_DAG = "rollout_ic_os_to_mainnet_subnets"
DEPLOY_DAG = "deploy_ic_os_to_mainnet_subnet"
CSRF_RE = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"|value="([^"]+)"[^>]*name="csrf_token"')


class AirflowError(Exception):
    """A failed Airflow call. The message names the call and how it failed, never response text."""


def read_credentials(path: str | None = None) -> tuple[str, str] | None:
    """(user, password) from DRE's file (CREDENTIALS_FILE unless `path`), or None when there is no usable file."""
    try:
        return parse_credentials(Path(path or CREDENTIALS_FILE).read_text())
    except OSError:
        return None


def parse_credentials(text: str) -> tuple[str, str] | None:
    """(user, password) from the credential file's text, in any of its layouts, or None."""
    raw = text.strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("username") and data.get("password"):
            return str(data["username"]), str(data["password"])
        return None
    except ValueError:
        pass
    if raw.startswith(("https://", "http://")):
        url = urllib.parse.urlsplit(raw)
        if url.username and url.password:
            return urllib.parse.unquote(url.username), urllib.parse.unquote(url.password)
        return None
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    pairs = dict(line.split("=", 1) for line in lines if "=" in line)
    keys = {k.strip().lower(): v.strip() for k, v in pairs.items()}
    if keys.get("username") and keys.get("password"):
        return keys["username"], keys["password"]
    if len(lines) == 2:
        return lines[0], lines[1]
    if len(lines) == 1 and ":" in lines[0]:
        user, password = lines[0].split(":", 1)
        return (user, password) if user and password else None
    return None


class Airflow:
    """A logged-in session with Airflow's webserver, for reading and pausing a DAG."""

    def __init__(self, user: str, password: str, base: str = BASE,
                 open_: Callable[..., Any] | None = None) -> None:
        self.user = user
        self.password = password
        self.base = base
        jar = http.cookiejar.CookieJar()
        self.open = open_ or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)).open
        self.logged_in = False

    def call(self, method: str, path: str, body: bytes | None = None, content_type: str = "",
             referer: str = "") -> tuple[int, bytes]:
        headers = {"User-Agent": "dfinity-dre-release-bot", "Accept": "application/json, text/html"}
        if content_type:
            headers["Content-Type"] = content_type
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            with self.open(req, timeout=30) as resp:
                return int(getattr(resp, "status", 200)), resp.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code, b""
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise AirflowError(f"Airflow {method} {path.split('?')[0]}: {type(exc).__name__}") from exc

    def login(self) -> None:
        status, page = self.call("GET", "/login/")
        m = CSRF_RE.search(page.decode(errors="replace"))
        if status != 200 or not m:
            raise AirflowError(f"Airflow login page: HTTP {status}" if status != 200 else "Airflow login page: no CSRF token")
        form = urllib.parse.urlencode({"csrf_token": m.group(1) or m.group(2), "username": self.user,
                                       "password": self.password}).encode()
        # Over HTTPS, the login form's CSRF check needs a Referer from the same site (Flask-WTF's
        # strict mode): without one, the login is refused with HTTP 400. The rollout dashboard sends it too.
        status, _ = self.call("POST", "/login/", form, "application/x-www-form-urlencoded", referer=self.base + "/login/")
        if status >= 400:
            raise AirflowError(f"Airflow login: HTTP {status}")
        self.logged_in = True

    def api(self, method: str, path: str, body: Any = None, conflict_ok: bool = False) -> dict[str, Any]:
        """One REST call with the session; logs in first, and once more if the session expired.

        With `conflict_ok`, an HTTP 409 (it exists already) is the answer {"conflict": True}.
        """
        data = json.dumps(body).encode() if body is not None else None
        for attempt in (1, 2):
            if not self.logged_in:
                self.login()
            status, raw = self.call(method, "/api/v1" + path, data, "application/json" if data else "")
            if status in (401, 403) and attempt == 1:
                self.logged_in = False
                continue
            if status == 409 and conflict_ok:
                return {"conflict": True}
            if status != 200:
                raise AirflowError(f"Airflow {method} /api/v1{path.split('?')[0]}: HTTP {status}")
            try:
                out = json.loads(raw)
            except ValueError as exc:  # the login page instead of JSON: the login didn't take
                raise AirflowError(f"Airflow {method} /api/v1{path.split('?')[0]}: not logged in") from exc
            if not isinstance(out, dict):
                raise AirflowError(f"Airflow {method} /api/v1{path.split('?')[0]}: unexpected answer")
            return out
        raise AirflowError(f"Airflow {method} /api/v1{path.split('?')[0]}: refused after logging in again")

    def dag(self, dag_id: str = SUBNETS_DAG) -> dict[str, Any]:
        return self.api("GET", f"/dags/{dag_id}")

    def pause(self, dag_id: str = SUBNETS_DAG) -> bool:
        """Pause `dag_id`. True when Airflow says it is paused."""
        out = self.api("PATCH", f"/dags/{dag_id}?update_mask=is_paused", {"is_paused": True})
        return out.get("is_paused") is True

    def unfinished_runs(self, dag_id: str = DEPLOY_DAG, page: int = 100, max_pages: int = 20) -> list[dict[str, Any]]:
        """The runs of `dag_id` queued or running, each with its run id and conf: every page of them.
        More than `max_pages` pages is an error, not a partial answer."""
        out: list[dict[str, Any]] = []
        for n in range(max_pages):
            got = self.api("GET", f"/dags/{dag_id}/dagRuns?state=queued&state=running&limit={page}&offset={n * page}")
            runs = got.get("dag_runs")
            rows = [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
            out.extend(rows)
            total = got.get("total_entries")
            if len(rows) < page or (isinstance(total, int) and len(out) >= total):
                return out
        raise AirflowError(f"Airflow GET /api/v1/dags/{dag_id}/dagRuns: more than {max_pages * page} unfinished runs")

    def runs_since(self, since: Any, dag_id: str = DEPLOY_DAG, page: int = 100, max_pages: int = 20) -> list[str]:
        """The ids of every run of `dag_id` (in any state) whose logical date is `since` (a datetime) or later."""
        when = urllib.parse.quote(since.isoformat(), safe="")
        out: list[str] = []
        for n in range(max_pages):
            got = self.api("GET", f"/dags/{dag_id}/dagRuns?execution_date_gte={when}&limit={page}&offset={n * page}")
            runs = got.get("dag_runs")
            rows = [str(r.get("dag_run_id", "")) for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
            out.extend(rows)
            total = got.get("total_entries")
            if len(rows) < page or (isinstance(total, int) and len(out) >= total):
                return out
        raise AirflowError(f"Airflow GET /api/v1/dags/{dag_id}/dagRuns: more than {max_pages * page} runs since {since}")

    def trigger(self, run_id: str, conf: dict[str, Any], dag_id: str = DEPLOY_DAG) -> bool:
        """Start a run of `dag_id` named `run_id` with `conf` as its params. True when it started now,
        False when a run of that name exists already (started before: the same request again)."""
        out = self.api("POST", f"/dags/{dag_id}/dagRuns", {"dag_run_id": run_id, "conf": conf}, conflict_ok=True)
        if out.get("conflict"):
            return False
        if out.get("dag_run_id") != run_id:
            raise AirflowError(f"Airflow POST /api/v1/dags/{dag_id}/dagRuns: unexpected answer")
        return True


def run_page(dag_id: str, run_id: str) -> str:
    """A run's grid page in Airflow, for people."""
    return f"{BASE}/dags/{dag_id}/grid?dag_run_id={urllib.parse.quote(run_id, safe='')}"
