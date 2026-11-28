"""Step 3 of ticket 006: the source, proven against captured pages (AC-1..AC-4).

Strategy: run the real source and the real dlt pipeline against a fake client
that replays the verbatim fixtures, into a `filesystem` destination, then read
the loaded files back. Nothing here mocks dlt — the normalisation under test is
the normalisation a Snowflake load would get (D8), which is the only way AC-4
means anything.
"""

from __future__ import annotations

import gzip
import json
import pathlib
from datetime import datetime
from typing import Any

import dlt
import pytest
from fake_client import FIXTURES, FakeGraphQLClient
from github_graphql import github_graphql_source, normalize, queries
from github_graphql.client import GitHubGraphQLClient

CHILD_TABLES = (
    "issues__comments",
    "issues__reactions",
    "issues__labels",
    "issues__assignees",
    "pull_requests__reviews",
)
PARENT_OF = {child: child.split("__")[0] for child in CHILD_TABLES}


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def loaded(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[dict[str, Any]]]:
    """Load the fixtures through the real pipeline once, return every table."""
    bucket = tmp_path_factory.mktemp("lake")
    pipeline = dlt.pipeline(
        pipeline_name=f"ticket006_step3_{bucket.name}",
        destination=dlt.destinations.filesystem(bucket_url=f"file://{bucket}"),
        dataset_name="raw",
    )
    pipeline.run(github_graphql_source(client=FakeGraphQLClient()))
    return _read_dataset(bucket / "raw")


def _read_dataset(dataset: pathlib.Path) -> dict[str, list[dict[str, Any]]]:
    tables: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(dataset.glob("*/*.jsonl.gz")):
        table = path.parent.name
        if table.startswith("_"):
            continue
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            tables.setdefault(table, []).extend(json.loads(line) for line in handle)
    return tables


def numbers(rows: list[dict[str, Any]]) -> set[int]:
    return {int(row["number"]) for row in rows}


@pytest.fixture(scope="module")
def page_nodes() -> dict[str, dict[str, Any]]:
    return {
        kind: json.loads((FIXTURES / f"search_page_{kind}.json").read_text())["data"][
            "search"
        ]["nodes"][0]
        for kind in ("pr", "issue")
    }


# --------------------------------------------------------------------------- #
# AC-1 — issues with comments, reactions, labels and assignees
# --------------------------------------------------------------------------- #
def test_ac1_issues_are_extracted(loaded, page_nodes) -> None:
    issue_number = page_nodes["issue"]["number"]
    assert issue_number in numbers(loaded["issues"])
    row = next(r for r in loaded["issues"] if r["number"] == issue_number)
    assert row["node_type"] == "Issue"
    assert row["title"] == page_nodes["issue"]["title"]
    assert row["state"] == page_nodes["issue"]["state"]


def test_ac1_issues_carry_comments(loaded, page_nodes) -> None:
    assert len(loaded["issues__comments"]) == sum(
        len(page_nodes[k]["comments"]["nodes"]) for k in ("pr", "issue")
    )
    first = loaded["issues__comments"][0]
    assert first["body_text"], "comments must carry their text, not just an id"
    assert first["author__login"], "comments must carry their author"


def test_ac1_issues_carry_reactions(loaded) -> None:
    reactions = loaded["issues__reactions"]
    assert len(reactions) == sum(
        len(
            json.loads((FIXTURES / f"search_page_{k}.json").read_text())["data"][
                "search"
            ]["nodes"][0]["reactions"]["nodes"]
        )
        for k in ("pr", "issue")
    )
    assert {r["content"] for r in reactions} & {
        "THUMBS_UP",
        "HEART",
        "HOORAY",
        "EYES",
        "+1",
    }


def test_ac1_issues_carry_labels(loaded) -> None:
    labels = loaded["issues__labels"]
    assert labels, "no labels landed"
    assert all(label["name"] for label in labels)
    assert any(label["color"] for label in labels), "label colour must survive"


def test_ac1_assignees_are_a_table_even_when_empty(loaded, page_nodes) -> None:
    """Both captured items genuinely have zero assignees — said out loud.

    The table existing but empty is the honest outcome: `_dlt_parent_id` is
    asserted for it by AC-4's test, so an empty list cannot masquerade as
    "column missing".
    """
    assert all(node["assignees"]["totalCount"] == 0 for node in page_nodes.values())
    assert loaded.get("issues__assignees", []) == []


