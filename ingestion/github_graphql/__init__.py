"""The GitHub GraphQL ingestion source (ticket 006).

Layout (see D2 in `docs/tickets/TICKET-006-github-graphql-dlt-source.md`):
`ingestion/` sits next to `snowflake/` and `orchestration/`; this package is the
only place the GitHub GraphQL API is spoken to.

`graphql` — the query text, the response shapes and the paging client. Kept
separate from the dlt source so the query contract can be tested without dlt,
a token or a network (Step 2 of the ticket).
"""

from __future__ import annotations

__all__ = ["DEFAULT_REPO", "github_graphql_source"]

__version__ = "0.1.0"

from github_graphql.source import DEFAULT_REPO, github_graphql_source
