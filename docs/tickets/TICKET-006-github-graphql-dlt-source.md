# Ticket 006 — Build a dlt source for the GitHub GraphQL API

**Status:** in progress · **Owner:** ismail-ougamane · **Date:** 2026-11-27

> As a data engineer, I want a dlt source for issues and pull requests so that
> the raw data can be loaded.

## Acceptance criteria

Every criterion names the **test** that proves it. There are no screenshots in
this ticket: a criterion that cannot fail is not a criterion.

| ID | Criterion | Proof (automated) |
|----|-----------|-------------------|
| AC-1 | Issues are extracted with comments, reactions, labels and assignees | `ingestion/tests/test_source.py` — `test_ac1_issues_are_extracted`, `test_ac1_issues_carry_comments`, `..._reactions`, `..._labels`, `test_ac1_assignees_are_a_table_even_when_empty` |
| AC-2 | Pull requests are extracted with comments, reactions, labels and assignees | `ingestion/tests/test_source.py` — `test_ac2_pull_requests_are_extracted`, `test_ac2_pull_requests_also_appear_as_issues`, `test_ac2_pull_request_children_are_populated` |
| AC-3 | Pull requests also carry reviews, merge fields and code-change sizes | `ingestion/tests/test_source.py` — `test_ac3_pull_requests_carry_reviews`, `test_ac3_merge_fields_land`, `test_ac3_code_change_sizes_are_integers` |
| AC-4 | Nested lists land as child tables linked by `_dlt_parent_id` | `ingestion/tests/test_source.py` — `test_ac4_every_child_row_has_a_parent_id`, `test_ac4_every_parent_id_resolves` (a real join), `test_ac4_child_rows_are_not_scalars`; plus four warehouse-side `LEFT JOIN` checks in `verify_live.py` |
| AC-5 | The pipeline loads into the Snowflake raw layer through the existing loader identity | `ingestion/tests/test_pipeline_snowflake.py` (offline config) + `ingestion/tests/verify_live.py` — 14 live checks incl. `_dlt_parent_id` joins and the grant set unchanged; the only new objects are the `github_raw.github_graphql` schema and its tables, owned by `data_engineer` |

## Scope

**In:** `apache/airflow` issues and pull requests, with comments, reactions,
labels, assignees, reviews, merge fields and code-change sizes, loaded to
`github_raw` through the `dlt_dev` key pair provisioned by Ticket 005.

**Explicitly out** (decided, so a reviewer does not have to guess):

- commit-level change size (`pull_requests__commits`) — only the aggregate
  `additions` / `deletions` / `changed_files`;
- milestones, projects, timelines, issue events, `statusCheckRollup`;
- discussions, releases, commits as first-class resources;
- delete-marking / soft deletes — a raw load is a snapshot of what the API
  returned;
- Airflow orchestration of the load (a separate ticket; this repo's DAGs live
  in `orchestration/`).

## Decisions (D1–D10)

### D1 — Ticket number 006, no Airflow in this PR

The last used number is 005 and no ticket doc exists for 006 (checked with
`git ls-tree main docs/tickets/`). Orchestration is deliberately *not* part of
this change: the source must be provable with `pytest` before a scheduler is
allowed to depend on it.

### D2 — The code lives in `ingestion/`, not `dlt/` or `src/`

`dlt/` would shadow the installed package name. `ingestion/` sits next to
`snowflake/` and `orchestration/`, the layout Ticket 005 established. The root
`pyproject.toml` keeps its Snowflake tooling and gains only the `dlt`
dependency.

### D3 — `__typename` decides the shape of one `search` resource

The user's decision was "one box": `search(type: ISSUE)` returns a union of
`Issue | PullRequest`, and a pull request *is* an issue. A single search
therefore pages over both, and each node is routed by `__typename`:

- **`issues`** — every issue **and** every pull request gets a root row here
  (PRs included, so comments/labels/assignees/reactions have one owner);
