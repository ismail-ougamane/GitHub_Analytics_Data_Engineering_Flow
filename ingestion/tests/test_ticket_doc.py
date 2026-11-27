"""Contract test for the ticket 006 document (Step 0, no code yet).

Why a test for a markdown file: the ticket doc is the artefact the rest of the
plan is reviewed against. If an acceptance criterion, a decision or the index
row disappears, every later step inherits the gap silently. Each assertion here
fails for a specific reason, which is the property a screenshot cannot have.

This module deliberately imports nothing from the (not yet written) `ingestion`
package, so it stays green while the source is built next to it.
"""

from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DOC = REPO_ROOT / "docs" / "tickets" / "TICKET-006-github-graphql-dlt-source.md"
INDEX = REPO_ROOT / "docs" / "tickets" / "README.md"


def test_the_ticket_document_exists() -> None:
    assert DOC.is_file(), f"missing ticket document: {DOC}"


def test_every_acceptance_criterion_is_present() -> None:
    text = DOC.read_text(encoding="utf-8")
    ids = re.findall(r"^\| (AC-\d+) \|", text, flags=re.MULTILINE)
    assert ids == ["AC-1", "AC-2", "AC-3", "AC-4", "AC-5"], ids

    # The ticket's own wording must be traceable, not paraphrased away.
    for fragment in (
        "comments, reactions, labels and assignees",
        "reviews, merge fields and code-change sizes",
        "_dlt_parent_id",
    ):
        assert fragment in text, fragment


def test_every_acceptance_criterion_names_a_test_file() -> None:
    """An AC without a verifiable proof is an opinion."""
    text = DOC.read_text(encoding="utf-8")
    for line in text.splitlines():
        if re.match(r"^\| AC-\d+ \|", line):
            assert "ingestion/tests/" in line, line


def test_the_decisions_are_numbered_without_gaps() -> None:
    text = DOC.read_text(encoding="utf-8")
    numbers = [int(n) for n in re.findall(r"^### D(\d+) — ", text, flags=re.MULTILINE)]
    assert numbers == list(range(1, len(numbers) + 1)), numbers
    assert numbers, "no decisions recorded"


def test_the_decisions_that_came_out_of_the_challenge_are_recorded() -> None:
    """Each of these was an open question; the answer must be in the document."""
    text = DOC.read_text(encoding="utf-8")
    for marker in (
        "one `search` resource",
        "incremental",
        "rateLimit.cost",
        "30 search requests/minute",
        "_dlt_parent_id",
        "github_raw",
        "GITHUB_TOKEN",
        "apache/airflow",
        "No new Snowflake object",
    ):
        assert marker in text, marker


def test_the_repository_correction_is_documented() -> None:
    """`airflow-apache/airflow` does not exist — the doc must say so."""
    text = DOC.read_text(encoding="utf-8")
    correction = text.split("## Repository correction", 1)
    assert len(correction) == 2, "the repository correction section is missing"
    assert "airflow-apache/airflow" in correction[1]
    assert "apache/airflow" in correction[1]
    assert "NOT_FOUND" in correction[1]


def test_the_out_of_scope_list_is_explicit() -> None:
    """Reviewers must not have to infer what was left out."""
    text = DOC.read_text(encoding="utf-8")
    assert "**Explicitly out**" in text
    for item in ("statusCheckRollup", "milestones", "delete-marking"):
        assert item in text, item


def test_the_index_links_to_the_ticket() -> None:
    index = INDEX.read_text(encoding="utf-8")
    assert "(TICKET-006-github-graphql-dlt-source.md)" in index
    assert DOC.name in index
    assert index.endswith("\n"), "the index must keep its trailing newline"


def test_the_changelog_starts_with_step_zero() -> None:
    text = DOC.read_text(encoding="utf-8")
    changelog = text.split("## Changelog", 1)
    assert len(changelog) == 2, "the changelog section is missing"
    assert "Step 0" in changelog[1]
    assert re.search(r"^### \d{4}-\d{2}-\d{2}$", changelog[1], flags=re.MULTILINE)
