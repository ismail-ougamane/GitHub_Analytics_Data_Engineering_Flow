#!/usr/bin/env python3
"""Regenerate the Step 2 fixtures from the live GitHub API.

    uv run python ingestion/tests/fixtures/refresh_fixtures.py

Why a script instead of a one-off shell command: the fixtures are the evidence
Step 2 reasons about, so "where did this JSON come from" must be answerable and
repeatable. It prints the points spent and refuses to write a page that contains
an error, so a silent failure cannot become a "fixture".

Auth: `GITHUB_TOKEN` from the environment, else the `gh` CLI session
(`gh auth token`). The token is never printed and never written (D9).
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from github_graphql import queries

# The capture query is the production query with the *page* size set to 1 (one
# item per fixture). The node fragments keep their inline windows (30 comments,
# 20 reviews, 100 reactions), because those windows are what Step 2 must pin —
# an earlier version replaced every `first: 100` in the string, which silently
# shrank the reaction window to 1 and produced a fixture that could not show
# the cap.
CAPTURE_QUERY = (
    queries.SEARCH_QUERY.replace(
        f"search(query: $q, type: ISSUE, first: {queries.SEARCH_PAGE_SIZE}, after: $after)",
        "search(query: $q, type: ISSUE, first: 1)",
    )
    .replace("($q: String!, $after: String)", "($q: String!)")
    .replace(", after: $after", "")
)

TARGETS = {
    # Chosen from the live repo because all four AC-1/2/3 signals are present.
    "pr": "repo:apache/airflow is:pr 11195 in:number",
    "issue": "repo:apache/airflow is:issue 11334 in:number",
}


def run(query: str, variables: dict[str, str]) -> dict:
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        cmd += ["-f", f"{key}={value}"]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise SystemExit(f"gh failed: {result.stderr.strip()[:400]}")
    return json.loads(result.stdout)


def token_present() -> bool:
    return (
        bool(os.environ.get("GITHUB_TOKEN"))
        or subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=False
        ).returncode
        == 0
    )


def main() -> int:
    if not token_present():
        return int(bool(sys.exit("no GITHUB_TOKEN and no gh session")))
    total = 0
    for name, expression in TARGETS.items():
        page = run(CAPTURE_QUERY, {"q": expression})
        if "errors" in page:
            raise SystemExit(f"{name}: API errors {page['errors']}")
        cost = page["data"]["rateLimit"]["cost"]
        total += cost
        path = HERE / f"search_page_{name}.json"
        path.write_text(
            json.dumps(page, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        node = page["data"]["search"]["nodes"][0]
        print(
            f"{name}: {node['__typename']} #{node['number']} -> {path.name} ({cost} pts)"
        )
    print(f"total cost: {total} points")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