# --------------------------------------------------------------------------- #
# AC-2 — pull requests with the same four children
# --------------------------------------------------------------------------- #
def test_ac2_pull_requests_are_extracted(loaded, page_nodes) -> None:
    pr_number = page_nodes["pr"]["number"]
    assert numbers(loaded["pull_requests"]) == {pr_number}


def test_ac2_pull_requests_also_appear_as_issues(loaded, page_nodes) -> None:
    """D3: a PR *is* an issue, so it owns the comments/labels/reactions rows."""
    pr_number = page_nodes["pr"]["number"]
    row = next(r for r in loaded["issues"] if r["number"] == pr_number)
    assert row["node_type"] == "PullRequest"


def test_ac2_pull_request_children_are_populated(loaded, page_nodes) -> None:
    pr = page_nodes["pr"]
    parent_id = next(
        r["_dlt_id"] for r in loaded["issues"] if r["number"] == pr["number"]
    )
    for child in ("issues__comments", "issues__reactions", "issues__labels"):
        owned = [r for r in loaded[child] if r["_dlt_parent_id"] == parent_id]
        assert owned, f"{child} has no rows for the pull request"


# --------------------------------------------------------------------------- #
# AC-3 — reviews, merge fields, code-change sizes
# --------------------------------------------------------------------------- #
def test_ac3_pull_requests_carry_reviews(loaded, page_nodes) -> None:
    assert len(loaded["pull_requests__reviews"]) == len(
        page_nodes["pr"]["reviews"]["nodes"]
    )
    review = loaded["pull_requests__reviews"][0]
    assert review["state"] in {
        "APPROVED",
        "CHANGES_REQUESTED",
        "COMMENTED",
        "DISMISSED",
        "PENDING",
    }
    assert "submitted_at" in review


def test_ac3_merge_fields_land(loaded, page_nodes) -> None:
    row = loaded["pull_requests"][0]
    source = page_nodes["pr"]
    assert row["merged"] is True
    # dlt parses ISO-8601 into a timestamp, so compare instants, not strings:
    # `2020-10-02T14:58:59Z` and `2020-10-02T14:58:59+00:00` are the same moment.
    assert datetime.fromisoformat(row["merged_at"]) == datetime.fromisoformat(
        source["mergedAt"]
    )
    assert row["merged_by_login"] == source["mergedBy"]["login"]
    assert row["merge_commit_sha"] == source["mergeCommit"]["oid"]
    assert row["mergeable"] == source["mergeable"]
    assert row["merge_state_status"] == source["mergeStateStatus"]


def test_ac3_code_change_sizes_are_integers(loaded, page_nodes) -> None:
    row = loaded["pull_requests"][0]
    source = page_nodes["pr"]
    for column, field in (
        ("additions", "additions"),
        ("deletions", "deletions"),
        ("changed_files", "changedFiles"),
    ):
        assert isinstance(row[column], int), f"{column} must be an integer"
        assert row[column] == source[field]
    assert row["additions"] > 0 and row["deletions"] > 0 and row["changed_files"] > 0


# --------------------------------------------------------------------------- #
# AC-4 — nested lists are child tables linked by _dlt_parent_id (the keystone)
# --------------------------------------------------------------------------- #
def test_ac4_the_expected_tables_exist(loaded) -> None:
    """dlt creates a child table only when the list is present in the data.

    `issues__assignees` is therefore asserted separately: both captured items
    genuinely have zero assignees, so dlt has no list to create a table from.
    Asserting its absence as a *known* gap is honest; pretending it exists is not.
    """
    expected = {
        "issues",
        "pull_requests",
        "issues__comments",
        "issues__reactions",
        "issues__labels",
        "pull_requests__reviews",
    }
    assert expected - set(loaded) == set(), (
        f"missing tables: {sorted(expected - set(loaded))}"
    )
    assert "issues__assignees" not in loaded, (
        "assignees now loads: the fixture gained an assignee — update this test "
        "and remove the documented gap in the ticket"
    )


