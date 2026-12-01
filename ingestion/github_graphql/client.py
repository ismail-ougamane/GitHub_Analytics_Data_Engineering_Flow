"""The GraphQL transport: authentication, throttling and paging.

Separated from the dlt source so it can be replaced by a fake client in tests
(D10) and so the 30-requests/minute `search` limit (D6) has one owner.

What this module deliberately does *not* do: decide what the data means. It
returns raw pages; `source.py` routes and annotates them.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from github_graphql import queries

GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
SEARCH_REQUESTS_PER_MINUTE = 30
MIN_SECONDS_BETWEEN_SEARCHES = 60.0 / SEARCH_REQUESTS_PER_MINUTE


class RateLimitExhausted(RuntimeError):
    """Raised when the client is told to stop rather than back off."""


#: Which query backs each connection kind, and the camelCase field name GitHub
#: actually returns. Using the snake_case kind as a dict key was a real bug: the
#: response has `repository.pullRequests`, so `[kind]` raised `KeyError:
#: 'pull_requests'` even though the query was right.
_QUERIES = {
    "issues": queries.ISSUES_QUERY,
    "pull_requests": queries.PULL_REQUESTS_QUERY,
}
_CONNECTION_FIELD = {"issues": "issues", "pull_requests": "pullRequests"}


def connection_of(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    """The connection object inside a response, so callers never index blindly."""
    field = _CONNECTION_FIELD.get(kind, kind)
    return (((payload.get("data") or {}).get("repository")) or {}).get(field) or {}


def empty_page(kind: str) -> dict[str, Any]:
    """A valid end-of-results page for `kind`, in the API's own naming."""
    field = _CONNECTION_FIELD.get(kind, kind)
    return {
        "data": {
            "repository": {field: {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        }
    }


class GraphQLClient(Protocol):
    """The one method the source needs, so a fake client is trivial to write.

    `kind` is `"issues"` or `"pull_requests"`: the two repository connections.
    One method instead of two keeps the fake (and the throttle) single-pathed.
    """

    def connection_page(
        self, kind: str, repo_slug: str, after: str | None
    ) -> dict[str, Any]: ...

    def pages(self, kind: str, repo_slug: str) -> Iterator[dict[str, Any]]: ...

    # Fan-out (D7): the page query's inline window is small because of GitHub's
    # node budget, so items with more comments/reviews are completed here.
    # Batched: one request covers up to `queries.BATCH_SIZE` items.
    def batched_comments(self, repo_slug: str, requests: dict) -> dict: ...

    def detail_comments(
        self, repo_slug: str, number: int, skip: int = 0
    ) -> Iterator[dict[str, Any]]: ...

    def detail_reviews(
        self, repo_slug: str, number: int, skip: int = 0
    ) -> Iterator[dict[str, Any]]: ...

    @property
    def calls(self) -> list[tuple[str, str | None]]: ...


@dataclass
class GitHubGraphQLClient:
    """A minimal, honest GitHub GraphQL client (token from the environment, D9).

    Throttling is *proactive*: GitHub answers 30 searches/minute, so the client
    spaces its calls instead of discovering the limit through 403s. When a 403 or
    a secondary-rate-limit response does arrive, `Retry-After` is honoured once
    and the request is retried, because a resumable full-history load (D5) must
    not die on a transient limit.
    """

    token: str
    url: str = GITHUB_GRAPHQL_URL
    min_interval: float = MIN_SECONDS_BETWEEN_SEARCHES
    #: How long to keep retrying one page before giving up, in seconds.
    #:
    #: A fixed attempt count was the wrong shape: 8 attempts at 2/4/8/16/32/60s
    #: lasted ~4 minutes, and GitHub answered 502 for longer than that during a
    #: live run. A multi-hour load should wait out an outage, not throw away its
    #: progress, so the budget is expressed as *time*. 30 minutes is generous
    #: enough for a real incident and bounded enough that a permanently broken
    #: request still fails visibly.
    retry_budget_seconds: float = 30 * 60
    max_retries: int = 100
    sleep: Any = time.sleep
    #: Points and time spent, for the ticket's cost reporting.
    points_used: int = 0
    seconds_slept: float = 0.0
    calls: list[tuple[str, str | None]] = field(default_factory=list)
    _last_call_at: float | None = None

    @classmethod
    def from_environment(cls) -> GitHubGraphQLClient:
        """`GITHUB_TOKEN`, else the `gh` CLI session. Never read from disk (D9)."""
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            result = subprocess.run(
                ["gh", "auth", "token"], capture_output=True, text=True, check=False
            )
            token = result.stdout.strip() if result.returncode == 0 else ""
        if not token:
            raise RateLimitExhausted(
                "no GITHUB_TOKEN in the environment and no `gh` session; "
                "ticket 006 never stores a token on disk"
            )
        return cls(token=token)

    # ------------------------------------------------------------------ #
    def _wait(self) -> None:
        if self._last_call_at is not None:
            elapsed = time.monotonic() - self._last_call_at
            if elapsed < self.min_interval:
                pause = self.min_interval - elapsed
                self.sleep(pause)
                self.seconds_slept += pause

    def _post(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        body = urllib.request.Request(
            self.url,
            data=_encode({"query": query, "variables": variables}),
            headers={
                "Authorization": f"bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "github-analytics-data-engineering-flow",
            },
            method="POST",
        )
        with urllib.request.urlopen(body, timeout=60) as response:
            return _decode(response.read())

    def connection_page(
        self, kind: str, repo_slug: str, after: str | None
    ) -> dict[str, Any]:
        """One page of a repository connection (`issues` or `pull_requests`).

        `search` was abandoned here: it stops at **1 000 results** while reporting
        tens of thousands, so a "full history" through it is a silent lie
        (measured 2026-11-28). Connections page without that cap.
        """
        if kind not in _QUERIES:
            raise ValueError(
                f"unknown connection {kind!r}; expected {sorted(_QUERIES)}"
            )
        owner, name = queries.split_slug(repo_slug)
        variables: dict[str, Any] = {"owner": owner, "name": name}
        if after:
            variables["after"] = after
        return self._request(_QUERIES[kind], variables, label=f"{kind}:{repo_slug}")

    def _request(
        self, query: str, variables: dict[str, Any], label: str
    ) -> dict[str, Any]:
        """POST one query, retrying transient failures within the time budget.

        Shared by the connection pages and the detail fan-out so the retry policy
        has exactly one implementation — the whole reason a 502 ended a three-hour
        run is that this logic used to live inside `connection_page` only.
        """
        last_error: Exception | None = None
        deadline = time.monotonic() + self.retry_budget_seconds
        for attempt in range(self.max_retries):
            self._wait()
            try:
                payload = self._post(query, variables)
                self.calls.append((label, variables.get("after")))
                rate = (payload.get("data") or {}).get("rateLimit") or {}
                self.points_used += int(rate.get("cost") or 0)
                return payload
            except urllib.error.HTTPError as exc:  # 403 / 429 limits, 5xx transient
                last_error = exc
                # Transient server errors are expected on a long run: GitHub
                # answered 502 Bad Gateway for minutes at a time on 2026-11-28.
                # Keep retrying until the time budget runs out, not until an
                # attempt counter does — a 3-hour load must not die at page 100
                # because of a 5-minute outage.
                retryable = exc.code in (403, 429) or 500 <= exc.code < 600
                if not retryable or time.monotonic() >= deadline:
                    break
                retry_after = float(
                    (exc.headers or {}).get("Retry-After")
                    or min(2 ** (attempt + 1), 60)
                )
                self.sleep(retry_after)
                self.seconds_slept += retry_after
            except (
                http.client.IncompleteRead,
                urllib.error.URLError,
                TimeoutError,
            ) as exc:
                # A truncated body or dropped connection is not an HTTP status at
                # all — `IncompleteRead` ended a live run at ~page 15. These are
                # the most transient failures there are, so retry them too.
                last_error = exc
                if time.monotonic() >= deadline:
                    break
                backoff = min(2 ** (attempt + 1), 60)
                self.sleep(backoff)
                self.seconds_slept += backoff
            finally:
                self._last_call_at = time.monotonic()
        raise RateLimitExhausted(
            f"{label} failed after {self.max_retries} attempts "
            f"over {self.retry_budget_seconds:.0f}s budget: {last_error}"
        )

    # ------------------------------------------------------------------ #
    def detail_page(
        self,
        repo_slug: str,
        number: int,
        comments_after: str | None = None,
        reviews_after: str | None = None,
    ) -> dict[str, Any]:
        """One page of a *single* item's comments/reviews (D7 fan-out).

        The fan-out exists because the page query can only ask for a small inline
        window before GitHub answers `RESOURCE_LIMITS_EXCEEDED` (see
        `queries.COMMENTS_INLINE`). This query targets one item, so 100 comments
        at a time is far below the node budget.
        """
        owner, name = queries.split_slug(repo_slug)
        variables: dict[str, Any] = {"owner": owner, "name": name, "number": number}
        if comments_after:
            variables["commentsAfter"] = comments_after
        if reviews_after:
            variables["reviewsAfter"] = reviews_after
        return self._request(queries.DETAIL_QUERY, variables, label=f"detail:{number}")

    def detail_comments(
        self, repo_slug: str, number: int, skip: int = 0
    ) -> Iterator[dict[str, Any]]:
        """Every comment beyond `skip` for one item, following the cursor.

        `skip` matters: the page query already returned the first
        `queries.COMMENTS_INLINE` comments, and the detail query starts from the
        beginning. Without skipping, appending would duplicate them in the child
        table — a silent data-quality bug rather than an error.
        """
        after: str | None = None
        emitted = 0
        while True:
            payload = self.detail_page(repo_slug, number, comments_after=after)
            node = self._detail_node(payload)
            connection = node.get("comments") or {}
            for comment in connection.get("nodes") or []:
                if emitted >= skip:
                    yield comment
                emitted += 1
            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return
            after = page_info.get("endCursor")

    def detail_reviews(
        self, repo_slug: str, number: int, skip: int = 0
    ) -> Iterator[dict[str, Any]]:
        """Every review beyond `skip` for one pull request (same contract)."""
        after: str | None = None
        emitted = 0
        while True:
            payload = self.detail_page(repo_slug, number, reviews_after=after)
            node = self._detail_node(payload)
            connection = node.get("reviews") or {}
            for review in connection.get("nodes") or []:
                if emitted >= skip:
                    yield review
                emitted += 1
            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return
            after = page_info.get("endCursor")

    def batched_comments(
        self,
        repo_slug: str,
        requests: dict[int, tuple[int, str | None]],
    ) -> dict[int, dict[str, Any]]:
        """Comments for many items at once, using aliases.

        `requests` maps an item number to `(already_have, cursor)`: how many
        comments the caller already holds and where to resume. Each alias uses
        its *own* cursor, which sidebar-steps the whole problem of aligning
        per-item offsets when items need different pages.

        Returns `{number: {"nodes": [...], "hasNextPage": bool, "endCursor": ...,
        "totalCount": n}}` so the caller can decide whether to ask again.
        """
        if not requests:
            return {}
        owner, name = queries.split_slug(repo_slug)
        results: dict[int, dict[str, Any]] = {}
        numbers = list(requests)[: queries.BATCH_SIZE]
        aliases = []
        for index, number in enumerate(numbers):
            cursor = requests[number][1]
            cursor_literal = f'"{cursor}"' if cursor else "null"
            aliases.append(
                f"  i{index}: issueOrPullRequest(number: {number}) {{\n"
                f"    ... on Issue {{ number comments(first: {queries.BATCH_COMMENTS_INLINE}, "
                f"after: {cursor_literal}) {{ totalCount pageInfo {{ hasNextPage endCursor }} "
                "nodes { databaseId bodyText createdAt updatedAt author { login } } } }\n"
                f"    ... on PullRequest {{ number comments(first: {queries.BATCH_COMMENTS_INLINE}, "
                f"after: {cursor_literal}) {{ totalCount pageInfo {{ hasNextPage endCursor }} "
                "nodes { databaseId bodyText createdAt updatedAt author { login } } } }\n"
                "  }"
            )
        query = (
            "query BatchDetail($owner: String!, $name: String!) {\n"
            "  rateLimit { cost remaining }\n"
            "  repository(owner: $owner, name: $name) {\n"
            + "\n".join(aliases)
            + "\n  }\n}"
        )
        payload = self._request(query, {"owner": owner, "name": name}, label="fanout")
        if payload.get("errors"):
            # RESOURCE_LIMITS_EXCEEDED depends on what the *items* contain, not
            # only on how many aliases there are: the same 20-alias query measures
            # fine (1.2 s, cost 1), yet a live batch failed. Degrade by halving
            # instead of failing the whole load — recursion converges in a few
            # steps, and a single-item batch that still fails is a real error.
            if len(numbers) > 1:
                midpoint = len(numbers) // 2
                left = self.batched_comments(
                    repo_slug, {n: requests[n] for n in numbers[:midpoint]}
                )
                right = self.batched_comments(
                    repo_slug, {n: requests[n] for n in numbers[midpoint:]}
                )
                return {**left, **right}
            raise RuntimeError(
                f"GitHub GraphQL returned errors for a single-item batch: "
                f"{payload['errors'][:2]}"
            )
        repository = (payload.get("data") or {}).get("repository") or {}
        for index, number in enumerate(numbers):
            connection = ((repository.get(f"i{index}") or {}).get("comments")) or {}
            results[number] = {
                "nodes": list(connection.get("nodes") or []),
                "hasNextPage": bool(
                    (connection.get("pageInfo") or {}).get("hasNextPage")
                ),
                "endCursor": (connection.get("pageInfo") or {}).get("endCursor"),
                "totalCount": connection.get("totalCount") or 0,
            }
        return results

    @staticmethod
    def _detail_node(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("errors"):
            raise RuntimeError(f"GitHub GraphQL returned errors: {payload['errors']}")
        repository = (payload.get("data") or {}).get("repository") or {}
        return repository.get("issueOrPullRequest") or {}

    # ------------------------------------------------------------------ #
    def pages(self, kind: str, repo_slug: str) -> Iterator[dict[str, Any]]:
        """Every page of one connection, following `endCursor` (D5, D6).

        Each call starts a fresh cursor, so the two resources page independently.
        They cannot share one iterator: whichever resource is iterated first would
        drain it, which is exactly how the first version of this source lost the
        whole `pull_requests` table.
        """
        after: str | None = None
        while True:
            payload = self.connection_page(kind, repo_slug, after)
            yield payload
            page_info = connection_of(payload, kind).get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return
            after = page_info.get("endCursor")


def _encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _decode(raw: bytes) -> dict[str, Any]:
    return json.loads(raw.decode("utf-8"))
