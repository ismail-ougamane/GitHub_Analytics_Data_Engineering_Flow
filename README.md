# GitHub Analytics Data Engineering Flow

From GitHub's GraphQL API to charts, in one auditable pipeline:
**GitHub GraphQL API → dlt → Snowflake → dbt → dbt charts**, orchestrated
end-to-end by **Airflow 3.3 on Astro**.

The architecture in three pictures — what runs where, how one run flows, and
what lives in the warehouse:

### 1 · Infrastructure — what runs where

![Infrastructure: local machine with the Astro CLI and Airflow containers in Docker, the GitHub repo with its protected main branch, and the Snowflake account](docs/architecture/infra.svg)

### 2 · Orchestration & dbt flow — one run of the DAG

![One run of the DAG: Airflow tasks (extract, dbt run, dbt test, publish) mapped to the Snowflake layers they produce](docs/architecture/pipeline-flow.svg)

Airflow triggers the stages in order — each stage is a task in the DAG:

| # | Task | What it does |
|---|------|--------------|
| 1 | `extract_github` | dlt pulls new/changed records from the GitHub GraphQL API, cursor by cursor |
| 2 | `dbt run — staging` | dbt models transform RAW → STAGING (typed, deduped) |
| 3 | `dbt test — staging` | not_null / unique / relationships tests must pass before marts build |
| 4 | `dbt run — marts` | dbt models build `fct_*` / `dim_*` star-schema tables |
| 5 | `dbt test — marts` | mart-level tests + source freshness |
| 6 | `publish` | refresh dbt charts, notify on failure |

### 3 · Snowflake — schemas, roles, compute

![Snowflake internals: RAW, STAGING and MARTS schemas, role-based access, compute warehouses](docs/architecture/snowflake.svg)

## Modelling with dbt

The warehouse is layered — RAW only ever receives data, dbt turns it into
models, and the charts query marts only:

![dbt lineage: RAW sources → STAGING models → MARTS → dbt charts](docs/architecture/dbt-lineage.svg)

The authoritative lineage is what dbt generates itself — `dbt docs generate &&
dbt docs serve` renders the same DAG straight from the project; the chart above
is its committed snapshot, so it renders for anyone reading the README.

## Why these choices

| Choice | Why | Alternatives rejected |
|--------|-----|----------------------|
| GitHub **GraphQL** API | One query traverses repo → PR → reviews → commits (REST is N+1, hundreds of calls per repo); point budget (5 000 pts/h) is predictable; cursor pagination + `updatedAt` filters make the pull incremental. | REST v3 (chatty), webhooks-only (no backfill, needs a listener). |
| **dlt** for ingestion | Declarative Python source: cursor pagination, incremental state, nested-JSON normalisation, schema inference + contracts, `merge`/`append` writers for Snowflake; runs in-process in the Airflow worker — nothing extra to deploy. | Hand-rolled `requests` + connector (re-implements pagination, state, upserts); Airbyte/Fivetran (heavy SaaS, per-row cost, less control); Singer taps (extra glue). |
| **Snowflake**, ELT not ETL | Land RAW as immutable `VARIANT` so every model is re-derivable — and auditable/replayable — **without hitting the API again** (the scarce resource). Zero-ops scaling, native JSON, per-second credit billing, mature dbt adapter. RAW/STAGING/MARTS schemas give least privilege (charts can only read MARTS) and cost control. | Postgres / DuckDB (no managed scale-out, weak VARIANT story at this volume); BigQuery (fine, but no hands-on muscle in the team). |
| **dbt** for transforms | SQL transformations are versioned in git with tests (`unique`, `not_null`, `relationships`, `freshness`), lineage docs, incremental models, per-target environments; KPI definitions live once in the mart layer instead of being copy-pasted per chart. | Python transforms (harder for analysts to review); Snowflake stored procs (no tests, no lineage). |
| **Charts in dbt**, not a separate BI tool | The presentation layer queries MARTS only, and the dbt lineage DAG is the one map everybody reads — definitions, lineage and tests in a single git-versioned project, so a chart can never drift from the model it claims to show; no second tool/licence/credential to maintain. Trade-off: less self-serve interactivity and no scheduled subscriptions — if stakeholders need ad-hoc exploration later, the marts are tool-ready for Metabase/Looker Studio without touching dlt or dbt. | A dedicated BI tool now (extra infra + licence before there is anything to show). |
| **Airflow on Astro** | One orchestrator for extract → transform → test → publish, with retries, alerting, backfills and a per-task UI; Astro gives local/prod parity (same runtime image in Docker via `astro dev start`) without operating a scheduler cluster; Python-first means dlt and dbt share one dependency graph. | cron + shell (no retries/UI/lineage); Snowflake tasks (SQL-only, awkward for a Python extractor); Dagster/Prefect (viable, but Airflow is the stack the team must know). |

