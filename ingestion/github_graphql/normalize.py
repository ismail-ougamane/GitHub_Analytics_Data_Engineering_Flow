"""Shape a raw GraphQL node into dlt rows (D3, D4).

Two rules, both testable without dlt:

1. **`__typename` routes.** Every node becomes an `issues` row; a
   `PullRequest` additionally becomes a `pull_requests` row carrying the PR-only
   fields plus its reviews.
2. **Child lists are flattened to the parent id**, not left as opaque dicts, so
   the AC-4 assertion (`_dlt_parent_id` on every child table) is about data we
   actually produced. Element keys are already relational columns (`login`,
   `name`, `content`, …), so nothing is nested more than one level.

`bodyText` is preferred over `bodyHTML`: the raw layer should not carry markup
for analytics, and `bodyText` is the field the fixture proves exists.
"""

from __future__ import annotations

from typing import Any

#: Issue-level child tables, in the order the ticket lists them (AC-1).
ISSUE_CHILD_LISTS = {
    "comments": "comments",
    "reactions": "reactions",
    "labels": "labels",
    "assignees": "assignees",
}

#: PR-only child tables (AC-3).
PULL_REQUEST_CHILD_LISTS = {"reviews": "reviews"}

ISSUE_SCALARS = (
    "number",
    "title",
    "state",
    "url",
    "createdAt",
    "updatedAt",
    "closedAt",
    "bodyText",
)

PULL_REQUEST_SCALARS = (
    "merged",
    "mergedAt",
    "mergeable",
    "mergeStateStatus",
    "isDraft",
    "additions",
    "deletions",
    "changedFiles",
)


def _author(node: dict[str, Any]) -> str | None:
    author = node.get("author") or {}
    return author.get("login")


def _merged_by(node: dict[str, Any]) -> str | None:
    merged_by = node.get("mergedBy") or {}
    return merged_by.get("login")


def _merge_commit(node: dict[str, Any]) -> str | None:
    commit = node.get("mergeCommit") or {}
    return commit.get("oid")


def _children(
    node: dict[str, Any], lists: dict[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """Copy the *connection's nodes* verbatim; dlt normalises them into child tables.

    The API returns a GraphQL connection (`{totalCount, pageInfo, nodes}`), not a
    list. Passing the connection through would make dlt iterate its keys and
    produce a child table whose only column is `value` filled with the strings
    `totalCount`/`nodes` — which is exactly what the first probe of this step
    produced. The list is `nodes`; the counts live on the parent row instead.
    """
    children: dict[str, list[dict[str, Any]]] = {}
    for source, table in lists.items():
        connection = node.get(source) or {}
        children[table] = list(connection.get("nodes") or [])
    return children


def _connection_total(node: dict[str, Any], name: str) -> int | None:
    connection = node.get(name) or {}
    total = connection.get("totalCount")
    return int(total) if total is not None else None


def issue_row(node: dict[str, Any]) -> dict[str, Any]:
    """One row for the `issues` table — for an `Issue` *and* for a `PullRequest`."""
    row: dict[str, Any] = {
        "number": node["number"],
        "node_type": node.get("__typename"),
    }
    row.update({field: node.get(field) for field in ISSUE_SCALARS if field != "number"})
    row["author_login"] = _author(node)
    # D7: the API's own totals sit next to the loaded rows, so a consumer can
    # tell "3 labels" from "3 labels of 11" without querying GitHub again.
    for name in ISSUE_CHILD_LISTS:
        row[f"{name}_total_count"] = _connection_total(node, name)
    row["comments_has_more"] = bool(
        ((node.get("comments") or {}).get("pageInfo") or {}).get("hasNextPage")
    )
    row.update(_children(node, ISSUE_CHILD_LISTS))
    return row


def pull_request_row(node: dict[str, Any]) -> dict[str, Any] | None:
    """A row for `pull_requests`.

    No longer keyed on `__typename`: the `issues` connection returns pull requests
    as `Issue` nodes, so the discriminator moved to *which query produced the
    node* (see `split_page`). A node without the PR-only fields is still rejected,
    which keeps the function honest when called directly.
    """
    if "additions" not in node and "merged" not in node:
        return None
    row: dict[str, Any] = {"number": node["number"]}
    row["author_login"] = _author(node)
    row.update({field: node.get(field) for field in PULL_REQUEST_SCALARS})
    row["merged_by_login"] = _merged_by(node)
    row["merge_commit_sha"] = _merge_commit(node)
    row["reviews_total_count"] = _connection_total(node, "reviews")
    row["reviews_has_more"] = bool(
        ((node.get("reviews") or {}).get("pageInfo") or {}).get("hasNextPage")
    )
    row.update(_children(node, PULL_REQUEST_CHILD_LISTS))
    return row


def split_page(
    payload: dict[str, Any],
    kind: str = "issues",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split one connection page into (issue rows, pull-request rows).

    `kind` selects the connection: `issues` carries issues *and* pull requests (as
    `Issue` nodes — which is why PR detection can no longer rely on `__typename`),
    `pull_requests` carries PR nodes with the AC-3 fields.

    A PR seen through the `issues` connection yields only an `issues` row: the PR
    row comes from the `pull_requests` connection, where `additions`, `merged` and
    `reviews` actually exist.
    """
    nodes = (connection_of(payload, kind).get("nodes")) or []
    issues: list[dict[str, Any]] = []
    pull_requests: list[dict[str, Any]] = []
    for node in nodes:
        if not node or "number" not in node:
            continue
        # A PR node carries labels/assignees/reactions on both connections, so an
        # `issues` row built from either is complete. (When the PR query briefly
        # dropped those lists, an issue row from it was `labels_total_count: None`
        # and would have blanked real data on merge — the two tests
        # `test_a_pull_request_page_emits_only_pull_request_rows` and
        # `test_an_issue_row_on_a_pr_node_would_be_incomplete` exist to catch a
        # regression of that kind, by asserting the PR query really does include
        # them.)
        issues.append(issue_row(node))
        if kind == "pull_requests":
            pr_row = pull_request_row(node)
            if pr_row is not None:
                pull_requests.append(pr_row)
    return issues, pull_requests


def top_up_comments(row: dict[str, Any], extra: list[dict[str, Any]]) -> None:
    """Record that comments were completed by fan-out (D7).

    Kept as a separate, explicit counter rather than recomputing totals: the
    point of the column is that a consumer can tell an inline page from a
    completed list without re-deriving it from GitHub's metadata.
    """
    row["comments_fetched_by_fan_out"] = len(extra)
    row["comments_complete"] = True


def top_up_reviews(row: dict[str, Any], extra: list[dict[str, Any]]) -> None:
    """Same contract as `top_up_comments`, for reviews."""
    row["reviews_fetched_by_fan_out"] = len(extra)
    row["reviews_complete"] = True


def connection_of(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    """The connection object inside a response.

    Delegates to the client's mapping: GitHub returns `repository.pullRequests`,
    and a snake_case lookup here produced a `KeyError` in production.
    """
    from github_graphql.client import connection_of as client_connection_of

    return client_connection_of(payload, kind)
