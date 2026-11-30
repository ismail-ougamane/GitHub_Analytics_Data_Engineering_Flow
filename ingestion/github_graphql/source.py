"""The dlt source for ticket 006: issues and pull requests from GitHub GraphQL.

Shape of the output (D3):

    issues                      one row per issue AND per pull request
    issues__comments            }
    issues__reactions           }  child tables, linked by _dlt_parent_id (AC-4)
    issues__labels              }
    issues__assignees           }
    pull_requests               PR-only fields + reviews
    pull_requests__reviews      child table

Paging and throttling belong to the client (`client.py`); this module only
decides what a row is and how it is annotated. That split is what lets the tests
run the whole source against a fake client with no network (D10).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import dlt

from github_graphql import normalize
from github_graphql.client import GitHubGraphQLClient, GraphQLClient
from github_graphql.normalize import top_up_comments, top_up_reviews

DEFAULT_REPO = "apache/airflow"


def _pages(
    client: GraphQLClient, kind: str, repo_slug: str
) -> Iterator[dict[str, Any]]:
    for payload in client.pages(kind, repo_slug):
        if payload.get("errors"):
            raise RuntimeError(f"GitHub GraphQL returned errors: {payload['errors']}")
        yield payload


def _issue_rows(client: GraphQLClient, repo_slug: str) -> Iterator[dict[str, Any]]:
    for payload in _pages(client, "issues", repo_slug):
        issues, _ = normalize.split_page(payload, "issues")
        yield from _complete_comments(client, repo_slug, issues)


def _complete_comments(
    client: GraphQLClient, repo_slug: str, rows: list[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    """Top up truncated comment lists **in batches**, then yield the rows (D7).

    The inline window is 5 because of GitHub's node budget, so most items need
    more. Fetching them one request per item made a page take 285 s (~21 h for
    the full history); aliasing 20 items into one query brings that to a single
    request per batch, measured at 1.7 s.

    Every row is yielded even if its fan-out fails to finish: `comments_total_count`
    and `comments_complete` let a consumer see exactly what it has.
    """
    incomplete = {
        row["number"]: (len(row.get("comments") or []), None)
        for row in rows
        if (row.get("comments_total_count") or 0) > len(row.get("comments") or [])
    }
    if incomplete:
        result = client.batched_comments(repo_slug, incomplete)  # type: ignore[attr-defined]
        for row in rows:
            fetched = result.get(row["number"])
            if not fetched:
                continue
            extra = list(fetched.get("nodes") or [])
            if extra:
                row["comments"] = list(row.get("comments") or []) + extra
                top_up_comments(row, extra)
    yield from rows


def _pull_request_rows(
    client: GraphQLClient, repo_slug: str
) -> Iterator[dict[str, Any]]:
    for payload in _pages(client, "pull_requests", repo_slug):
        _, pull_requests = normalize.split_page(payload, "pull_requests")
        for row in pull_requests:
            total = row.get("reviews_total_count")
            inline = len(row.get("reviews") or [])
            if total is not None and total > inline:
                extra = list(
                    client.detail_reviews(repo_slug, row["number"], skip=inline)
                )
                if extra:
                    row["reviews"] = list(row.get("reviews") or []) + extra
                    top_up_reviews(row, extra)
            yield row


@dlt.source(name="github_graphql")
def github_graphql_source(
    repo_slug: str = DEFAULT_REPO,
    client: GraphQLClient | None = None,
    state_section: str = "github_graphql",
) -> Any:
    """Issues and pull requests for one repository (D5: full history on first run).

    `client` is injectable so tests can replay captured pages; in production it
    defaults to the real HTTP client, which reads `GITHUB_TOKEN` (D9).

    `state_section` names the dlt state section that holds the `updatedAt`
    cursor. dlt scopes incremental state by that section, so two runs that must
    not share progress (a test, or a second repository loaded into the same
    pipeline) can be given different sections instead of relying on dlt's
    default, which is shared by every load of the same resource name.
    """
    graphql_client: GraphQLClient = client or GitHubGraphQLClient.from_environment()

    @dlt.resource(
        name="issues",
        primary_key="number",
        write_disposition="merge",
        # dlt scopes a resource's incremental state by its section. Making it a
        # parameter is what lets a test (or a second repository) avoid inheriting
        # another run's `updatedAt` cursor.
        section=state_section,
    )
    def issues(
        # B008 is dlt's documented idiom: the incremental is a resource hint and
        # must be bound at definition time, not inside the generator body.
        updated_at: Any = dlt.sources.incremental(  # noqa: B008
            "updatedAt",
            initial_value=None,
            primary_key=("number",),
        ),
    ) -> Iterator[dict[str, Any]]:
        # D5: no initial value means the cursor starts empty, so the first run
        # pages the whole history; later runs only see newer `updatedAt`.
        for row in _issue_rows(graphql_client, repo_slug):
            if (
                updated_at.last_value
                and row.get("updatedAt")
                and row["updatedAt"] < updated_at.last_value
            ):
                continue
            yield row

    @dlt.resource(
        name="pull_requests",
        primary_key="number",
        write_disposition="merge",
    )
    def pull_requests() -> Iterator[dict[str, Any]]:
        yield from _pull_request_rows(graphql_client, repo_slug)

    return issues, pull_requests


__all__ = ["DEFAULT_REPO", "github_graphql_source"]
