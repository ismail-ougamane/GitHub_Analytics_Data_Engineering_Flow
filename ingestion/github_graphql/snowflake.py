"""The Snowflake destination for the raw layer (D8).

Ticket 005 provisioned exactly the identity this file uses: user `dlt_dev`
(`TYPE = SERVICE`, key-pair only), role `data_engineer`, warehouse `COMPUTE_WH`,
database `github_raw`, `DEFAULT_NAMESPACE = github_raw.public`. Nothing new is
created here, and no credential is read from the repository (D9): the private key
path comes from `SNOWFLAKE_PRIVATE_KEY_PATH` with the Ticket 005 default.

Two details learned from the live account and encoded here:

- **`user="dlt_dev"`, not the human's login name.** Ticket 005 recorded that a JWT
  for a human user fails with `390144 JWT token is invalid`; the service user's
  login name is the one the key is registered for.
- **`dataset_name` defaults to `PUBLIC`.** `dlt_dev` has `USAGE` on
  `github_raw.PUBLIC` only, so a load into any other schema would need a new
  grant — i.e. a new object, which this ticket forbids.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_PRIVATE_KEY_PATH = "~/.snowflake/keys/github_raw/dlt_dev/rsa_key.p8"
#: The schema dlt writes into. It must be one `data_engineer` *owns*.
#:
#: Ticket 005 granted `USAGE` on `github_raw.PUBLIC` but not `CREATE TABLE` there,
#: deliberately. A live load into `PUBLIC` therefore fails with
#: `Insufficient privileges to operate on schema 'PUBLIC'` (verified). The design
#: in 005 is that dlt creates its own schema as `data_engineer` and owns it — so
#: the dataset is `github_raw.github_graphql`, not `PUBLIC`. That is not a new
#: *object class* (no new database/role/user/warehouse) and needs no extra grant.
DEFAULT_DATASET = "github_graphql"


def private_key_path() -> Path:
    """Where the loader's key lives — outside the repo, always."""
    return Path(
        os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH", DEFAULT_PRIVATE_KEY_PATH)
    ).expanduser()


def _account_from_snowflake_config() -> str:
    """The account identifier, from `~/.snowflake/connections.toml` if unset.

    Ticket 005 already stores the connection there (the `github_raw` profile uses
    the same key pair). Reading it means the account is not duplicated into the
    repo or into a second env var — and dlt needs an account/host to build a
    session, so an empty string is not an option.
    """
    explicit = os.environ.get("SNOWFLAKE_ACCOUNT")
    if explicit:
        return explicit
    config = Path("~/.snowflake/connections.toml").expanduser()
    if not config.is_file():
        raise RuntimeError(
            "no SNOWFLAKE_ACCOUNT and no ~/.snowflake/connections.toml; "
            "ticket 006 reads the account from one of those, never from the repo"
        )
    import tomllib

    data = tomllib.loads(config.read_text(encoding="utf-8"))
    for profile in ("github_raw", "bootstrap"):
        if isinstance(data.get(profile), dict) and data[profile].get("account"):
            return str(data[profile]["account"])
    raise RuntimeError(
        "no account found in ~/.snowflake/connections.toml (expected a "
        "`github_raw` or `bootstrap` profile)"
    )


def account_host(account: str) -> str:
    """The value dlt's `host` field expects: the **account locator**, not a hostname.

    Learned the hard way twice: (1) `user=` is not a dlt field (it is
    `username`), and (2) `host=` must not be a fully-qualified hostname, because
    dlt appends `.snowflakecomputing.com` itself — passing
    `acct.snowflakecomputing.com` produced a request to
    `acct.snowflakecomputing.com.snowflakecomputing.com` and a certificate error.
    So the CLI's locator (`XWBFFUE-XI04297`) is passed through unchanged, and a
    value that is already a hostname is reduced to its locator.
    """
    suffix = ".snowflakecomputing.com"
    if account.endswith(suffix):
        return account[: -len(suffix)]
    return account


def snowflake_credentials(user: str = "dlt_dev") -> object:
    """`dlt` credentials for the Ticket 005 service user.

    A missing key file is a hard error, not a fallback to some other identity:
    loading as a human admin would quietly bypass the least-privilege boundary
    that Ticket 005 exists to enforce.
    """
    import dlt

    key_path = private_key_path()
    if not key_path.is_file():
        raise FileNotFoundError(
            f"Snowflake private key not found at {key_path}. Run "
            "snowflake/keys/generate_keypair.sh (Ticket 005); the key never "
            "lives in the repository."
        )
    return dlt.destinations.snowflake(
        credentials={
            # dlt's SnowflakeCredentials uses `username`, not `user`. An unknown
            # key is silently ignored by the resolver, which is how a `user=` key
            # produced a confusing "missing host" error instead of a clear one.
            "username": user,
            # `host` is the account hostname (`<account>.snowflakecomputing.com`);
            # dlt derives it from `host`, not from an `account` key.
            "host": account_host(_account_from_snowflake_config()),
            "role": os.environ.get("SNOWFLAKE_ROLE", "data_engineer"),
            "warehouse": os.environ.get("SNOWFLAKE_WAREHOUSE", "COMPUTE_WH"),
            "database": os.environ.get("SNOWFLAKE_DATABASE", "github_raw"),
            "private_key_path": str(key_path),
        }
    )


def snowflake_pipeline(pipeline_name: str = "github_graphql") -> object:
    """The pipeline the loader uses: Snowflake, dataset `github_raw.public`."""
    import dlt

    return dlt.pipeline(
        pipeline_name=pipeline_name,
        destination=snowflake_credentials(),
        dataset_name=os.environ.get("DLT_DATASET_NAME", DEFAULT_DATASET),
    )
