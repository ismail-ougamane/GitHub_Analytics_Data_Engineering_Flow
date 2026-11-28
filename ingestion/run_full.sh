#!/usr/bin/env bash
# Launch the full-history load in the background and log it to a file.
#
# The run takes ~25-30 minutes (30 searches/minute, ~720 pages). It is launched
# detached so the load survives the terminal, and its progress is readable with:
#   tail -f /tmp/full_run.log
set -u
cd "$(dirname "$0")/.." || exit 1
: "${SNOWFLAKE_ACCOUNT:?set SNOWFLAKE_ACCOUNT}"
: "${GITHUB_TOKEN:?set GITHUB_TOKEN (e.g. GITHUB_TOKEN=\$(gh auth token))}"

nohup uv run python ingestion/run.py \
  --pipeline ticket006_full \
  --state-section full \
  > /tmp/full_run.log 2>&1 &

echo "launched pid $! -> /tmp/full_run.log"
