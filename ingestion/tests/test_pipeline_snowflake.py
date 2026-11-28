"""Step 4 of ticket 006: the Snowflake destination (D8), tested offline.

These tests never connect: they pin *configuration* — the identity, the dataset,
the key path and the refusal to invent a credential. The live proof is
`verify_live.py`, which is a separate, explicit step because it costs points and
writes to the account.
"""

from __future__ import annotations

import os
import pathlib

import pytest
from github_graphql import snowflake

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_the_dataset_is_one_data_engineer_owns() -> None:
    """Ticket 005 grants USAGE on github_raw.PUBLIC but not CREATE TABLE there.

    A live load into `PUBLIC` fails with "Insufficient privileges to operate on
    schema 'PUBLIC'" (verified 2026-11-28 against the real account). Ticket 005's
    design is that dlt creates its own schema as `data_engineer` and owns it, so
    the dataset is `github_graphql` — a schema, not a new database/role/user.
    """
    assert snowflake.DEFAULT_DATASET == "github_graphql"
    assert snowflake.DEFAULT_DATASET != "public"


def test_the_default_key_path_matches_ticket_005(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("SNOWFLAKE_PRIVATE_KEY_PATH", raising=False)
    assert str(snowflake.private_key_path()) == os.path.expanduser(
        "~/.snowflake/keys/github_raw/dlt_dev/rsa_key.p8"
    )


def test_the_key_path_comes_from_the_environment(tmp_path, monkeypatch) -> None:
    target = tmp_path / "k.p8"
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(target))
    assert snowflake.private_key_path() == target


def test_a_missing_key_is_a_hard_error(tmp_path, monkeypatch) -> None:
    """No silent fallback to a human identity: that would bypass Ticket 005."""
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(tmp_path / "absent.p8"))
    with pytest.raises(FileNotFoundError, match="never lives in the repository"):
        snowflake.snowflake_credentials()


def test_the_identity_is_the_service_user(tmp_path, monkeypatch) -> None:
    """Ticket 005: a JWT for the human login fails 390144; the key is bound to
    the service user's login name."""
    key = tmp_path / "k.p8"
    key.write_text("placeholder")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(key))
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "test-account")
    destination = snowflake.snowflake_credentials()
    config = destination.config_params["credentials"]
    # dlt's SnowflakeCredentials: `username` and `host` (the account locator —
    # dlt appends `.snowflakecomputing.com` itself).
    assert config["username"] == "dlt_dev", config
    assert config["host"] == "test-account", config
    assert config["role"] == "data_engineer", config
    assert config["database"] == "github_raw", config
    assert config["warehouse"] == "COMPUTE_WH", config
    assert config["private_key_path"] == str(key)


def test_no_credential_is_committed_to_the_repository() -> None:
    """D9, enforced: the ingestion package must not contain a key or a token.

    Test files are skipped because they *name* the markers (a scanner that flags
    its own pattern list is noise, not a finding); the shipped package is what
    must be clean. `ingestion/tests/fixtures/` is included on purpose: those are
    real API payloads and must never carry a token.
    """
    me = pathlib.Path(__file__).resolve()
    tests_dir = me.parent
    markers = ("BEGIN PRIVATE KEY", "ghp_", "gho_", "github_pat_")
    for path in (REPO_ROOT / "ingestion").rglob("*"):
        if not path.is_file() or path.resolve() == me:
            continue
        if path.suffix not in {".py", ".json", ".p8", ".pem", ".txt"}:
            continue
        if path.parent == tests_dir and path.name.startswith("test_"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in markers:
            assert marker not in text, f"{path} contains {marker}"


def test_the_account_comes_from_the_environment_when_set(monkeypatch) -> None:
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "XWBFFUE-XI04297")
    assert snowflake._account_from_snowflake_config() == "XWBFFUE-XI04297"


def test_the_account_falls_back_to_the_snowflake_cli_config(monkeypatch) -> None:
    """Ticket 005 already stores the account in ~/.snowflake/connections.toml."""
    monkeypatch.delenv("SNOWFLAKE_ACCOUNT", raising=False)
    config = pathlib.Path("~/.snowflake/connections.toml").expanduser()
    monkeypatch.setattr(snowflake, "Path", lambda p: config, raising=False)
    account = snowflake._account_from_snowflake_config()
    assert account and account != ""


def test_a_missing_account_is_a_hard_error(monkeypatch, tmp_path) -> None:
    """An empty account silently breaks the dlt session (`host` missing)."""
    monkeypatch.delenv("SNOWFLAKE_ACCOUNT", raising=False)
    monkeypatch.setattr(
        snowflake, "Path", lambda p: tmp_path / "absent.toml", raising=False
    )
    with pytest.raises(RuntimeError, match="never from the repo"):
        snowflake._account_from_snowflake_config()


def test_the_pipeline_targets_snowflake_with_the_owned_dataset(
    tmp_path, monkeypatch
) -> None:
    key = tmp_path / "k.p8"
    key.write_text("placeholder")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(key))
    monkeypatch.delenv("DLT_DATASET_NAME", raising=False)
    pipeline = snowflake.snowflake_pipeline(pipeline_name="ticket006_step4_config")
    assert pipeline.dataset_name == "github_graphql"
    assert pipeline.destination.destination_name == "snowflake", (
        "the destination_name is what proves no fallback to a local duckdb/filesystem"
    )
