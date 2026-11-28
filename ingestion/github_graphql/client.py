"""The GraphQL transport: authentication, throttling and paging.

Separated from the dlt source so it can be replaced by a fake client in tests
(D10) and so the 30-requests/minute `search` limit (D6) has one owner.

What this module deliberately does *not* do: decide what the data means. It
returns raw pages; `source.py` routes and annotates them.
"""

from __future__ import annotations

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


class GraphQLClient(Protocol):
    """The one method the source needs, so a fake client is trivial to write."""

    def search_page(self, expression: str, after: str | None) -> dict[str, Any]: ...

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
    max_retries: int = 3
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

    def search_page(self, expression: str, after: str | None) -> dict[str, Any]:
        variables = {"q": expression}
        if after:
            variables["after"] = after
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            self._wait()
            try:
                payload = self._post(queries.SEARCH_QUERY, variables)
                self.calls.append((expression, after))
                rate = (payload.get("data") or {}).get("rateLimit") or {}
                self.points_used += int(rate.get("cost") or 0)
                return payload
            except urllib.error.HTTPError as exc:  # 403 / 429 secondary limits
                last_error = exc
                retry_after = float(exc.headers.get("Retry-After") or 60)
                if exc.code not in (403, 429) or attempt == self.max_retries - 1:
                    break
                self.sleep(retry_after)
                self.seconds_slept += retry_after
            finally:
                self._last_call_at = time.monotonic()
        raise RateLimitExhausted(
            f"search failed after {self.max_retries} attempts: {last_error}"
        )

    # ------------------------------------------------------------------ #
    def search_pages(self, expression: str) -> Iterator[dict[str, Any]]:
        """Every page of one search expression, following `endCursor` (D6).

        Each call starts a fresh cursor, so two resources can page the same
        expression independently. They cannot share one iterator: whichever
        resource is iterated first would drain it, which is exactly how the
        first version of this source lost the whole `pull_requests` table.
        """
        after: str | None = None
        while True:
            payload = self.search_page(expression, after)
            yield payload
            page_info = (((payload.get("data") or {}).get("search")) or {}).get(
                "pageInfo"
            ) or {}
            if not page_info.get("hasNextPage"):
                return
            after = page_info.get("endCursor")


def _encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _decode(raw: bytes) -> dict[str, Any]:
    return json.loads(raw.decode("utf-8"))
