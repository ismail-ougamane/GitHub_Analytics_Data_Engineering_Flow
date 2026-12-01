"""The GraphQL contract with GitHub: the query text and its response shape.

Why one string and not a query DSL: the query is the *interface* of this source.
Keeping it as literal text means a reviewer can diff it against GitHub's schema
(`gh api graphql -f query=...`), and Step 2's tests can assert on the fields it
asks for without executing it.

Decisions this file encodes (see the ticket doc):
- D3 — one `search` call; `__typename` routes the node to `issues` /
  `pull_requests`;
- D7 — 30 comments and 20 reviews inline (the measured 5-point page), with
  `pageInfo.hasNextPage` as the fan-out trigger; reactions/labels/assignees are
  read inline and capped at 100.
"""

from __future__ import annotations

import re

#: Page size for **both** connections. Measured (2026-11-28, apache/airflow).
#:
#: Two separate GitHub limits were hit while loading the full history, and both
#: were fixed by *reducing what one request asks for*:
#:
#:   1. **Compute timeout (504)** — unrelated to the 1 000-result search cap.
#:      issues at page 100 → 6.5 s early, 38 s at page 11, 504 by page 49.
#:      At page 50 → 3.7 s mean, stable. Same for pullRequests (7 s → 6.9 s).
#:   2. **`RESOURCE_LIMITS_EXCEEDED`** — a *partial* response where GitHub nulls
#:      every `comments.nodes[].bodyText` past a node budget. It struck at issues
#:      page 153, and it is a function of nodes-per-query: 50 issues × 30
#:      comments × nested author objects. Comment *volume* there was ordinary
#:      (worst single issue: 77), so the fix is a smaller inline window, not a
#:      smaller page.
#:
#: Hence: 50 items per page, and the comment window small enough that a page can
#: never approach the node budget. Anything beyond `COMMENTS_INLINE` is fetched
#: by the fan-out query (`DETAIL_QUERY`), which pages a *single* item and so
#: cannot hit the limit. `comments_total_count` on the parent row records the
#: real total, so the truncation is never silent (D7).
SEARCH_PAGE_SIZE = 50
COMMENTS_INLINE = 5
REVIEWS_INLINE = 20
WIDE_LIST_CAP = 100

#: `pullRequests` nests five connections per node and is the heaviest query; it
#: keeps 50 items but the same small comment window, for the same node-budget
#: reason (`RESOURCE_LIMITS_EXCEEDED` at issues page 153). Reviews stay wider
#: because a review is a single row with no nested author list beyond `login`.
PR_PAGE_SIZE = 50
PR_COMMENTS_INLINE = COMMENTS_INLINE
PR_REVIEWS_INLINE = 10

#: Field and alias names the pipeline expects on every search node.
ISSUE_FIELDS = (
    "__typename",
    "number",
    "title",
    "state",
    "url",
    "createdAt",
    "updatedAt",
    "closedAt",
    "author",
    "bodyText",
    "comments",
    "reactions",
    "labels",
    "assignees",
)

#: PR-only additions (AC-2/AC-3 of ticket 006).
PULL_REQUEST_FIELDS = (
    "merged",
    "mergedAt",
    "mergedBy",
    "mergeCommit",
    "mergeable",
    "mergeStateStatus",
    "isDraft",
    "additions",
    "deletions",
    "changedFiles",
    "reviews",
)

#: Deliberately absent. The ticket lists these as out of scope; a test enforces
#: that they never creep back in ("it was one line" is how schemas grow).
OUT_OF_SCOPE_FIELDS = (
    "statusCheckRollup",
    "milestone",
    "timelineItems",
    "projectItems",
    "reviewRequests",
    "comments_totalCount_only",
    "commits",
)

