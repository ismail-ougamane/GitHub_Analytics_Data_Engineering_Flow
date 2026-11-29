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
        last_error: Exception | None = None
        deadline = time.monotonic() + self.retry_budget_seconds
        for attempt in range(self.max_retries):
            self._wait()
            try:
                payload = self._post(_QUERIES[kind], variables)
                self.calls.append((f"{kind}:{repo_slug}", after))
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
            f"{kind} failed after {self.max_retries} attempts "
            f"over {self.retry_budget_seconds:.0f}s budget: {last_error}"
        )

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
