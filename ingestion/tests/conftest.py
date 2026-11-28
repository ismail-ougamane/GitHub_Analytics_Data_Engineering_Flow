"""Test configuration for the ticket 006 ingestion tests.

`ingestion/` is a plain directory (not an installed package), so tests put it on
`sys.path` the same way `snowflake/tests/test_setup_sql.py` puts `snowflake/`
there: no `pip install -e`, no packaging change, and the imports a test sees are
exactly the imports a script in this repo would see.
"""

from __future__ import annotations

import pathlib
import sys

INGESTION_DIR = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = INGESTION_DIR.parent

for path in (INGESTION_DIR, REPO_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
