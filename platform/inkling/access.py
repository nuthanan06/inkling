"""Giving an analyst read access to one app's events. See sql/analyst_access.sql."""

from __future__ import annotations

import re
from importlib.resources import files

import asyncpg

_SQL = files("inkling").joinpath("sql/analyst_access.sql").read_text()

# The collector's app names: lowercase letters, digits, - and _.
APP_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# Role names go into statements as identifiers, so only plain ones are allowed.
ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")


async def setup_analyst(conn: asyncpg.Connection, *, app: str, role: str) -> None:
    """Make (or update) `role`, a login role that can read only `app`'s events.

    Run as a user that owns the events table and may create roles. The role gets no password, which
    is enough on a database that trusts local connections; elsewhere, set one with ALTER ROLE.

    Raises ValueError, changing nothing, if `role` exists but wasn't set up here as an analyst.
    """
    if not APP_NAME.fullmatch(app):
        raise ValueError("app must be lowercase letters, digits, - or _")
    if not ROLE_NAME.fullmatch(role):
        raise ValueError("role must be lowercase letters, digits or _, and not start with a digit")
    async with conn.transaction():
        await conn.execute(_SQL)
        exists = await conn.fetchval("SELECT true FROM pg_roles WHERE rolname = $1", role)
        if not exists:
            await conn.execute(f'CREATE ROLE "{role}" LOGIN NOINHERIT')
        elif not await conn.fetchval("SELECT true FROM analyst_access WHERE role = $1", role):
            # Someone else's role, such as the collector's: the settings below would stop its writes.
            raise ValueError(
                f"{role} already exists and isn't an analyst role in this database, so it was left alone. "
                "Pick a new name."
            )
        # Defaults for any session the role opens; the analyst's tool also sets both itself.
        await conn.execute(f'ALTER ROLE "{role}" SET default_transaction_read_only = on')
        await conn.execute(f"ALTER ROLE \"{role}\" SET statement_timeout = '5s'")
        await conn.execute(
            "INSERT INTO analyst_access (role, app) VALUES ($1, $2) "
            "ON CONFLICT (role) DO UPDATE SET app = excluded.app",
            role,
            app,
        )
        await conn.execute(f'GRANT SELECT ON analyst_events TO "{role}"')