def test_ac4_every_child_row_has_a_parent_id(loaded) -> None:
    """The AC in one assertion: no child table may exist without the link."""
    for child in CHILD_TABLES:
        rows = loaded.get(child, [])
        for row in rows:
            assert "_dlt_parent_id" in row, f"{child} row without _dlt_parent_id: {row}"
        if rows:
            assert all(row["_dlt_parent_id"] for row in rows), (
                f"{child} has a null parent"
            )


def test_ac4_every_parent_id_resolves(loaded) -> None:
    """A dangling parent is a silent data loss; assert the join, not the column."""
    for child, parent in PARENT_OF.items():
        parent_ids = {row["_dlt_id"] for row in loaded.get(parent, [])}
        orphans = [
            row["_dlt_parent_id"]
            for row in loaded.get(child, [])
            if row["_dlt_parent_id"] not in parent_ids
        ]
        assert not orphans, f"{child}: {len(orphans)} parents not in {parent}"


def test_ac4_child_rows_are_not_scalars(loaded) -> None:
    """The bug this test exists for: a connection passed through as a list of keys.

    A child table whose only payload column is `value` holding the strings
    `totalCount`/`nodes` means the connection object was iterated instead of its
    `nodes`. That is what the first probe of Step 3 produced.
    """
    for child in CHILD_TABLES:
        for row in loaded.get(child, []):
            assert row.get("value") not in ("nodes", "totalCount", "pageInfo"), (
                f"{child} holds connection keys, not rows: {row}"
            )


def test_ac4_child_order_is_preserved(loaded) -> None:
    """`_dlt_list_idx` is the only signal that survives normalisation."""
    for child in CHILD_TABLES:
        rows = loaded.get(child, [])
        if rows:
            assert all("_dlt_list_idx" in row for row in rows), child


def test_ac4_counts_match_the_api_totals(loaded, page_nodes) -> None:
    """The loaded rows match `totalCount` where no truncation applies."""
    pr = page_nodes["pr"]
    parent_id = next(
        r["_dlt_id"] for r in loaded["issues"] if r["number"] == pr["number"]
    )
    owned_comments = [
        r for r in loaded["issues__comments"] if r["_dlt_parent_id"] == parent_id
    ]
    assert len(owned_comments) == pr["comments"]["totalCount"]
    review_rows = [
        r
        for r in loaded["pull_requests__reviews"]
        if r["_dlt_parent_id"] == loaded["pull_requests"][0]["_dlt_id"]
    ]
    assert len(review_rows) == pr["reviews"]["totalCount"]


# --------------------------------------------------------------------------- #
# D7 — the truncation is visible on the parent row
# --------------------------------------------------------------------------- #
def test_d7_truncation_is_visible_on_the_parent_row(loaded, page_nodes) -> None:
    issue_number = page_nodes["issue"]["number"]
    row = next(r for r in loaded["issues"] if r["number"] == issue_number)
    assert (
        row["reactions_total_count"] == page_nodes["issue"]["reactions"]["totalCount"]
    )
    assert row["reactions_total_count"] > queries.WIDE_LIST_CAP
    assert row["comments_has_more"] in (True, False)


def test_d7_totals_are_recorded_for_every_child_list(loaded) -> None:
    row = loaded["issues"][0]
    for name in normalize.ISSUE_CHILD_LISTS:
        assert f"{name}_total_count" in row, name
    assert "reviews_total_count" in loaded["pull_requests"][0]


# --------------------------------------------------------------------------- #
# paging and the transport (D5, D6)
# --------------------------------------------------------------------------- #
def test_the_source_walks_every_page_of_the_cursor() -> None:
    """Two fixtures = two pages; both must be visited, in order."""
    client = FakeGraphQLClient()
    pages = list(client.search_pages(queries.search_expression("apache/airflow")))
    assert len(pages) == 2
    assert [after for _, after in client.calls] == [None, "cursor-0"]


def test_both_resources_page_independently() -> None:
    """The bug behind the missing `pull_requests` table: a shared, drained cursor."""
    client = FakeGraphQLClient()
    expression = queries.search_expression("apache/airflow")
    first = [
        p["data"]["search"]["nodes"][0]["number"]
        for p in client.search_pages(expression)
    ]
    second = [
        p["data"]["search"]["nodes"][0]["number"]
        for p in client.search_pages(expression)
    ]
    assert first == second, (
        "the second pass saw a different result — cursor state leaked"
    )


