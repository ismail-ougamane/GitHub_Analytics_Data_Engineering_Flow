"""Step 1 of ticket 006: the package skeleton and its dependency.

These tests exist to make the *first* page of code trustable before any GraphQL
is written: the package imports, it lives where D2 says it lives, and the `dlt`
version it was built against is pinned rather than "whatever was installed".

The RED proof for this file is trivial and deliberate: before `dlt` is added to
`pyproject.toml`, `import dlt` raises ModuleNotFoundError and
`test_dlt_is_installed_and_new_enough` fails.
"""

from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_the_package_is_importable() -> None:
    import github_graphql

    assert github_graphql.__version__ == "0.1.0"


def test_the_package_sits_in_ingestion_not_src() -> None:
    """D2: `ingestion/` next to `snowflake/`; never `dlt/` (name clash)."""
    import github_graphql

    package_dir = pathlib.Path(github_graphql.__file__).resolve().parent
    assert package_dir.parent.name == "ingestion"
    assert package_dir.parents[1] == REPO_ROOT
    assert not (REPO_ROOT / "dlt").exists(), "a top-level dlt/ would shadow the package"


def test_dlt_is_installed_and_new_enough() -> None:
    # Imported plainly, not via importorskip: a missing `dlt` is a real failure
    # of this ticket's contract (the dependency is declared in pyproject.toml).
    import dlt

    parts = re.match(r"(\d+)\.(\d+)", dlt.__version__)
    assert parts, f"unparseable dlt version: {dlt.__version__}"
    major, minor = (int(g) for g in parts.groups())
    assert (major, minor) >= (1, 0), (
        f"ticket 006 requires dlt>=1.0, got {dlt.__version__}"
    )


def test_dlt_is_pinned_in_pyproject() -> None:
    """The dependency must be declared, not just present in the venv."""
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    deps = re.search(r"^dependencies = \[(.*?)\]", text, flags=re.MULTILINE | re.DOTALL)
    assert deps, "no [project].dependencies block"
    assert '"dlt' in deps.group(1), deps.group(1)


def test_the_fixtures_directory_exists_for_step_two() -> None:
    """Step 2 captures real pages; the layout is created now, empty."""
    fixtures = REPO_ROOT / "ingestion" / "tests" / "fixtures"
    assert fixtures.is_dir()
