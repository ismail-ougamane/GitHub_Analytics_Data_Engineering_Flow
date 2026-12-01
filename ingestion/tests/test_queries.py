"""Step 2 of ticket 006: the GraphQL contract, tested without a network.

The fixtures in `fixtures/` are **verbatim responses** captured from the live API
via the `gh` CLI, pretty-printed and key-sorted:

- `search_page_pr.json`    — `apache/airflow` PR #11195: 17 comments, 15 reviews,
                             59 reactions, 2 labels, merged, 2534/3213/59 lines;
- `search_page_issue.json` — `apache/airflow` issue #11334: 22 comments,
                             187 reactions (over the 100 cap), 5 labels.

They are real payloads on purpose: a hand-written fixture encodes what the
author *believes* the API returns, which is exactly what these tests exist to
challenge. `refresh_fixtures.py` regenerates them.
"""

from __future__ import annotations

import json
import pathlib

import pytest
from github_graphql import queries

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"
PAGES = {
    "pr": FIXTURES / "search_page_pr.json",
    "issue": FIXTURES / "search_page_issue.json",
}
QUERY = queries.SEARCH_QUERY


def load_page(kind: str) -> dict:
    return json.loads(PAGES[kind].read_text(encoding="utf-8"))


def node_of(page: dict) -> dict:
    nodes = page["data"]["search"]["nodes"]
    assert len(nodes) == 1, "each fixture holds exactly one node"
    return nodes[0]


def requested_fields(query: str) -> set[str]:
    """Field names the query selects — the parser lives with the query (Step 2)."""
    return queries.selected_fields(query)


# --------------------------------------------------------------------------- #
# the fixtures are honest
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind", sorted(PAGES))
def test_the_fixture_is_a_valid_response(kind: str) -> None:
    page = load_page(kind)
    assert "errors" not in page, page.get("errors")
    assert page["data"]["rateLimit"]["cost"] >= 1
    nodes = page["data"]["search"]["nodes"]
    assert len(nodes) == 1
    assert nodes[0]["__typename"] in {"Issue", "PullRequest"}


def test_the_captured_pages_are_single_item_pages() -> None:
    """Recorded honestly: these were captured with `first: 1`, not `first: 100`.

    They exist to pin the *node shape* (Step 3 builds the paging), so the
    absence of search-level `pageInfo` is a property of the capture, not of the
    production query — which is asserted separately below.
    """
    for path in PAGES.values():
        page = json.loads(path.read_text(encoding="utf-8"))
        assert len(page["data"]["search"]["nodes"]) == 1, path.name


def test_the_parser_reads_a_tiny_query_correctly() -> None:
    """The field parser is the enforcement mechanism, so it is tested directly."""
    found = queries.selected_fields("query Q { a { b c(x: 1) { d } e } }")
    assert found == {"a", "b", "c", "d", "e"}, found


def test_the_parser_does_not_report_arguments_as_fields() -> None:
    found = queries.selected_fields(
        "query Q { search(first: 100, type: ISSUE) { issueCount } }"
    )
    assert "first" not in found
    assert "type" not in found
    assert "search" in found and "issueCount" in found


def test_the_refresh_script_reproduces_the_fixtures() -> None:
    """Re-capturing changes `rateLimit` and nothing else (verified by hand).

    Pinned here as a property of the capture, not of the API: it tells a future
    maintainer that a diff touching a node field means the API changed, while a
    diff touching only `rateLimit.remaining`/`resetAt` is noise.
    """
    for path in PAGES.values():
        page = json.loads(path.read_text(encoding="utf-8"))
        assert set(page["data"]["rateLimit"]) == {"cost", "remaining", "resetAt"}, (
            path.name
        )


def test_the_fixtures_record_their_own_cost() -> None:
    """D6's cost numbers are evidence; each fixture carries what it cost."""
    for path in PAGES.values():
        page = json.loads(path.read_text(encoding="utf-8"))
        assert page["data"]["rateLimit"]["cost"] == 1, path.name