_FRAGMENT_ISSUE = f"""
... on Issue {{
  __typename
  number
  title
  state
  url
  createdAt
  updatedAt
  closedAt
  author {{ login }}
  bodyText
  comments(first: {COMMENTS_INLINE}) {{
    totalCount
    pageInfo {{ hasNextPage }}
    nodes {{ databaseId bodyText createdAt updatedAt author {{ login }} }}
  }}
  reactions(first: {WIDE_LIST_CAP}) {{
    totalCount
    nodes {{ content createdAt user {{ login }} }}
  }}
  labels(first: {WIDE_LIST_CAP}) {{
    totalCount
    nodes {{ name color description }}
  }}
  assignees(first: {WIDE_LIST_CAP}) {{
    totalCount
    nodes {{ login name }}
  }}
}}"""

_FRAGMENT_PULL_REQUEST = f"""
... on PullRequest {{
  __typename
  number
  title
  state
  url
  createdAt
  updatedAt
  closedAt
  author {{ login }}
  bodyText
  merged
  mergedAt
  mergedBy {{ login }}
  mergeCommit {{ oid }}
  mergeable
  mergeStateStatus
  isDraft
  additions
  deletions
  changedFiles
  comments(first: {COMMENTS_INLINE}) {{
    totalCount
    pageInfo {{ hasNextPage }}
    nodes {{ databaseId bodyText createdAt updatedAt author {{ login }} }}
  }}
  reactions(first: {WIDE_LIST_CAP}) {{
    totalCount
    nodes {{ content createdAt user {{ login }} }}
  }}
  labels(first: {WIDE_LIST_CAP}) {{
    totalCount
    nodes {{ name color description }}
  }}
  assignees(first: {WIDE_LIST_CAP}) {{
    totalCount
    nodes {{ login name }}
  }}
  reviews(first: {REVIEWS_INLINE}) {{
    totalCount
    pageInfo {{ hasNextPage }}
    nodes {{ databaseId state bodyText submittedAt author {{ login }} }}
  }}
}}"""

#: The issue connection: fully pageable, unlike `search`.
#:
#: Why not search (measured 2026-11-28 against apache/airflow): `search` stops at
#: **1 000 results** (`hasNextPage` becomes false at page 10) while reporting
#: `issueCount: 71 822`, so a "full history" through it is impossible and the gap
#: is invisible. `repository.issues` / `repository.pullRequests` page without that
#: cap (verified 12 pages deep, `hasNextPage: true`), which is what D5 promises.
#:
#: Shape note: `issues` *includes* pull requests as `Issue` nodes, so it carries the
#: AC-1 children; `pullRequests` carries the AC-3 fields on its own nodes.
ISSUES_QUERY = f"""
query Issues($owner: String!, $name: String!, $after: String) {{
  rateLimit {{ cost remaining resetAt }}
  repository(owner: $owner, name: $name) {{
    issues(first: {SEARCH_PAGE_SIZE}, after: $after, orderBy: {{field: UPDATED_AT, direction: ASC}}) {{
      totalCount
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        __typename
        number
        title
        state
        url
        createdAt
        updatedAt
        closedAt
        author {{ login }}
        bodyText
        comments(first: {COMMENTS_INLINE}) {{
          totalCount
          pageInfo {{ hasNextPage }}
          nodes {{ databaseId bodyText createdAt updatedAt author {{ login }} }}
        }}
        reactions(first: {WIDE_LIST_CAP}) {{
          totalCount
          nodes {{ content createdAt user {{ login }} }}
        }}
        labels(first: {WIDE_LIST_CAP}) {{
          totalCount
          nodes {{ name color description }}
        }}
        assignees(first: {WIDE_LIST_CAP}) {{
          totalCount
          nodes {{ login name }}
        }}
      }}
    }}
  }}
}}
"""

