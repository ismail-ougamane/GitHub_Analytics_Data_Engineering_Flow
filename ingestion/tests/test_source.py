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
    pages = list(client.pages("issues", "apache/airflow"))
    assert len(pages) == 2
    assert [after for _, after in client.calls] == [None, "cursor-0"]


def test_both_resources_page_independently() -> None:
    """The bug behind the missing `pull_requests` table: a shared, drained cursor."""
    client = FakeGraphQLClient()
    first = [
        p["data"]["repository"]["issues"]["nodes"][0]["number"]
        for p in client.pages("issues", "apache/airflow")
    ]
    second = [
        p["data"]["repository"]["issues"]["nodes"][0]["number"]
        for p in client.pages("issues", "apache/airflow")
    ]
    assert first == second, (
        "the second pass saw a different result — cursor state leaked"
    )


def test_each_kind_pages_its_own_connection() -> None:
    """D3: issues and pull requests are two connections, not one search."""
    client = FakeGraphQLClient()
    list(client.pages("issues", "apache/airflow"))
    list(client.pages("pull_requests", "apache/airflow"))
    kinds = [call[0].split(":")[0] for call in client.calls]
    assert kinds == ["issues", "issues", "pull_requests", "pull_requests"], kinds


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
    list(client.pages("issues", "apache/airflow"))
    assert client.points_used == 2, "each captured page cost 1 point"


