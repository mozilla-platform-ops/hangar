"""SQLAlchemy database setup."""
from __future__ import annotations

import logging
from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


# SQLAlchemy 2.1 maps a bare postgresql:// URL to psycopg 3; we ship psycopg2,
# and the prod URL lives in Secret Manager, so pin the driver here.
_url = make_url(settings.database_url)
if _url.drivername == "postgresql":
    _url = _url.set(drivername="postgresql+psycopg2")

engine = create_engine(
    _url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Migrate the database to the latest schema (Alembic; see app/migrate.py)."""
    from .migrate import migrate

    migrate(engine)