PULL_REQUESTS_QUERY = f"""
query PullRequests($owner: String!, $name: String!, $after: String) {{
  rateLimit {{ cost remaining resetAt }}
  repository(owner: $owner, name: $name) {{
    pullRequests(first: {PR_PAGE_SIZE}, after: $after, orderBy: {{field: UPDATED_AT, direction: ASC}}) {{
      totalCount
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        __typename
        number
        title
        state
        url
        createdAt
        updatedAt
        closedAt
        author {{ login }}
        bodyText
        merged
        mergedAt
        mergedBy {{ login }}
        mergeCommit {{ oid }}
        mergeable
        mergeStateStatus
        isDraft
        additions
        deletions
        changedFiles
        comments(first: {PR_COMMENTS_INLINE}) {{
          totalCount
          pageInfo {{ hasNextPage }}
          nodes {{ databaseId bodyText createdAt updatedAt author {{ login }} }}
        }}
        reactions(first: {WIDE_LIST_CAP}) {{
          totalCount
          nodes {{ content createdAt user {{ login }} }}
        }}
        labels(first: {WIDE_LIST_CAP}) {{
          totalCount
          nodes {{ name color description }}
        }}
        assignees(first: {WIDE_LIST_CAP}) {{
          totalCount
          nodes {{ login name }}
        }}
        reviews(first: {PR_REVIEWS_INLINE}) {{
          totalCount
          pageInfo {{ hasNextPage }}
          nodes {{ databaseId state bodyText submittedAt author {{ login }} }}
        }}
      }}
    }}
  }}
}}
"""

#: Kept for the fan-out path and the fixtures' provenance; not used for paging.
SEARCH_QUERY = f"""
query SearchIssues($q: String!, $after: String) {{
  rateLimit {{ cost remaining resetAt }}
  search(query: $q, type: ISSUE, first: {SEARCH_PAGE_SIZE}, after: $after) {{
    issueCount
    pageInfo {{ hasNextPage endCursor }}
    nodes {{{_FRAGMENT_ISSUE}{_FRAGMENT_PULL_REQUEST}
    }}
  }}
}}
"""

#: Fan-out query for an item whose inline window was exceeded (D7).
#: How many items one batched fan-out request covers, and how many comments each
#: alias asks for.
#:
#: Measured (2026-11-28): a *serial* fan-out — one request per item — made an
#: issues page take 285 s, because 50 items × (2 s throttle + latency) is
#: sequential. Extrapolated, the full history would take ~21 hours. Batching by
#: alias fetched 7 real issues in **1.7 s at cost 1**, which is the difference
#: between days and hours.
BATCH_SIZE = 20
BATCH_COMMENTS_INLINE = 30

#: A batched detail query: one alias per item, so N items cost one request.
#:
#: Built from `_ALIAS_TEMPLATE` at call time because GraphQL has no "for each"
#: construct — aliases are the only way to ask about many nodes in one operation.
_ALIAS_TEMPLATE = """
  i{index}: issueOrPullRequest(number: {number}) {{
    ... on Issue {{
      number
      comments(first: {comments}, after: {cursor}) {{
        totalCount
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ databaseId bodyText createdAt updatedAt author {{ login }} }}
      }}
    }}
    ... on PullRequest {{
      number
      comments(first: {comments}, after: {cursor}) {{
        totalCount
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ databaseId bodyText createdAt updatedAt author {{ login }} }}
      }}
      reviews(first: {reviews}, after: {review_cursor}) {{
        totalCount
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ databaseId state bodyText submittedAt author {{ login }} }}
      }}
    }}
  }}
"""


def batch_detail_query(
    numbers: list[int],
    comments: int = BATCH_COMMENTS_INLINE,
    cursor: str | None = None,
    reviews: int = 0,
    review_cursor: str | None = None,
) -> str:
    """Build one query covering `numbers`, as `i0`, `i1`, ... aliases.

    `cursor` is applied to every alias in the batch: a caller that needs each
    item's next page issues a second batch. That keeps the shape simple — one
    cursor per request — at the cost of grouping items by how many pages they
    need, which is what the fan-out does.
    """
    cursor_literal = f'"{cursor}"' if cursor else "null"
    review_cursor_literal = f'"{review_cursor}"' if review_cursor else "null"
    aliases = "".join(
        _ALIAS_TEMPLATE.format(
            index=index,
            number=number,
            comments=comments,
            cursor=cursor_literal,
            reviews=reviews or 1,
            review_cursor=review_cursor_literal,
        )
        for index, number in enumerate(numbers)
    )
    return (
        "query BatchDetail($owner: String!, $name: String!) {\n"
        "  rateLimit { cost remaining }\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{aliases}"
        "  }\n}"
    )