- **`pull_requests`** — PR-only fields (`merged`, `merged_at`, `merged_by`,
  `merge_commit_sha`, `mergeable`, `additions`, `deletions`, `changed_files`,
  `is_draft`) keyed by the same `number`, plus its `__reviews` child list.

`number` is the natural key in both; it is scoped by repository, and the
repository is a pipeline parameter, so one dataset holds one repository.

### D4 — Nested lists are annotated, because "child table" is not the default

This is the risk behind AC-4. Nested lists are only normalised into child tables
linked by `_dlt_parent_id` when the source says so; a list that is not annotated
can land as a JSON blob instead, and the AC would be violated while the load
still "succeeds". Every nested list therefore carries an explicit table hint,
and the AC-4 test asserts `_dlt_parent_id` on **every** child table rather than
trusting the default.

### D5 — Full history on the first run (`incremental` cursor on `UPDATED_AT`)

The user's decision: *"first full the update"*. The resource is `incremental` on
`updatedAt` with a cursor, which gives three things at once:

1. **first run** — no cursor, so the whole history is paged;
2. **re-runs** — only issues/PRs updated since the last run;
3. **resumability** — dlt's "finished loading / restore from destination" writes
   each page as it is extracted, so an interrupted run continues instead of
   restarting.

### D6 — Cost is measured, not guessed

Probed with the `ismail-ougamane` token via `rateLimit.cost`, page size 100,
`repo:apache/airflow`:

| Query shape (page of 100) | Cost |
|---|---|
| `number` + `title` + `totalCount`s | **3 points** |
| + bodies, comments(30), reviews(20), labels, assignees, reactions | **5 points** |

Volume: **15 537 issues + 56 267 PRs = 72 000 nodes ⇒ ≈ 718 search pages**. At
5 points/page that is **≈ 3 600 points**, inside the **5 000 points/hour**
budget — but the binding limit is **30 search requests/minute**, i.e. **≈ 24
minutes of wall clock** for a full history, plus fan-out requests. Consequences:

- page size is fixed at **100** (the maximum) and pagination is cursor-based;
- the client throttles on `X-RateLimit-*` / `Retry-After` — a tested component,
  not a comment;
- the full run is **resumable** (D5), never a blocking demo step.

### D7 — Fan-out for comments and reviews rather than silent truncation

A nested connection returns at most its `first:` argument with no cursor. The
page query asks for 30 comments and 20 reviews inline (cost 5/page, measured);
an item whose `totalCount` exceeds that window gets **one extra detail query**
paginated to completion. Accepting the truncation was rejected because in a
full-history load it is silently lossy: the raw layer would claim to be raw
while missing rows.

Reactions, labels and assignees are the documented exception: high width, low
value per row, read inline and **capped at the first 100**, with the cap written
here. An issue with >100 reactions is rare; a review thread with >20 entries is
not.

### D8 — Two destinations, one code path

`ingestion` is tested offline against a `filesystem` destination (AC-4 needs no
network), then loaded live into Snowflake with
`dlt.pipeline(destination="snowflake", dataset_name="github_graphql")`. The live
target reuses Ticket 005 exactly: user `dlt_dev`, key pair
`~/.snowflake/keys/github_raw/dlt_dev/rsa_key.p8`.

**Amended 2026-11-28 by a live load.** The first plan said the dataset would be
`PUBLIC`, because Ticket 005 granted `USAGE` on `github_raw.PUBLIC`. That is
insufficient: 005 deliberately did *not* grant `CREATE TABLE` there, so the load
fails with `Insufficient privileges to operate on schema 'PUBLIC'`. 005's own
design is that dlt creates its schema as `data_engineer` and owns it, so the
dataset is **`github_raw.github_graphql`**. No grant and no new database, role,
user or warehouse is added — verified live: `data_engineer` keeps exactly its
four privileges and owns only objects it created.

### D9 — The token never touches the repository

