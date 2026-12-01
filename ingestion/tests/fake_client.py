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

from github_graphql import queries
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

    def _node_for(self, number: int) -> dict[str, Any]:
        for pages in self._pages.values():
            for page in pages:
                for node in page["data"]["search"]["nodes"]:
                    if node.get("number") == number:
                        return node
        return {}

    def detail_comments(self, repo_slug: str, number: int, skip: int = 0):
        """Replays the fixture's comments, honouring `skip`.

        The fake serves the *same* list the page query carries, as the real API
        does (the detail query starts at comment 0 regardless of the inline
        window). A `skip` bug therefore shows up here as duplicated child rows,
        not only in production.
        """
        connection = self._node_for(number).get("comments") or {}
        yield from list(connection.get("nodes") or [])[skip:]

    def detail_reviews(self, repo_slug: str, number: int, skip: int = 0):
        connection = self._node_for(number).get("reviews") or {}
        yield from list(connection.get("nodes") or [])[skip:]

    def batched_comments(self, repo_slug: str, requests: dict):
        """Replays the fixture's comments per item, starting at the caller's offset.

        `requests` is `{number: (already_have, cursor)}`. The fake honours
        `already_have` so a duplication bug shows up here as extra child rows.
        """
        results: dict[int, dict] = {}
        # Record the request so a test can assert the fan-out is *batched* rather
        # than one call per item: an unobserved stub cannot prove call counts.
        self.calls.append(("fanout", None))
        for number, (already_have, _cursor) in requests.items():
            node = self._node_for(number)
            connection = node.get("comments") or {}
            everything = list(connection.get("nodes") or [])
            results[number] = {
                "nodes": everything[already_have:],
                "hasNextPage": False,
                "endCursor": None,
                "totalCount": connection.get("totalCount") or len(everything),
            }
        return results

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
        # The fixtures were captured with a 30-comment window; production asks for
        # `queries.COMMENTS_INLINE`. Truncating here is what makes the page a real
        # page: without it `totalCount == len(nodes)` always, the fan-out never
        # fires, and the very bug this test exists for cannot be observed.
        for node in page["data"]["repository"][field]["nodes"]:
            comments = node.get("comments")
            if comments and len(comments.get("nodes") or []) > queries.COMMENTS_INLINE:
                comments["nodes"] = comments["nodes"][: queries.COMMENTS_INLINE]
                comments["pageInfo"] = {"hasNextPage": True}
        page["data"]["repository"][field]["pageInfo"] = {
            "hasNextPage": index + 1 < len(pages),
            "endCursor": f"cursor-{index}",
        }
        self.points_used += int(
            (page.get("data") or {}).get("rateLimit", {}).get("cost") or 1
        )
        return page