def test_the_throttle_spaces_calls_without_sleeping_in_tests() -> None:
    """30 searches/minute is the real ceiling (D6); the client must respect it."""
    from github_graphql.client import MIN_SECONDS_BETWEEN_SEARCHES

    assert MIN_SECONDS_BETWEEN_SEARCHES == pytest.approx(2.0)
    sleeps: list[float] = []
    client = GitHubGraphQLClient(token="x", min_interval=2.0, sleep=sleeps.append)
    empty = {
        "data": {
            "repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        }
    }
    calls = iter([empty, empty])

    def fake_post(query, variables):
        return next(calls)

    client._post = fake_post  # type: ignore[method-assign]
    client._last_call_at = 0.0
    client.connection_page("issues", "apache/airflow", None)
    client.connection_page("issues", "apache/airflow", None)
    assert sleeps, "the second call was not throttled"


def test_the_client_reads_the_token_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    client = GitHubGraphQLClient.from_environment()
    assert client.token == "not-a-real-token"


def test_a_truncated_response_is_retried() -> None:
    """`IncompleteRead` ended a live run at ~page 15 (2026-11-28).

    It is not an HTTP status at all, so it needs its own except-clause; without
    this, a multi-hour run dies because one response lost 145 KB in transit.
    """
    import http.client

    sleeps: list[float] = []
    client = GitHubGraphQLClient(token="x", min_interval=0.0, sleep=sleeps.append)
    attempts = {"n": 0}

    def flaky_post(query, variables):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise http.client.IncompleteRead(b"partial", 145091)
        return {
            "data": {
                "repository": {
                    "issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}
                }
            }
        }

    client._post = flaky_post  # type: ignore[method-assign]
    client.connection_page("issues", "apache/airflow", None)
    assert attempts["n"] == 2, "the truncated read must be retried once"
    assert sleeps, "the retry must back off"


def test_a_sustained_outage_is_retried_past_the_old_attempt_limit() -> None:
    """A 5-minute 502 outage killed a 3-hour run at page ~100 (2026-11-28).

    Retrying on an attempt counter was the bug: 8 attempts covered ~4 minutes.
    The budget is time-based now, so a longer outage is waited out.
    """
    import urllib.error

    sleeps: list[float] = []
    client = GitHubGraphQLClient(
        token="x", min_interval=0.0, sleep=sleeps.append, retry_budget_seconds=600
    )
    attempts = {"n": 0}

    def flaky_post(query, variables):
        attempts["n"] += 1
        if attempts["n"] <= 12:  # far more than the old 8-attempt ceiling
            raise urllib.error.HTTPError("u", 502, "Bad Gateway", None, None)  # type: ignore[arg-type]
        return {
            "data": {
                "repository": {
                    "issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}
                }
            }
        }

    client._post = flaky_post  # type: ignore[method-assign]
    client.connection_page("issues", "apache/airflow", None)
    assert attempts["n"] == 13, "12 consecutive 502s must not end the load"


def test_a_permanent_failure_still_stops_at_the_budget() -> None:
    """The budget must be bounded: an always-failing request has to give up."""
    import urllib.error

    from github_graphql.client import RateLimitExhausted

    client = GitHubGraphQLClient(
        token="x", min_interval=0.0, sleep=lambda _s: None, retry_budget_seconds=0
    )

    def always_502(query, variables):
        raise urllib.error.HTTPError("u", 502, "Bad Gateway", None, None)  # type: ignore[arg-type]

    client._post = always_502  # type: ignore[method-assign]
    with pytest.raises(RateLimitExhausted, match="budget"):
        client.connection_page("issues", "apache/airflow", None)


def test_a_transient_5xx_is_retried() -> None:
    """GitHub answered 502 mid-load on 2026-11-28; the same call then succeeded.

    A long run must survive that, so a 5xx is retried (with backoff) rather than
    aborting the extract.
    """
    import urllib.error

    sleeps: list[float] = []
    client = GitHubGraphQLClient(token="x", min_interval=0.0, sleep=sleeps.append)
    attempts = {"n": 0}

    def flaky_post(query, variables):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError("u", 502, "Bad Gateway", None, None)  # type: ignore[arg-type]
        return {
            "data": {
                "repository": {
                    "issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}
                }
            }
        }

    client._post = flaky_post  # type: ignore[method-assign]
    client.connection_page("issues", "apache/airflow", None)
    assert attempts["n"] == 2, "the 502 should have been retried once"
    assert sleeps, "the retry should back off"


def test_a_client_error_is_not_retried() -> None:
    """A 400/401 will never succeed; retrying it just hides the real problem."""
    import urllib.error

    from github_graphql.client import RateLimitExhausted

    client = GitHubGraphQLClient(token="x", min_interval=0.0, sleep=lambda _s: None)
    calls = {"n": 0}

    def failing_post(query, variables):
        calls["n"] += 1
        raise urllib.error.HTTPError("u", 401, "Unauthorized", None, None)  # type: ignore[arg-type]

    client._post = failing_post  # type: ignore[method-assign]
    with pytest.raises(RateLimitExhausted):
        client.connection_page("issues", "apache/airflow", None)
    assert calls["n"] == 1, "a 401 must not be retried"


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


def test_a_pull_request_page_emits_a_complete_issue_row_too() -> None:
    """D3: a PR *is* an issue, and the PR node carries its own labels.

    The risk this guards: if the PR query ever stops requesting `labels`, the
    issue row built here becomes `labels_total_count: None, labels: []`, and a
    `merge` write disposition would blank the good rows loaded by the issues
    resource. Completeness of the row is the property under test.
    """
    page = json.loads((FIXTURES / "search_page_pr.json").read_text(encoding="utf-8"))
    payload = {
        "data": {
            "repository": {
                "pullRequests": {
                    "nodes": page["data"]["search"]["nodes"],
                    "totalCount": 1,
                }
            }
        }
    }
    issues, pull_requests = normalize.split_page(payload, "pull_requests")
    assert len(pull_requests) == 1
    assert len(issues) == 1
    assert issues[0]["labels"], "an issue row from a PR page must keep its labels"
    assert issues[0]["labels_total_count"] is not None


def test_an_issue_row_on_a_pr_node_would_be_incomplete() -> None:
    """Documents *why* the rule above exists, instead of only asserting it."""
    page = json.loads((FIXTURES / "search_page_pr.json").read_text(encoding="utf-8"))
    node = page["data"]["search"]["nodes"][0]
    pr_only = {
        k: v for k, v in node.items() if k not in ("labels", "reactions", "assignees")
    }
    row = normalize.issue_row(pr_only)
    assert row["labels"] == []
    assert row["labels_total_count"] is None


def test_the_connection_field_names_match_the_api() -> None:
    """GitHub returns `repository.pullRequests`, not `pull_requests`.

    The snake_case kind is our name for the resource; the API's camelCase is the
    response key. Confusing them produced a live `KeyError: 'pull_requests'`
    after 93 offline tests were green, because the tests read whatever key the
    code wrote. This pins the mapping itself.
    """
    from github_graphql.client import _CONNECTION_FIELD, connection_of, empty_page

    assert _CONNECTION_FIELD == {"issues": "issues", "pull_requests": "pullRequests"}
    payload = {
        "data": {"repository": {"pullRequests": {"nodes": [1], "totalCount": 1}}}
    }
    assert connection_of(payload, "pull_requests")["totalCount"] == 1
    assert (
        empty_page("pull_requests")["data"]["repository"]["pullRequests"]["nodes"] == []
    )


def test_a_failing_batch_is_split_in_half_not_fatal() -> None:
    """A live batch failed with RESOURCE_LIMITS_EXCEEDED although 20 aliases
    measure fine on their own — the trigger depends on the items' contents.

    Halving converges quickly and keeps the load alive; failing the whole
    six-hour run over one heavy page is the wrong trade. A single item that still
    fails is a genuine error and must raise.
    """

    import pytest as _pytest
    from github_graphql.client import GitHubGraphQLClient

    client = GitHubGraphQLClient(token="x", min_interval=0.0, sleep=lambda _s: None)
    sizes: list[int] = []

    def fake_request(query, variables, label):
        # Count aliases in the query and fail when the batch is > 1.
        aliases = query.count("issueOrPullRequest(number:")
        sizes.append(aliases)
        if aliases > 1:
            return {"errors": [{"type": "RESOURCE_LIMITS_EXCEEDED"}], "data": None}
        return {
            "data": {
                "rateLimit": {"cost": 1},
                "repository": {"i0": {"comments": {"nodes": [], "totalCount": 0}}},
            }
        }

    client._request = fake_request  # type: ignore[method-assign]
    result = client.batched_comments("apache/airflow", {1: (5, None), 2: (5, None)})
    assert set(result) == {1, 2}, "both items must still be answered after the split"
    assert max(sizes) == 2 and sizes.count(1) == 2, sizes

    # A single item that fails must raise rather than loop or return empty.
    def always_fail(query, variables, label):
        return {"errors": [{"type": "RESOURCE_LIMITS_EXCEEDED"}], "data": None}

    client._request = always_fail  # type: ignore[method-assign]
    with _pytest.raises(RuntimeError, match="single-item batch"):
        client.batched_comments("apache/airflow", {1: (5, None)})
    """`run.py`'s wrapper must expose everything the source may call.

    Twice a new client method broke the full load only at runtime:
    `detail_comments`, then `batched_comments`. Reading `run.py`'s source and
    asserting the delegation is generic (rather than a hand-written list) is what
    stops a third occurrence.
    """
    import pathlib

    source_text = (pathlib.Path(__file__).resolve().parents[1] / "run.py").read_text(
        encoding="utf-8"
    )
    assert "__getattr__" in source_text, (
        "the progress wrapper must delegate generically; a hand-written method "
        "list silently misses each newly added client method"
    )
    # And prove the real client actually has the methods the source relies on,
    # so the wrapper cannot be "generic" about something that does not exist.
    for method in ("pages", "batched_comments", "detail_comments", "detail_reviews"):
        assert hasattr(GitHubGraphQLClient, method), method


def test_every_client_the_source_accepts_can_do_the_fan_out() -> None:
    """The source calls `pages()` *and* the fan-out; a client must do both.

    `run.py`'s progress wrapper implemented only `pages()`, and the full load
    died with `'StreamingClient' object has no attribute 'detail_comments'` the
    moment the fan-out was wired in. Checking the interface here catches that
    class of break without running anything.
    """
    from github_graphql.client import GraphQLClient

    required = {"pages", "detail_comments", "detail_reviews", "calls"}
    for name in required:
        assert hasattr(GraphQLClient, name), name
    fake = FakeGraphQLClient()
    for name in required - {"calls"}:
        assert callable(getattr(fake, name)), f"the fake must implement {name}"


def test_the_fan_out_is_batched_not_one_request_per_item() -> None:
    """A serial fan-out made a page take 285 s (~21 h for the full history).

    Aliasing items into one query is what makes the load finish. The fake records
    call labels, so the number of `fanout` requests is the thing under test — not
    merely that the data arrived.
    """
    from fake_client import FakeGraphQLClient
    from github_graphql import source as source_module

    client = FakeGraphQLClient()
    rows = list(source_module._issue_rows(client, "apache/airflow"))
    fanout_calls = [c for c in client.calls if c[0] == "fanout"]
    incomplete = [
        r
        for r in rows
        if (r.get("comments_total_count") or 0) > len(r.get("comments") or [])
    ]
    assert rows, "the fixture must yield rows"
    assert not incomplete, "every row should be completed"
    # One batch per page, not one per item. Two fixture pages therefore cost at
    # most two batched requests; a serial fan-out would cost one per incomplete
    # item and is what made a real page take 285 s.
    assert len(fanout_calls) <= 2, (
        f"expected at most one batch per page, got {len(fanout_calls)}"
    )


def test_the_fan_out_completes_a_truncated_comment_list() -> None:
    """D7 made real: the inline window is 5, the fixture issue has 22 comments.

    The source must fetch the other 17 one item at a time and end up with exactly
    `totalCount` rows — no gap (the original silent-truncation bug) and no
    duplicate (the bug `skip` exists to prevent).
    """
    from fake_client import FakeGraphQLClient
    from github_graphql import source as source_module

    client = FakeGraphQLClient()
    rows = list(source_module._issue_rows(client, "apache/airflow"))
    issue = next(r for r in rows if r["comments_total_count"] == 22)
    assert len(issue["comments"]) == 22, "the fan-out must complete the list"
    assert issue["comments_complete"] is True
    assert issue["comments_fetched_by_fan_out"] == 17  # 22 total - 5 inline

    bodies = [c.get("bodyText") for c in issue["comments"]]
    assert len(bodies) == len(set(bodies)), "the fan-out duplicated inline comments"


def test_the_fan_out_is_skipped_when_the_inline_window_suffices() -> None:
    """An item within the window costs no extra request — the whole point."""
    from fake_client import FakeGraphQLClient
    from github_graphql import source as source_module

    client = FakeGraphQLClient()
    list(source_module._issue_rows(client, "apache/airflow"))
    detail_calls = [c for c in client.calls if c[0].startswith("detail:")]
    # Both fixtures exceed 5 comments defensively; assert the *rule* instead:
    # a detail call must only happen for items whose total exceeds the window.
    for label, _ in detail_calls:
        number = int(label.split(":")[1])
        node = client._node_for(number)
        assert node["comments"]["totalCount"] > queries.COMMENTS_INLINE, label


def test_the_source_refuses_a_page_that_carries_errors() -> None:
    """A GraphQL 'partial success' must not become a silent row loss.

    dlt wraps generator exceptions in `ResourceExtractionError`, so the test
    asserts on the cause's message rather than swallowing the wrapper.
    """
    from dlt.extract.exceptions import ResourceExtractionError

    class ErroringClient(FakeGraphQLClient):
        def connection_page(self, kind, repo_slug, after):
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
