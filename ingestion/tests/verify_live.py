"""Assert what actually landed in Snowflake (ticket 006, Step 4/5).

Same philosophy as `snowflake/tests/verify.py` from Ticket 005: every check
declares an expected outcome and the exit code is non-zero if any fails, so a
reviewer can re-run the proof instead of trusting a pasted result.

    uv run python ingestion/tests/verify_live.py

Reads the loader's key from SNOWFLAKE_PRIVATE_KEY_PATH (Ticket 005 default) and
never prints a secret.
"""

from __future__ import annotations

import os
import sys

DATASET = os.environ.get("DLT_DATASET_NAME", "github_graphql")
DATABASE = os.environ.get("SNOWFLAKE_DATABASE", "github_raw")
TABLES = (
    "issues",
    "issues__comments",
    "issues__labels",
    "issues__reactions",
    "pull_requests",
    "pull_requests__reviews",
)
RESULTS: list[tuple[bool, str, str]] = []


def record(ok: bool, name: str, detail: str = "") -> None:
    RESULTS.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def connect():
    import snowflake.connector
    from cryptography.hazmat.primitives import serialization

    path = os.path.expanduser(
        os.environ.get(
            "SNOWFLAKE_PRIVATE_KEY_PATH",
            "~/.snowflake/keys/github_raw/dlt_dev/rsa_key.p8",
        )
    )
    with open(path, "rb") as handle:
        key = serialization.load_pem_private_key(handle.read(), password=None)
    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user="dlt_dev",
        private_key=key,
        role="data_engineer",
        warehouse="COMPUTE_WH",
        database=DATABASE,
    )


def table(name: str) -> str:
    return f'{DATABASE}.{DATASET}."{name.upper()}"'


def main() -> int:
    con = connect()
    cur = con.cursor()
    cur.execute("SELECT CURRENT_USER(), CURRENT_ROLE(), CURRENT_DATABASE()")
    user, role, database = cur.fetchone()
    record(
        user == "DLT_DEV" and role == "DATA_ENGINEER" and database == "GITHUB_RAW",
        "the loader identity is dlt_dev / data_engineer / github_raw",
        f"{user} / {role} / {database}",
    )

    counts: dict[str, int] = {}
    for name in TABLES:
        try:
            cur.execute(f"SELECT COUNT(*) FROM {table(name)}")
            counts[name] = cur.fetchone()[0]
            record(
                counts[name] > 0,
                f"{name} exists and is not empty",
                f"{counts[name]} rows",
            )
        except Exception as exc:  # noqa: BLE001 - a missing table is a finding
            record(False, f"{name} exists", str(exc).splitlines()[0][:120])

    # AC-4, proven by a join in the warehouse, not by reading a file.
    for child, parent in (
        ("issues__reactions", "issues"),
        ("issues__comments", "issues"),
        ("issues__labels", "issues"),
        ("pull_requests__reviews", "pull_requests"),
    ):
        if child not in counts or parent not in counts:
            continue
        cur.execute(
            f"SELECT COUNT(*) FROM {table(child)} c LEFT JOIN {table(parent)} p "
            "ON c._dlt_parent_id = p._dlt_id WHERE p._dlt_id IS NULL"
        )
        orphans = cur.fetchone()[0]
        record(
            orphans == 0,
            f"{child}._dlt_parent_id resolves to {parent}",
            f"{orphans} orphans",
        )

    if "pull_requests" in counts:
        cur.execute(
            f"SELECT number, additions, deletions, changed_files, merged, merged_by_login "
            f"FROM {table('pull_requests')} LIMIT 1"
        )
        row = cur.fetchone()
        record(
            row is not None and all(isinstance(v, int) for v in row[1:4]),
            "AC-3: code-change sizes are integers on the PR row",
            f"#{row[0]} +{row[1]}/-{row[2]}/{row[3]} merged={row[4]} by={row[5]}",
        )

    # The ticket's "no new object" promise, checked against the role itself.
    # Ownership rows are expected: dlt creates its schema as data_engineer, so the
    # role owns what it made (that is Ticket 005's design, not a new privilege).
    # What must NOT appear is any additional privilege, or ownership of an object
    # the role did not create (PUBLIC, the database, the warehouse, another user).
    cur.execute("SHOW GRANTS TO ROLE data_engineer")
    # Columns: privilege, granted_on, name, granted_to, grantee_name, ...
    all_grants = [(row[1], row[2], row[3]) for row in cur.fetchall()]
    non_ownership = sorted((g[0], g[1]) for g in all_grants if g[0] != "OWNERSHIP")
    expected = [
        ("CREATE SCHEMA", "DATABASE"),
        ("USAGE", "DATABASE"),
        ("USAGE", "SCHEMA"),
        ("USAGE", "WAREHOUSE"),
    ]
    record(
        non_ownership == expected,
        "no privilege was added to data_engineer since Ticket 005",
        f"{non_ownership}",
    )
    foreign = [
        g
        for g in all_grants
        if g[0] == "OWNERSHIP" and "GITHUB_GRAPHQL" not in str(g[2]).upper()
    ]
    record(
        not foreign,
        "data_engineer only owns objects it created (no PUBLIC, no database)",
        f"{len(all_grants)} grants, {len(foreign)} foreign ownership: {foreign[:3]}",
    )

    con.close()
    failed = [name for ok, name, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