The source reads `GITHUB_TOKEN` from the environment; the live test falls back
to the `gh` CLI session (`gh auth token`) for the operator's convenience. No
token is written to disk, logged or asserted on, per `.gitignore` and
CONTRIBUTING ("No secrets, ever"). Confirmed scopes: `repo`, `read:org`,
`workflow`, `gist`.

### D10 — Tests first, and a test that can fail

Each step ends with a **RED → GREEN** pair: the test fails for the intended
reason, then passes. The AC-4 test is the keystone: it is the only thing between
"dlt loaded something" and "the nested lists are child tables".

## Repository correction (found while probing)

The ticket text does not name a repository. The repo used throughout the project
(`README`, `learning/src/tutor/prompts.py`) was written as
`airflow-apache/airflow`, which **does not exist** — GraphQL answers
`NOT_FOUND` / "Could not resolve to a Repository". The real slug is
**`apache/airflow`** (public, 15 537 issues, 56 267 PRs), and that is the default
`repo_slug` of the source. Recorded here because a wrong slug fails as an opaque
GraphQL error further down the line.

## Plan (steps)

Each step ends with a demo and a test to review before the next one starts.

| Step | Deliverable | Test |
|---|---|---|
| 0 | this document + the row in `docs/tickets/README.md` | every AC and decision present; the index links to the file |
| 1 | `dlt` dependency, `ingestion/github_graphql/` skeleton, `ingestion/tests/` | import test + `dlt.__version__`, shown RED then GREEN |
| 2 | the GraphQL query + captured page fixtures | every fixture field is requested; out-of-scope fields are not |
| 3 | the paginated resource, `__typename` routing, nested hints, throttle, fan-out | `filesystem` load: AC-1/2/3 tables populated, **AC-4 `_dlt_parent_id` on every child table** |
| 4 | the Snowflake pipeline | offline dialect/config test + scoped live load, `list_tables` proof, Ticket 005 grants unchanged |
| 5 | `verify_live.py`, full-history run, changelog, README, draft PR | verify exits non-zero when a table is missing, then green; points used reported |

## Changelog

### 2026-11-27

- Branch `feat/ticket-006-github-graphql-dlt-source` created off `main`.
- **Step 0** — this ticket doc and the `docs/tickets/README.md` row.
- Recorded the contract agreed with the user: ticket 006, no Airflow, target
  `apache/airflow`, one `search` root, defaults for fan-out and code layout,
  full history on first run.
- Measured the GraphQL cost rather than assuming it (`rateLimit.cost`): 3–5
  points per 100-node page, 72 000 nodes ≈ 3 600 points, and the real ceiling is
  **30 search requests/minute**, not the 5 000-points/hour budget.
- Found that `airflow-apache/airflow` does not exist; the correct slug is
  `apache/airflow` (see "Repository correction").
- Carried the unrelated local `.gitignore` line (`learning`) onto this branch so
  a non-tracked working tree does not block the checkout.
- **Rebased onto the Ticket 005 branch** (`809c3c7`, stacked PR): 006 needs
  `pyproject.toml` and `snowflake/`, and neither is on `origin/main` — Ticket 005
  is not merged yet. A first rebase onto `origin/main` had produced a tree
  without `pyproject.toml`; that branch was discarded, not force-pushed.

### 2026-11-27 — Step 1: skeleton and dependency

- `dlt[snowflake]>=1.0` added to `pyproject.toml` (installed: **dlt 1.32.0**, via
  `uv sync`); the project description now says `tickets 005+`.
- New package `ingestion/github_graphql/` with `__init__.py` (version, docstring
  pointing at D2); `ingestion/tests/conftest.py` puts `ingestion/` on `sys.path`
  the way `snowflake/tests/test_setup_sql.py` does, and
  `ingestion/tests/fixtures/` is created for Step 2.
- `ingestion/tests/test_package.py` — 5 checks: the package imports, it lives in
  `ingestion/` and no `dlt/` directory exists, `dlt` is installed and `>=1.0`,
  `dlt` is declared in `pyproject.toml`, the fixtures dir exists.