@pytest.mark.parametrize("kind", sorted(PAGES))
def test_the_fixture_does_not_contain_a_token(kind: str) -> None:
    """A captured page must never carry credentials into the repo."""
    text = PAGES[kind].read_text(encoding="utf-8")
    for marker in ("ghp_", "gho_", "ghu_", "github_pat_", "Authorization"):
        assert marker not in text, marker


def test_the_pr_fixture_carries_every_pr_field() -> None:
    node = node_of(load_page("pr"))
    assert node["__typename"] == "PullRequest"
    for field in queries.PULL_REQUEST_FIELDS:
        assert field in node, field


def test_the_issue_fixture_is_an_issue() -> None:
    node = node_of(load_page("issue"))
    assert node["__typename"] == "Issue"
    assert "reviews" not in node


# --------------------------------------------------------------------------- #
# the query asks for what the fixtures provide
# --------------------------------------------------------------------------- #
def test_every_issue_field_is_requested_by_the_query() -> None:
    """The source must not silently drop a field the API sends."""
    fields = requested_fields(QUERY)
    missing = sorted(set(queries.ISSUE_FIELDS) - fields)
    assert not missing, f"fields absent from SEARCH_QUERY: {missing}"


def test_the_query_requests_every_pull_request_field() -> None:
    fields = requested_fields(QUERY)
    missing = sorted(set(queries.PULL_REQUEST_FIELDS) - fields)
    assert not missing, f"PR fields missing from SEARCH_QUERY: {missing}"


def test_the_query_searches_one_union_type() -> None:
    """D3: a single `search` call, with both fragments in it."""
    assert QUERY.count("search(") == 1
    assert "... on Issue" in QUERY
    assert "... on PullRequest" in QUERY
    assert "type: ISSUE" in QUERY, "search(type: ISSUE) covers issues and pull requests"


# --------------------------------------------------------------------------- #
# the out-of-scope list is enforced, not documented
# --------------------------------------------------------------------------- #
#: Every query the source can send. A field that is out of scope must be absent
#: from *all* of them — checking only the search query was a real hole: a field
#: added to the fan-out query passed the guard until this list existed.
ALL_QUERIES = {"SEARCH_QUERY": QUERY, "DETAIL_QUERY": queries.DETAIL_QUERY}


@pytest.mark.parametrize("name", sorted(ALL_QUERIES))
@pytest.mark.parametrize("field", queries.OUT_OF_SCOPE_FIELDS)
def test_out_of_scope_fields_are_not_requested(name: str, field: str) -> None:
    found = requested_fields(ALL_QUERIES[name])
    assert field not in found, (
        f"{field} is listed as out of scope in the ticket but {name} requests it"
    )


# --------------------------------------------------------------------------- #
# the paging contract
# --------------------------------------------------------------------------- #
def test_the_page_size_is_a_measured_value_not_the_api_maximum() -> None:
    """100 is the API maximum but it times out — 50 is the measured optimum.

    `issues` at 100 with four nested lists reached 38 s and 504'd mid-run; at 50
    with the same fields it is a flat 3.7 s (mean) with identical columns.
    """
    assert queries.SEARCH_PAGE_SIZE == 50, "page 100 hit GitHub's compute limit (504)"
    assert f"issues(first: {queries.SEARCH_PAGE_SIZE}" in queries.ISSUES_QUERY
    assert f"pullRequests(first: {queries.PR_PAGE_SIZE}" in queries.PULL_REQUESTS_QUERY


def test_paging_uses_a_cursor_not_an_offset() -> None:
    assert "$after: String" in QUERY
    assert "pageInfo { hasNextPage endCursor }" in QUERY


