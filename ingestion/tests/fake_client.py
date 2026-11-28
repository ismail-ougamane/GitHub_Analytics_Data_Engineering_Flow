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

    def __init__(self, pages: list[dict[str, Any]] | None = None) -> None:
        super().__init__(token="fake-token-not-used", min_interval=0.0)
        self._pages = (
            copy.deepcopy(pages) if pages is not None else self._from_fixtures()
        )

    @staticmethod
    def _from_fixtures() -> list[dict[str, Any]]:
        return [
            json.loads((FIXTURES / name).read_text(encoding="utf-8"))
            for name in ("search_page_pr.json", "search_page_issue.json")
        ]

    def search_page(self, expression: str, after: str | None) -> dict[str, Any]:
        self.calls.append((expression, after))
        index = 0 if after is None else int(after.split("-")[1]) + 1
        if index >= len(self._pages):
            # Exhausted: an honest empty page, exactly as the API would end.
            return {
                "data": {"search": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
            }
        page = copy.deepcopy(self._pages[index])
        page["data"]["search"]["pageInfo"] = {
            "hasNextPage": index + 1 < len(self._pages),
            "endCursor": f"cursor-{index}",
        }
        self.points_used += int(
            (page.get("data") or {}).get("rateLimit", {}).get("cost") or 1
        )
        return page