- **RED → GREEN recorded.** RED: `test_dlt_is_installed_and_new_enough` and
  `test_dlt_is_pinned_in_pyproject` failed (`ModuleNotFoundError: dlt`,
  `assert '"dlt' in 'snowflake-connector-python>=3.17.0'`), 2 failed / 12 passed.
  GREEN after `uv sync`: **14 passed**. A second RED proof, with a fake
  `dlt.__version__ = "0.5.0"` on `PYTHONPATH`, fails on
  `assert (0, 5) >= (1, 0)` — the guard rejects a silently downgraded dlt.
- **No regression:** `pytest snowflake/tests` still **14 passed**;
  `ruff check` and `ruff format --check` clean.

### 2026-11-27 — Step 2: the GraphQL contract, offline

- `ingestion/github_graphql/queries.py` — the one `SEARCH_QUERY` (page size 100,
  cursor `$after`, `rateLimit` for self-throttling), a `DETAIL_QUERY` for fan-out
  (D7), the field lists (`ISSUE_FIELDS`, `PULL_REQUEST_FIELDS`), the
  `OUT_OF_SCOPE_FIELDS` list, `search_expression()`, and a small
  `selected_fields()` parser that makes "out of scope" machine-checkable.
- Two **verbatim live fixtures** (`ingestion/tests/fixtures/`), captured with
  `gh` and reproducible via `refresh_fixtures.py` (cost: **2 points**):
  `search_page_pr.json` (PR #11195: 17 comments, 15 reviews, 59 reactions,
  2 labels, merged, 2534/3213/59) and `search_page_issue.json` (issue #11334:
  22 comments, 187 reactions → **100 inline**, 5 labels).
- `ingestion/tests/test_queries.py` — 37 checks: fixture validity, no token in a
  fixture, every field the query declares is really requested, one `search` for
  both fragments, page size / cursor / inline windows, the fan-out trigger is
  readable per item, the cap is a *detectable* truncation, and the parser itself.
- **RED → GREEN, three times:**
  1. the first run failed 4 tests: the fixture lacked search-level `pageInfo`
     and the field scan reported nothing — the scan was the bug, replaced by
     `selected_fields()`;
  2. injecting `statusCheckRollup` into `DETAIL_QUERY` **passed**, which exposed
     a real hole — the guard only checked `SEARCH_QUERY`. Parametrising it over
     `ALL_QUERIES` made the same injection fail as
     `[statusCheckRollup-DETAIL_QUERY]`;
  3. the refresh script replaced *every* `first: 100`, silently shrinking the
     reaction window to 1 and breaking the cap test. Fixed to change only the
     page size; the fixture now shows 187 → 100 as intended.
- Final: **51 ingestion tests + 14 Snowflake = 65 passed**; ruff clean;
  `refresh_fixtures.py` re-runs and reproduces the fixtures exactly apart from
  `rateLimit` (asserted by a test).

### 2026-11-28 — Step 3: the source and the AC-4 proof

- New modules: `client.py` (token from the environment, 30/minute throttle,
  `Retry-After` handling, cursor paging), `normalize.py` (`__typename` routing,
  child lists, connection totals), `source.py` (`@dlt.source` with `issues` and
  `pull_requests` resources, `incremental` on `updatedAt`, injectable client and
  `state_section`), plus `ingestion/tests/fake_client.py` (cursor-addressed
  replay of the two fixtures, inheriting the real `search_pages`).
- `ingestion/tests/test_source.py` — 29 checks covering **AC-1…AC-4**, D5 and D7.
- **Proven load** (real pipeline, `filesystem` destination, fixture replay):

  | table | rows | `_dlt_parent_id` |
  |---|---|---|
  | `issues` | 2 | — (parent) |
  | `issues__comments` | 39 | yes |
  | `issues__labels` | 7 | yes |
  | `issues__reactions` | 159 | yes |
  | `pull_requests` | 1 | — (parent) |
  | `pull_requests__reviews` | 15 | yes |