DETAIL_QUERY = """
query ItemDetail(
  $owner: String!
  $name: String!
  $number: Int!
  $commentsAfter: String
  $reviewsAfter: String
) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) {
      __typename
      ... on Issue {
        number
        comments(first: 100, after: $commentsAfter) {
          pageInfo { hasNextPage endCursor }
          nodes { databaseId bodyText createdAt updatedAt author { login } }
        }
      }
      ... on PullRequest {
        number
        comments(first: 100, after: $commentsAfter) {
          pageInfo { hasNextPage endCursor }
          nodes { databaseId bodyText createdAt updatedAt author { login } }
        }
        reviews(first: 100, after: $reviewsAfter) {
          pageInfo { hasNextPage endCursor }
          nodes { databaseId state bodyText submittedAt author { login } }
        }
      }
    }
  }
}
"""


def search_expression(repo_slug: str) -> str:
    """Deprecated: the `search` expression used before the 1 000-result cap was found.

    Kept only because the fixtures in `ingestion/tests/fixtures/` were captured
    with it — a fixture's provenance must stay answerable. The source pages
    `repository.issues` / `repository.pullRequests` instead (`ISSUES_QUERY`,
    `PULL_REQUESTS_QUERY`); see `split_slug`.
    """
    return f"repo:{repo_slug} sort:updated-asc"


def split_slug(repo_slug: str) -> tuple[str, str]:
    """`apache/airflow` -> `("apache", "airflow")`, for the connection queries."""
    owner, _, name = repo_slug.partition("/")
    if not owner or not name or "/" in name:
        raise ValueError(f"expected 'owner/name', got {repo_slug!r}")
    return owner, name


_NAME = re.compile(r"[A-Za-z_]\w*")
_OPERATION_KEYWORDS = {"query", "mutation", "subscription", "fragment"}
_NON_FIELDS = _OPERATION_KEYWORDS | {"on", "true", "false"}


def selected_fields(query: str) -> set[str]:
    """Every field name a GraphQL query selects, at any nesting level.

    A brace-aware token walk rather than one regex, because a field can be
    followed by arguments (`comments(first: 30) {`), share a line with its
    selection set (`pageInfo { hasNextPage }`), or be spread as a fragment
    (`... on Issue`). Tokens are split on whitespace *and* braces, so
    consecutive scalars on separate lines are not lost; for every `{` the field
    is the token before it, and argument words (`first`, `type`) are never
    reported as fields.

    This is the thing that makes "out of scope" enforceable, so it is tested
    against a tiny query as well as the real one.
    """
    fields: set[str] = set()
    tokens = re.split(r"[\s{}]", query.replace("(", " ("))
    for index, token in enumerate(tokens):
        if not token:
            continue
        if tokens[index : index + 2] == ["...", "on"]:
            continue  # fragment type condition: `... on PullRequest`
        if token == "...":
            continue
        if index > 0 and tokens[index - 1] in _OPERATION_KEYWORDS:
            continue  # operation name: `query SearchIssues(`
        if index + 1 < len(tokens) and tokens[index + 1] == "(":
            # `comments(first: 30) {` -> the field name is the token before `(`
            continue
        if index > 0 and tokens[index - 1] == "(":
            continue
        if token.startswith("$") or not _NAME.fullmatch(token):
            continue
        fields.add(token)
    return {f for f in fields if f not in _NON_FIELDS}
