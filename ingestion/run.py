#!/usr/bin/env python3
"""Run the ticket 006 load against the live GitHub API (Step 5).

    # smoke: two pages, ~2 minutes of throttle, proves the whole path live
    SNOWFLAKE_ACCOUNT=... GITHUB_TOKEN=$(gh auth token) \\
        uv run python ingestion/run.py --max-pages 2

    # full history: issues *and* pull requests, resumable
    SNOWFLAKE_ACCOUNT=... GITHUB_TOKEN=$(gh auth token) \\
        uv run python ingestion/run.py

Why a file and not a notebook/one-liner: the full run takes ~25 minutes at the
API's 30 searches/minute, so it must be a command that can be interrupted and
re-run. dlt's "finished loading / restore from destination" (D5) makes the second
invocation continue where the first stopped — that is the property `--max-pages`
exists to demonstrate.

Costs (measured, D6): a 100-node page with bodies/comments/reviews is 5 points and
the binding limit is 30 searches/minute. The script prints both.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from github_graphql import github_graphql_source, snowflake
from github_graphql.client import GitHubGraphQLClient, connection_of, empty_page


class CappedClient(GitHubGraphQLClient):
    """A real client that stops each connection after N pages, for a bounded run."""

    def __init__(self, max_pages: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.max_pages = max_pages
        self.pages_served: dict[str, int] = {}

    def connection_page(
        self, kind: str, repo_slug: str, after: str | None
    ) -> dict[str, Any]:
        served = self.pages_served.get(kind, 0)
        if served >= self.max_pages:
            # An honest end-of-results page, not an exception: the load finishes
            # cleanly and the next run continues from the destination state.
            return empty_page(kind)
        self.pages_served[kind] = served + 1
        return super().connection_page(kind, repo_slug, after)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="apache/airflow", help="owner/name")
    parser.add_argument(
        "--max-pages", type=int, default=0, help="0 = full history; N = per connection"
    )
    parser.add_argument("--pipeline", default="github_graphql_run")
    parser.add_argument("--state-section", default="github_graphql")
    args = parser.parse_args()

    logging.getLogger("dlt").setLevel(logging.WARNING)

    token = GitHubGraphQLClient.from_environment().token
    client: GitHubGraphQLClient
    if args.max_pages:
        client = CappedClient(max_pages=args.max_pages, token=token)
    else:
        client = GitHubGraphQLClient(token=token)

    print(f"repo: {args.repo} (issues + pullRequests connections)")
    print(f"throttle: {client.min_interval:.1f}s between calls (30/minute)")
    print(
        "why not search: it stops at 1 000 results while reporting 71 822 "
        "(measured 2026-11-28)"
    )

    pipeline = snowflake.snowflake_pipeline(pipeline_name=args.pipeline)
    started = time.time()

    def pages_for(kind: str) -> Iterator[dict[str, Any]]:
        # Progress on stdout, not in dlt's logger: a long run must be watchable
        # and its partial progress must survive `tail -f`.
        for index, page in enumerate(client.pages(kind, args.repo), start=1):
            connection = connection_of(page, kind)
            print(
                f"  {kind:13s} page {index:4d} | {len(connection['nodes']):3d} nodes "
                f"| total {connection.get('totalCount', 0):6d} "
                f"| {client.points_used:5d} pts | {time.time() - started:6.0f}s",
                flush=True,
            )
            yield page

    class StreamingClient:
        """Prints page progress, delegating everything else to the real client.

        Delegation rather than re-implementation: a wrapper that only implements
        `pages()` broke the moment the fan-out was wired in
        (`'StreamingClient' object has no attribute 'detail_comments'`). Anything
        the source is allowed to call must survive being wrapped.
        """

        @property
        def calls(self) -> list[tuple[str, str | None]]:
            return client.calls

        def pages(self, kind: str, repo_slug: str) -> Iterator[dict[str, Any]]:
            return pages_for(kind)

        def detail_comments(self, repo_slug: str, number: int, skip: int = 0):
            return client.detail_comments(repo_slug, number, skip=skip)

        def detail_reviews(self, repo_slug: str, number: int, skip: int = 0):
            return client.detail_reviews(repo_slug, number, skip=skip)

    info = pipeline.run(
        github_graphql_source(
            repo_slug=args.repo,
            client=StreamingClient(),  # type: ignore[arg-type]
            state_section=args.state_section,
        )
    )

    elapsed = time.time() - started
    for package in info.load_packages:
        print(f"load {package.load_id}: {package.state}")
    print(f"points: {client.points_used} | calls: {len(client.calls)} | {elapsed:.0f}s")
    return 0 if all(p.state == "loaded" for p in info.load_packages) else 1


if __name__ == "__main__":
    raise SystemExit(main())