- **Four bugs found by this step's own tests, each fixed:**
  1. `normalize._children` passed the *connection object* to dlt, so child tables
     became one `value` column holding the strings `totalCount`/`nodes`. Fixed to
     pass `nodes`; a test now asserts a child row can never be a connection key.
  2. The fake replayed pages by *call index*, so the first resource drained it and
     `pull_requests` silently vanished. Rewritten to address pages by cursor.
  3. The fake **duplicated** `search_pages`, so a "paging disabled" regression in
     the real client passed the suite. The fake now inherits the real loop.
  4. A `... or True` made the "expected tables exist" test unable to fail; it now
     asserts a concrete set, and states the `issues__assignees` gap explicitly.
- **Three recorded RED proofs** (each 7 failing tests): connection-passthrough,
  `__typename` routing disabled, paging disabled.
- **Documented gap:** dlt creates a child table only when the list is present, so
  `issues__assignees` does not exist for these fixtures (both items genuinely have
  zero assignees). The test asserts that absence *and* fails if an assignee ever
  appends without the ticket being updated.
- **Known sharp edge:** dlt restores incremental state between runs in one
  process, so a second in-process iteration can appear to lose rows. Tests assert
  on a load, and `state_section` is a source parameter so a second repository (or
  a test) need not inherit the first one's cursor.
- Final: **80 ingestion tests + 14 Snowflake = 94 passed**; ruff clean.

### 2026-11-28 — Step 4: the Snowflake destination, proven live

- New `ingestion/github_graphql/snowflake.py`: credentials from the key pair
  (`~/.snowflake/keys/github_raw/dlt_dev/rsa_key.p8`, never the repo), account from
  `SNOWFLAKE_ACCOUNT` or `~/.snowflake/connections.toml`, dataset `github_graphql`.
- New `ingestion/tests/test_pipeline_snowflake.py` (10 offline checks) and
  `ingestion/tests/verify_live.py` (**14 live checks**, non-zero exit on failure —
  proven by pointing it at a non-existent dataset: `1/7 checks passed`, `exit 1`).
- **Live load succeeded** (`state: loaded`, 2 points of fixture replay) into
  `github_raw.github_graphql`: `issues` (1), `issues__comments` (17),
  `issues__labels` (2), `issues__reactions` (59), `pull_requests` (1),
  `pull_requests__reviews` (15). **14/14 live checks pass**, including four
  warehouse-side `LEFT JOIN` orphan checks on `_dlt_parent_id`, and
  `AC-3` read back from the warehouse: `#11195 +2534/-3213/59 merged=True by=kaxil`.
- **Three live findings, each corrected in the code:**
  1. **dlt's Snowflake fields are `username` / `host`, not `user` / `account`.**
     A wrong key is silently ignored by the resolver, which surfaced as
     *"missing field `host`"* rather than *"unknown field `user`"*.
  2. **`host` must be the account *locator*, not a hostname.** Passing
     `acct.snowflakecomputing.com` made dlt request
     `acct.snowflakecomputing.com.snowflakecomputing.com` and fail on the
     certificate. The connector's own `con.host` confirmed the real host.
  3. **The load cannot go into `PUBLIC`.** Ticket 005 granted `USAGE` but not
     `CREATE TABLE` on `github_raw.PUBLIC`, so the load failed with
     `100132 … Insufficient privileges to operate on schema 'PUBLIC'`. Verified the
     intended path works: `data_engineer` may `CREATE SCHEMA`, and dlt then owns
     what it creates. **D8 is therefore amended: the dataset is
     `github_raw.github_graphql`, not `PUBLIC`.** No grant was added;
     `data_engineer` still holds exactly Ticket 005's four privileges, and owns only
     objects whose name contains `GITHUB_GRAPHQL` (checked live: 22 grants,
     **0 foreign ownership**).
