"""Replay the captured fixtures through the real source, no network.

A fake with the same shape as `GitHubGraphQLClient`, so the source cannot tell
the difference: `search_page` returns the captured payloads in order, and
`calls` records what was asked for (the tests assert on the paging behaviour).
"""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

from github_graphql.client import GitHubGraphQLClient

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


class FakeGraphQLClient(GitHubGraphQLClient):
    """Serves the captured pages the way the real API does: by cursor.

    An earlier version replayed pages by *call index*, which meant the first
    resource to iterate drained the stub and the second saw nothing — a harness
    artefact that masked nothing, but proved nothing either. Addressing pages by
    cursor (`None` -> page 0, `cursor-0` -> page 1, …) makes the fake behave like
    a real cursor walk, so two resources can each start at `None`.

    It **inherits** the real `search_pages` rather than re-implementing it: only
    `search_page` (the transport) is faked, so the paging loop under test is the
    one production runs. A duplicated loop in the fake is how a "paging disabled"
    regression passed the suite.
    """

    def __init__(self, pages: dict[str, list[dict[str, Any]]] | None = None) -> None:
        super().__init__(token="fake-token-not-used", min_interval=0.0)
        self._pages = (
            copy.deepcopy(pages) if pages is not None else self._from_fixtures()
        )

    @staticmethod
    def _from_fixtures() -> dict[str, list[dict[str, Any]]]:
        """Both fixtures serve both connections.

        The captured pages were produced by `search`, whose node shape matches the
        two connections (verified live: `repository.issues` and `pullRequests`
        return every field the fixtures carry). The PR page has the PR-only fields,
        the issue page has none, so `pull_request_row` filters correctly on either.
        """
        return {
            kind: [
                json.loads((FIXTURES / name).read_text(encoding="utf-8"))
                for name in ("search_page_pr.json", "search_page_issue.json")
            ]
            for kind in ("issues", "pull_requests")
        }

    @staticmethod
    def _as_connection(payload: dict[str, Any], kind: str) -> dict[str, Any]:
        """Re-home a captured `search` page under `data.repository.<camelField>`."""
        from github_graphql.client import _CONNECTION_FIELD

        field = _CONNECTION_FIELD.get(kind, kind)
        return {
            "data": {
                **(payload.get("data") or {}),
                "repository": {
                    field: copy.deepcopy((payload.get("data") or {})["search"])
                },
            }
        }

    def connection_page(
        self, kind: str, repo_slug: str, after: str | None
    ) -> dict[str, Any]:
        from github_graphql.client import _CONNECTION_FIELD, empty_page

        field = _CONNECTION_FIELD.get(kind, kind)
        self.calls.append((f"{kind}:{repo_slug}", after))
        pages = self._pages.get(kind, [])
        index = 0 if after is None else int(after.split("-")[1]) + 1
        if index >= len(pages):
            # Exhausted: an honest empty page, exactly as the API would end.
            return empty_page(kind)
        page = self._as_connection(pages[index], kind)
        page["data"]["repository"][field]["pageInfo"] = {
            "hasNextPage": index + 1 < len(pages),
            "endCursor": f"cursor-{index}",
        }
        self.points_used += int(
            (page.get("data") or {}).get("rateLimit", {}).get("cost") or 1
        )
        return page