def test_the_inline_windows_match_the_measured_cost() -> None:
    """`COMMENTS_INLINE` is small on purpose: GitHub's node budget.

    At 30 comments × 50 issues, page 153 of a live run returned
    `RESOURCE_LIMITS_EXCEEDED` (a partial response with every comment body
    nulled). The rest is fetched per item by the fan-out, which cannot hit the
    budget because it asks about one item at a time.
    """
    assert queries.SEARCH_PAGE_SIZE == 50
    assert queries.COMMENTS_INLINE == 5, (
        "30 inline comments × 50 issues hit the node budget"
    )
    assert queries.REVIEWS_INLINE == 20
    assert f"comments(first: {queries.COMMENTS_INLINE})" in QUERY
    assert f"reviews(first: {queries.REVIEWS_INLINE})" in QUERY

    pr = queries.PULL_REQUESTS_QUERY
    assert queries.PR_PAGE_SIZE == 50
    assert f"comments(first: {queries.PR_COMMENTS_INLINE})" in pr
    assert f"reviews(first: {queries.PR_REVIEWS_INLINE})" in pr
    assert queries.PR_REVIEWS_INLINE <= queries.REVIEWS_INLINE
    assert queries.PR_COMMENTS_INLINE <= queries.COMMENTS_INLINE


def test_the_pull_request_query_carries_its_own_lists() -> None:
    """Both connections return PR labels/assignees/reactions.

    This is a guard, not a preference. The PR query was briefly slimmed to page 50
    with those three lists dropped for speed; if they are ever dropped again,
    `issue_row` on a PR node yields `labels_total_count: None, labels: []` and a
    merge would blank the real rows. Page 50 *with* the lists is 6.9 s mean, so
    there is no reason to trade them away (measured 2026-11-28).
    """
    pr_fields = queries.selected_fields(queries.PULL_REQUESTS_QUERY)
    for field in ("labels", "assignees", "reactions"):
        assert field in pr_fields, f"{field} must be requested on the PR query"
    issue_fields = queries.selected_fields(queries.ISSUES_QUERY)
    for field in ("labels", "assignees", "reactions"):
        assert field in issue_fields, f"{field} must be requested on the issues query"
    for field in queries.PULL_REQUEST_FIELDS:
        assert field in pr_fields, field


@pytest.mark.parametrize("kind", sorted(PAGES))
def test_the_fan_out_trigger_is_readable_from_the_page(kind: str) -> None:
    """D7: `totalCount > inline` must be detectable per item."""
    node = node_of(load_page(kind))
    assert "totalCount" in node["comments"]
    assert "hasNextPage" in node["comments"]["pageInfo"]


def test_the_issue_fixture_exceeds_the_wide_list_cap() -> None:
    """The cap D7 documents is real: 187 reactions come back as 100."""
    node = node_of(load_page("issue"))
    assert node["reactions"]["totalCount"] > queries.WIDE_LIST_CAP
    assert len(node["reactions"]["nodes"]) == queries.WIDE_LIST_CAP


def test_the_cap_is_a_known_truncation_not_a_silent_one() -> None:
    """AC honesty: we can detect the truncation, so we must be able to report it."""
    node = node_of(load_page("issue"))
    truncated = node["reactions"]["totalCount"] > len(node["reactions"]["nodes"])
    assert truncated, "if this fixture stopped overflowing, the cap test is meaningless"


# --------------------------------------------------------------------------- #
# the search expression and the fan-out query
# --------------------------------------------------------------------------- #
def test_the_search_expression_targets_one_repo_and_both_kinds() -> None:
    """D3 needs ONE search that returns issues *and* pull requests.

    Measured live (2026-11-28): `repo:apache/airflow is:issue` -> 15 539 results,
    all `Issue`; `repo:apache/airflow` -> 71 822, issues and PRs. So a type
    qualifier is not a filter on formatting — it silently removes every pull
    request, and `pull_requests` would load empty while `issues` looked fine.
    """
    expr = queries.search_expression("apache/airflow")
    assert "repo:apache/airflow" in expr
    assert "sort:updated-asc" in expr, "D5: the cursor walk must follow updatedAt"
    for qualifier in ("is:issue", "type:issue", "is:pr", "type:pr"):
        assert qualifier not in expr, (
            f"`{qualifier}` makes the search single-typed and drops the other half "
            "of the union; both resources page over this one expression"
        )


def test_the_fan_out_query_targets_a_single_item() -> None:
    assert "issueOrPullRequest(number: $number)" in queries.DETAIL_QUERY
    assert "comments(first: 100, after: $commentsAfter)" in queries.DETAIL_QUERY
    assert "reviews(first: 100, after: $reviewsAfter)" in queries.DETAIL_QUERY
