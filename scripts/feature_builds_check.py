"""
CI check of feature-builds.yaml and feature-owners.yaml.

Run from the repository root:

    PYTHONPATH=release-controller rye run python3 scripts/feature_builds_check.py

It checks the schema of both files, that build names are unique, that `until`
is a Thursday that has not passed, that each confirmer is listed in
feature-owners.yaml, and that every target subnet exists in the registry
(fetched from the public IC API unless --subnets-file is given).
"""

import argparse
import datetime
import json
import os
import pathlib
import sys
import time
import typing
import urllib.request

import feature_builds
import yaml

IC_API_SUBNETS = "https://ic-api.internetcomputer.org/api/v3/subnets?format=json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--builds", default="feature-builds.yaml", type=pathlib.Path)
    parser.add_argument("--owners", default="feature-owners.yaml", type=pathlib.Path)
    parser.add_argument(
        "--subnets-file",
        type=pathlib.Path,
        help="JSON list of subnet ids to use instead of fetching them from the IC API",
    )
    return parser.parse_args()


def fetch_subnets() -> set[str]:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(IC_API_SUBNETS, headers={"user-agent": "dre-feature-builds-check"})
            with urllib.request.urlopen(req, timeout=30) as response:
                return {s["subnet_id"] for s in json.loads(response.read().decode())["subnets"]}
        except Exception as e:  # network or format problem: retry, then report
            last_error = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not fetch the subnet list from {IC_API_SUBNETS}: {last_error}")


def load_yaml(path: pathlib.Path) -> typing.Any:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def summary(line: str) -> None:
    print(line)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            print(line, file=f)


def main() -> int:
    args = parse_args()
    builds = load_yaml(args.builds)
    owners = load_yaml(args.owners)
    known_subnets: set[str] | None = None
    if feature_builds.target_subnets(builds):
        if args.subnets_file:
            known_subnets = set(json.loads(args.subnets_file.read_text()))
        else:
            known_subnets = fetch_subnets()
    now = datetime.datetime.now(datetime.timezone.utc)
    errors = feature_builds.check_all(builds, owners, known_subnets, now)
    if errors:
        for e in errors:
            summary(f"❌ ERROR: {e}")
        return 1
    count = len(builds.get("builds") or []) if isinstance(builds, dict) else 0
    summary(f"✅ SUCCESS: feature-builds.yaml ({count} build(s)) and feature-owners.yaml are valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
