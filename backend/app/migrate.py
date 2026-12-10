"""Schema migrations at startup, via Alembic.

Until this module, the schema was ``create_all`` plus an ``ALTER TABLE ... ADD
COLUMN IF NOT EXISTS`` pass. That can add a column but never rename, drop,
retype, backfill or index one, and the columns it did add got a lossy type
mapping (``LargeBinary`` became ``TEXT``) with no ``NOT NULL`` or index.

Startup now does, under one cross-instance advisory lock:

1. **Legacy database** (has ``workers`` but no ``alembic_version``, i.e. prod
   before this change): run the old create-and-add-columns pass one last time
   so every baseline table and column exists, then ``stamp`` it at the
   baseline revision without running it.
2. ``alembic upgrade head``: on a fresh database this builds the schema from
   the baseline; on a stamped one it applies whatever came after it.
3. Compare the live schema with the models and log each difference as a
   warning. A database the legacy pass built can differ from the baseline in
   type, nullability or indexes; this surfaces it in the logs (and the drift
   is fixed by writing a migration) instead of startup failing on it.
"""
from __future__ import annotations

import logging
from pathlib import Path

# Alembic logs a line per autogenerate plugin (at import, hence before the alembic
# imports below) and per SERIAL column on every comparison: ~20 lines of noise
# each startup. alembic.runtime.migration stays at INFO: it reports each revision.
for _noisy in ("alembic.runtime.plugins", "alembic.ddl.postgresql"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Boolean, DateTime, Integer, String, Text, inspect, text
from sqlalchemy.engine import Connection, Engine

from .database import Base
from .sync.leader import LOCK_NAMESPACE, lock_key

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
BASELINE_REVISION = "0001"
_MIGRATE_LOCK = {"ns": LOCK_NAMESPACE, "key": lock_key("schema-migrate")}


def _alembic_config(conn: Connection) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["connection"] = conn
    return cfg


def _legacy_ddl_type(col_type) -> str:
    # The old init_db mapping, kept only for the one-time legacy catch-up.
    if isinstance(col_type, String) and col_type.length:
        return f"VARCHAR({col_type.length})"
    if isinstance(col_type, (String, Text)):
        return "TEXT"
    if isinstance(col_type, Integer):
        return "INTEGER"
    if isinstance(col_type, Boolean):
        return "BOOLEAN"
    if isinstance(col_type, DateTime):
        return "TIMESTAMP"
    return "TEXT"


def _legacy_catch_up(conn: Connection) -> None:
    """The pre-Alembic init_db, run once so a legacy DB has every baseline column."""
    Base.metadata.create_all(bind=conn)
    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        existing = {col["name"] for col in inspector.get_columns(table.name)}
        for col in table.columns:
            if col.name not in existing:
                ddl = _legacy_ddl_type(col.type)
                log.info("Legacy catch-up: adding missing column %s.%s %s", table.name, col.name, ddl)
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}'))


def schema_drift(conn: Connection) -> list:
    """Differences between the live schema and the models, as Alembic sees them."""
    from . import models  # noqa: F401  (an empty Base.metadata would report every table as extra)

    ctx = MigrationContext.configure(conn, opts={"compare_type": True})
    return compare_metadata(ctx, Base.metadata)


def run_migrations(conn: Connection) -> None:
    from . import models  # noqa: F401  (registers every table on Base.metadata)

    cfg = _alembic_config(conn)
    inspector = inspect(conn)
    if not inspector.has_table("alembic_version") and inspector.has_table("workers"):
        log.info("Pre-Alembic database: catching up columns, then stamping baseline %s", BASELINE_REVISION)
        _legacy_catch_up(conn)
        command.stamp(cfg, BASELINE_REVISION)
    command.upgrade(cfg, "head")
    conn.commit()

    drift = schema_drift(conn)
    for diff in drift:
        log.warning("Schema drift (live DB vs models): %s", diff)
    if drift:
        log.warning("%d schema difference(s) from the models; fix with a migration", len(drift))


def migrate(engine: Engine) -> None:
    """Bring ``engine``'s database to the latest revision, one instance at a time."""
    with engine.connect() as conn:
        is_pg = engine.dialect.name == "postgresql"
        if is_pg:
            # Blocking, not try: an instance starting while another migrates must
            # wait for the schema, not serve against a half-migrated one.
            conn.execute(text("SELECT pg_advisory_lock(:ns, :key)"), _MIGRATE_LOCK)
            conn.commit()
        try:
            run_migrations(conn)
        finally:
            if is_pg:
                conn.rollback()
                conn.execute(text("SELECT pg_advisory_unlock(:ns, :key)"), _MIGRATE_LOCK)
                conn.commit()
