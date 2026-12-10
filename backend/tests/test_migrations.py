"""Startup migrations: fresh DBs, pre-Alembic (prod) DBs, and models-vs-migrations.

The guard that matters most is ``test_migrations_match_models``: a model change
merged without a migration fails here, in CI, instead of reaching prod -- where
upgrade would succeed and the new column would simply not exist.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from app import models
from app.database import Base
from app.migrate import BASELINE_REVISION, MIGRATIONS_DIR, _alembic_config, migrate, schema_drift
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return create_engine(f"sqlite:///{tmp_path / 'hangar.db'}")


def _head() -> str:
    with create_engine("sqlite://").connect() as conn:
        return ScriptDirectory.from_config(_alembic_config(conn)).get_current_head()


def _revision(engine: Engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_fresh_database_is_built_to_head(engine: Engine) -> None:
    migrate(engine)
    assert _revision(engine) == _head()
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())


def test_migrations_match_models(engine: Engine) -> None:
    migrate(engine)
    with engine.connect() as conn:
        drift = schema_drift(conn)
    assert drift == [], (
        "models.py and migrations/ disagree. Add a migration from backend/:\n"
        "  alembic revision --autogenerate -m '<what changed>'\n"
        f"differences: {drift}"
    )


def test_migrate_is_idempotent(engine: Engine) -> None:
    migrate(engine)
    migrate(engine)
    assert _revision(engine) == _head()


def test_pre_alembic_database_is_caught_up_and_stamped(engine: Engine) -> None:
    """Prod before this change: tables from create_all, a column the legacy pass never added."""
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(models.Worker(hostname="macmini-m4-80.test.releng.mdc1.mozilla.com"))
        session.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE workers DROP COLUMN dashboard_notes"))
    assert "alembic_version" not in inspect(engine).get_table_names()

    migrate(engine)

    assert _revision(engine) == _head()
    assert "dashboard_notes" in {c["name"] for c in inspect(engine).get_columns("workers")}
    with engine.connect() as conn:
        # Stamped, not rebuilt: existing rows survive.
        assert conn.execute(text("SELECT count(*) FROM workers")).scalar_one() == 1


def test_baseline_is_the_root_revision() -> None:
    with create_engine("sqlite://").connect() as conn:
        script = ScriptDirectory.from_config(_alembic_config(conn))
    assert [r.revision for r in script.walk_revisions()][-1] == BASELINE_REVISION
    assert MIGRATIONS_DIR.is_dir()