- Final: **90 ingestion tests + 14 Snowflake = 104 passed**; ruff clean.

### 2026-11-28 — Step 5: live probes found the search cap; D3 and D5 rewritten

**The probe that changed the design.** Before committing to a 25-minute run I
measured the API instead of trusting the plan:

| Probe | Result |
|---|---|
| `repo:apache/airflow is:issue` | 15 539, **every node `Issue`** — no pull requests |
| `repo:apache/airflow sort:updated-asc`, first 100 | **100 % `Issue`** (issues sort ahead of PRs) |
| `search` paginated past page 10 | **`hasNextPage: false` at 1 000 results**, `issueCount` says 71 822 |
| `repository.pullRequests` paginated | `totalCount 56 349`, `hasNextPage: true` at page 12 |

Consequences, all of them corrections to earlier decisions:

- **D3 rewritten: `search` is gone; the source pages two connections.**
  `repository.issues` (15 559, includes PRs as `Issue` nodes) and
  `repository.pullRequests` (56 349, carries the AC-3 fields). Every field the
  tickets need was verified present on both.
- **D5 was unachievable as written.** "First run pages the whole history" is
  impossible through `search`: only 1 000 of 71 822 items are reachable, so dlt
  would have reported a clean `loaded` over a 1 000-item prefix while
  `issueCount` disagreed. That is exactly the silent truncation D7 rejects.
- PR detection no longer uses `__typename` (the issues connection labels PRs as
  `Issue`); it uses *which query produced the node*.
- A live `502 Bad Gateway` during the first smoke run forced 5xx retry with
  exponential backoff (403/429 already retried); a 401 is still not retried.
- The live `KeyError: 'pull_requests'` proved the API's camelCase
  (`repository.pullRequests`) differs from our snake_case resource name; the
  mapping is now explicit and tested. 93 offline tests were green when that
  failed, because they read the same key the code wrote.
- New `ingestion/run.py` (resumable, `--max-pages` for bounded runs) and
  `ingestion/run_full.sh` (detached launch, logs to `/tmp/full_run.log`).
- Offline suite: **93 tests**.

### 2026-11-28 — the full run's own failures, and what they taught

The full history was attempted four times; each death was a real defect, fixed:

1. **`502 Bad Gateway`** at pullRequests page 3 → retries were 3 with 2/4/8 s
   backoff. Raised to 8 attempts, capped at 60 s.
2. **`IncompleteRead(219264 bytes read, 145091 more expected)`** at ~page 15 — a
   truncated body is *not* an HTTP status, so it bypassed the HTTPError branch
   entirely. `http.client.IncompleteRead`, `URLError` and `TimeoutError` now get
   their own retry clause.
3. **`504 Gateway Timeout`** at pullRequests page 16, after 8 retries. Not
   throttling (4 716 of 5 000 points were left): the query was **too heavy**.
   Timed directly — page 100 with five nested lists took *7 s at page 1 and
   9–24 s deep*; page 50 with two nested lists took a flat **4.4 s mean**
   (max 8.2 s, 12/12 pages, cost 1). `PR_PAGE_SIZE = 50`, `PR_COMMENTS_INLINE =
   20`, `PR_REVIEWS_INLINE = 10`.
4. **A silent corruption found while making (3) work.** Dropping `labels`,
   `assignees` and `reactions` from the PR query is safe *because*
   `repository.issues` covers every PR (D3) — but `split_page` was still building
   `issues` rows out of PR pages, yielding `labels_total_count: None, labels: []`.
   On a `merge` write disposition that would have **blanked the real label rows**.
   PR pages now emit only `pull_requests` rows, and two tests pin both the rule
   and the reason it exists.

Measured throughput after the fix: **~7 s/page** sustained, so ~1 440 pages is
under three hours — the API's compute budget, not the loader.