## What exists today

| Layer | Status |
|-------|--------|
| Repo workflow + protected `main` | ✅ live |
| Airflow on Astro (orchestration) | ✅ live — `orchestration/` (ticket-003, in review) |
| dlt ingestion | ⏳ next ticket |
| dbt models | ⏳ planned |
| dbt charts | ⏳ planned |

The diagrams above are the **target** architecture — they describe where this
project is going, not only where it is. The "What exists today" table is the
source of truth for current state.

## Repository map

| Path | What lives there |
|------|------------------|
| `orchestration/` | Astro project: Airflow DAGs, Dockerfile, DAG-integrity tests (arriving with ticket-003) |
| `src/` | Python packages — the dlt ingestion source and shared pipeline code |
| `tests/` | `tests/unit` for logic, `tests/live` for acceptance criteria proven against real services |
| `docs/architecture/` | Excalidraw sources + rendered SVGs embedded in this README |
| `docs/tickets/` | One doc per ticket: plan + dated changelog, indexed below |

## Editing the diagrams

- The `.excalidraw` files are the **canonical** sources — open them on
  [excalidraw.com](https://excalidraw.com) or with the VS Code Excalidraw
  extension to edit.
- Re-export after editing (Menu → *Export image* → SVG, no background), save it
  next to the source, and commit **both** files. Details and the automated
  export path used by this ticket are in
  [docs/architecture/README.md](docs/architecture/README.md).

## How we work

- `main` is protected: changes land via pull request with **≥ 1 approval**,
  enforced by a GitHub
  [ruleset](https://github.com/ismail-ougamane/GitHub_Analytics_Data_Engineering_Flow/rules/26561116)
  plus classic branch protection — no custom code needed.
- Every ticket ships a `docs/tickets/TICKET-XXX-*.md` file containing its
  **plan** and a dated **changelog**.
- No secrets, ever: GitHub secret scanning and push protection are active.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the review workflow, and
[docs/tickets/README.md](docs/tickets/README.md) for the ticket index.

## Run Airflow locally

The orchestration layer lives in [`orchestration/`](orchestration/) as an
[Astro](https://www.astronomer.io/docs/astro/cli/overview) project — Astro
Runtime 3.3-12, i.e. Apache Airflow 3.3 (Python 3.14) in Docker.

**One-time setup** (see the [Astro install docs](https://www.astronomer.io/docs/astro/cli/install-cli)):

```bash
brew tap astronomer/tap && brew install astronomer/tap/astro --without-podman
open -a Docker   # Docker Desktop must be running
```

**Everyday loop** — all `astro` commands run from the project directory:

```bash
cd orchestration
astro dev start                    # build + start local Airflow (4 containers)
astro dev pytest tests/dags -a "-v"  # DAG integrity tests (DagBag)
astro dev stop                     # stop when done (astro dev kill = hard reset)
```

- **Airflow UI:** <http://localhost:8080> (Astro's project-scoped proxy also
  serves it at <http://orchestration.localhost:6563>).
- **Dags:** `orchestration/dags/` — currently the `example_astronauts` example
  DAG (`dags/exampledag.py`).
- **Tests:** `orchestration/tests/dags/` — DagBag-based checks: no import
  errors, every DAG has tags and retries.
- **Local-only files:** `.astro/standalone|worktrees|*.local.*` (project local
  state) and `.env` (environment variables) are gitignored; `.astro/config.yaml`
  (project name) **is** committed — Astro uses it to detect the project.
  `airflow_settings.yaml` holds local connections/variables — placeholders
  only, **never put secrets there**.

## Provision Snowflake for raw data

The raw layer lives in [`snowflake/`](snowflake/) — see
[TICKET-005](docs/tickets/TICKET-005-snowflake-raw-provisioning.md).

**Objects:** warehouse `COMPUTE_WH` (XSMALL, auto-suspend 60 s), database
`github_raw` (owned by `SYSADMIN`), role `data_engineer`, service user
`dlt_dev` (key-pair only, `TYPE = SERVICE`, so password auth is impossible).

**One-time key pair — outside the repo, never printed:**

```bash
./snowflake/keys/generate_keypair.sh
# -> ~/.snowflake/keys/github_raw/dlt_dev/{rsa_key.p8,rsa_key.pub,rsa_key.pub.b64}
#    (700 dir, 600 files; the script refuses to write inside the repository)
```

**Run the setup (idempotent — safe to re-run):**

```bash
uv sync                                                  # connector + pytest from pyproject.toml

# login: SNOWFLAKE_ACCOUNT is optional if your connection is marked default
snow connection set-default <connection-name>
snow connection test                                     # proves the login works

# 1. dry run: split + parameter render, no login, no DDL
uv run python snowflake/run_sql.py --dry-run             # 21 executable statements

# 2. offline contract tests (no Snowflake at all: no OR REPLACE, no FUTURE grants,
#    exact grant set, key never clobbers an existing one)
uv run pytest snowflake/tests -q

# 3. the real run, twice — the 2nd pass is the idempotency proof
uv run python snowflake/run_sql.py
uv run python snowflake/run_sql.py

# 4. assertions: AC-1/2/3, grant review incl. PUBLIC, JSON snapshot to diff
uv run python snowflake/tests/verify.py admin
uv run python snowflake/tests/verify.py dlt              # positive + negative as dlt_dev
```

`verify.py` asserts outcomes (including the expected error code for every
negative test) and exits non-zero on any violation. Rules this ticket keeps:
`CREATE OR REPLACE` is never used, the private key never leaves
`~/.snowflake/`, and the loader gets no `FUTURE` grants.

## Load GitHub issues and pull requests

The GitHub GraphQL source lives in [`ingestion/`](ingestion/) — see
[TICKET-006](docs/tickets/TICKET-006-github-graphql-dlt-source.md).

**What lands** in `github_raw.github_graphql` (owner `data_engineer`, created by
dlt on first load):

| Table | Rows per item | Notes |
|---|---|---|
| `issues` | 1 | every issue **and** every pull request |
| `issues__comments`, `issues__reactions`, `issues__labels`, `issues__assignees` | n | child tables, linked by `_dlt_parent_id` |
| `pull_requests` | 1 | merge fields and `additions`/`deletions`/`changed_files` |
| `pull_requests__reviews` | n | child table of the PR row |

Each parent also carries `<child>_total_count`, so a truncated list (reactions
are capped at 100) is visible in the data instead of silently short.

**Why two queries and not `search`:** GitHub's `search` API stops at **1 000
reachable results** while reporting 71 822, so a "full history" through it is
impossible and the gap is invisible. The source pages the
`repository.issues` (15 559) and `repository.pullRequests` (56 349) connections
instead — measured, not assumed.

**Run it:**

```bash
# token from the environment only — never written to disk
export GITHUB_TOKEN=$(gh auth token)
export SNOWFLAKE_ACCOUNT=...            # or rely on ~/.snowflake/connections.toml

# bounded smoke run: 2 pages per connection, ~1 minute
uv run python ingestion/run.py --max-pages 2 --pipeline smoke

# full history, detached, logs to /tmp/full_run.log
./ingestion/run_full.sh
```

The load is **resumable**: dlt keeps its cursor in the destination, so an
interrupted run continues where it stopped (`--state-section` isolates cursors).
At the measured ~35 s/page a full history takes several hours; that is the
GitHub API's 30-searches/minute limit, not the loader.

**Prove it:**

```bash
uv run pytest ingestion/tests snowflake/tests -q   # 109 offline tests
uv run python ingestion/tests/verify_live.py       # 14 checks against Snowflake
```

`verify_live.py` asserts the loader identity, every table's row count, four
`_dlt_parent_id` joins **in the warehouse**, and that `data_engineer`'s grant
set is still exactly Ticket 005's four privileges.



**One phase = one feature branch = one pull request.** Each ticket gets its own
branch off `main` — `feat/ticket-XXX-slug` (or `fix`/`chore`/`docs`/`test`) —
and exactly one pull request.

**Pull requests start as drafts.** Open with `gh pr create --fill --draft`, flip
to ready with `gh pr ready`, and merge only after review (≥ 1 approval, enforced
by the ruleset). Squash-merge, then delete the branch.

**The 7-step loop:**

1. **Goal** — pick the ticket, write its acceptance criteria.
2. **Branch** — `git checkout -b feat/ticket-XXX-slug`
3. **Build** — smallest change that meets the criteria.
4. **Test** — prove the criteria, record the result.
5. **Document** — add a changelog entry to the ticket doc.
6. **PR** — open a draft PR, then mark it ready.
7. **Share** — request review, get 1 approval, squash-merge, delete branch.