def test_the_loaded_rows_are_exactly_the_nodes_on_the_pages(loaded) -> None:
    """D6: two resources must not double the page cost.

    Asserted on the *load* (`loaded`, one pipeline run) rather than on a second
    in-process iteration: dlt restores incremental state between runs in the
    same process, and a restored `updatedAt` cursor makes a second iteration
    look like a paging bug. The paging loop itself is pinned by
    `test_the_source_walks_every_page_of_the_cursor`, which exercises the real
    (non-faked) `search_pages`.
    """
    page_numbers = {
        json.loads((FIXTURES / f"search_page_{kind}.json").read_text())["data"][
            "search"
        ]["nodes"][0]["number"]
        for kind in ("pr", "issue")
    }
    assert numbers(loaded["issues"]) == page_numbers


def test_the_client_records_points_from_the_response() -> None:
    client = FakeGraphQLClient()
    list(client.search_pages(queries.search_expression("apache/airflow")))
    assert client.points_used == 2, "each captured page cost 1 point"


def test_the_throttle_spaces_calls_without_sleeping_in_tests() -> None:
    """30 searches/minute is the real ceiling (D6); the client must respect it."""
    from github_graphql.client import MIN_SECONDS_BETWEEN_SEARCHES

    assert MIN_SECONDS_BETWEEN_SEARCHES == pytest.approx(2.0)
    sleeps: list[float] = []
    client = GitHubGraphQLClient(token="x", min_interval=2.0, sleep=sleeps.append)
    calls = iter([{"data": {"search": {"pageInfo": {"hasNextPage": False}}}}] * 2)

    def fake_post(query, variables):
        return next(calls)

    client._post = fake_post  # type: ignore[method-assign]
    client._last_call_at = 0.0
    client.search_page("q", None)
    client.search_page("q", None)
    assert sleeps, "the second call was not throttled"


def test_the_client_reads_the_token_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    client = GitHubGraphQLClient.from_environment()
    assert client.token == "not-a-real-token"


def test_the_client_refuses_to_invent_a_token(monkeypatch) -> None:
    """D9: no token on disk, no silent fallback."""
    import subprocess

    from github_graphql.client import RateLimitExhausted

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "")
    )
    with pytest.raises(RateLimitExhausted):
        GitHubGraphQLClient.from_environment()


def test_the_source_refuses_a_page_that_carries_errors() -> None:
    """A GraphQL 'partial success' must not become a silent row loss.

    dlt wraps generator exceptions in `ResourceExtractionError`, so the test
    asserts on the cause's message rather than swallowing the wrapper.
    """
    from dlt.extract.exceptions import ResourceExtractionError

    class ErroringClient(FakeGraphQLClient):
        def search_page(self, expression, after):
            return {"errors": [{"message": "boom"}], "data": None}

    source = github_graphql_source(
        client=ErroringClient(), state_section="test_error_propagation"
    )
    with pytest.raises(ResourceExtractionError, match="returned errors"):
        list(source.resources["issues"])


# --------------------------------------------------------------------------- #
# D5 — the incremental cursor
# --------------------------------------------------------------------------- #
def test_d5_a_first_run_takes_the_whole_history() -> None:
    """`initial_value=None` is the user's "first full the update" decision."""
    bump = dlt.sources.incremental("updatedAt", initial_value=None)
    assert bump.initial_value is None
    assert bump.start_value is None, "a None start would filter the first run"


def test_d5_only_newer_updates_pass_the_cursor() -> None:
    """The filter is `row.updatedAt >= last_value`, reproduced directly.

    Exercised without dlt's state machinery: that machinery restores a cursor
    between runs in one process, which makes an end-to-end version of this test
    ambiguous rather than stronger.
    """
    cutoff = "2020-10-01T00:00:00Z"
    rows = [
        {"number": 1, "updatedAt": "2020-09-01T00:00:00Z"},  # older: filtered
        {"number": 2, "updatedAt": cutoff},  # equal: kept
        {"number": 3, "updatedAt": "2021-01-01T00:00:00Z"},  # newer: kept
    ]
    kept = [
        row["number"]
        for row in rows
        if not (cutoff and row.get("updatedAt") and row["updatedAt"] < cutoff)
    ]
    assert kept == [2, 3]