5. **The same 504 then hit `issues` at page 49**, which proved the cause was
   general and not specific to `pullRequests`. Timed at depth, four shapes:

   | Query | Result |
   |---|---|
   | issues, page 100 + 4 lists | 6.5 s early → **38 s at page 11** → 504 |
   | issues, page **50** + 4 lists | **3.7 s mean**, 4.8 s max, cost 2, stable |
   | pullRequests, page 100 + 5 lists | 7 s → 9–24 s deep → 504 at page 16 |
   | pullRequests, page **50** + 5 lists | **6.9 s mean**, 8.6 s max, cost 3, stable |

   **Page size, not field count, was the lever.** The intermediate fix (dropping
   PR `labels`/`assignees`/`reactions`) was reverted: at 50 items the full field
   set is affordable, so no data is traded away for speed. This also meant undoing
   the "PR pages emit only PR rows" rule, which existed *because* those lists had
   been removed; its replacement test asserts the opposite invariant — that a
   PR-derived issue row keeps its labels and counts, which is what would break if
   the lists were ever dropped again.

6. **A sustained 502 killed the run again at `issues` page ~100.** The retry
   policy was the defect: 8 attempts with capped backoff covers only ~4 minutes,
   and GitHub was unavailable for longer than that. The budget is now **time**
   (30 minutes per page) instead of an attempt count, because throwing away a
   three-hour load over a five-minute outage is the wrong trade. Two tests pin
   it: twelve consecutive 502s must not end the load, and a zero budget must
   still fail visibly.

7. **`RESOURCE_LIMITS_EXCEEDED` at `issues` page 153.** A *partial* response:
   `data` present, every `comments.nodes[].bodyText` nulled, plus an `errors`
   array. The source raised rather than loading the holes — D7's guard doing its
   job. Comment volume there was ordinary (worst single issue: 77), so the cause
   is nodes-per-query (50 issues × 30 comments × nested authors), not comment
   count. `COMMENTS_INLINE` 30 → **5**, with the remainder fetched per item.

8. **The fan-out was never wired.** `DETAIL_QUERY` existed and was tested as
   *text*, but no code called it: the source silently assumed the inline window
   was always enough. Fixed, and `skip` added because the detail query starts at
   comment 0 — without it the child table gets duplicates rather than an error.

9. **Serial fan-out made the load take ~21 hours.** One request per item, each
   throttled: an issues page took **285 s**. Batching by GraphQL **alias** (20
   items per request) measured **7 real issues in 1.7 s at cost 1**; live
   throughput went from 285 s/page to ~9–14 s/page.

10. **The progress wrapper broke twice, both times at runtime only.** `run.py`'s
    `StreamingClient` enumerated the client's methods by hand, so
    `detail_comments` and then `batched_comments` each ended a full load with
    `AttributeError`. It now delegates through `__getattr__`, and a test reads
    `run.py` and requires that generic delegation.

### 2026-11-28 — the redundant schema grant, removed

- `GRANT USAGE ON SCHEMA github_raw.github_graphql TO ROLE data_engineer` was run
  by hand against the live account. It was **not needed**: `data_engineer`
  created that schema, so it owns it, and an owner already has implicit `USAGE`.
  `verify_live.py` flagged it immediately (`USAGE SCHEMA` appeared twice,
  `13/14`), which is the check doing its job.
- The grant was **reverted** (`REVOKE … FROM ROLE data_engineer`; the grantor was
  `DATA_ENGINEER` itself, so no admin was required), and the load was re-run
  **after** the revoke: `state: loaded`. Ownership alone is sufficient for both DDL
  and DML — now demonstrated, not assumed.
- `verify_live.py` is **14/14** again, with the grant set back to Ticket 005's
  four privileges (`CREATE SCHEMA`, `USAGE` on database/schema/warehouse) and
  **0 foreign ownership**. Do not re-add the schema grant; if a future failure
  suggests one is missing, check ownership first (`SHOW GRANTS TO ROLE
  data_engineer` should show `OWNERSHIP … GITHUB_RAW.GITHUB_GRAPHQL`).
