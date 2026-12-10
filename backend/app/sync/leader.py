"""Cross-instance coordination for the sync jobs, via Postgres advisory locks.

Cloud Run runs between ``min_instances`` (1) and ``max_instances`` (3) copies of
Hangar, and every copy starts its own APScheduler. Without coordination, a
scale-out runs each sync up to three times at once: the same rows upserted
concurrently and three times the Taskcluster / SimpleMDM / Sheets traffic, which
is the kind of volume that tripped the Cloud Armor rate limit before.

Two locks, for two different jobs:

* **Leadership** (:class:`LeaderLock`): one instance at a time holds a
  session-level advisory lock on a dedicated autocommit connection. Only the
  leader runs *scheduled* syncs. If the leader dies, its connection closes,
  Postgres releases the lock, and the next scheduler tick on another instance
  takes over -- no heartbeat table, no lease expiry to tune.

* **Per-source exclusion** (:func:`exclusive`): a manual ``POST /api/sync/run``
  can land on any instance, leader or not. It must still run (the operator asked
  for it), but never at the same time as the same source on another instance.

Neither lock applies to the in-process cache warmers: each instance has its own
cache, so each must warm it.

On any database other than Postgres (SQLite in tests and local runs) there is
only one process to coordinate, so every instance is leader and every source
lock succeeds.
"""
from __future__ import annotations

import logging
import threading
import zlib
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

log = logging.getLogger(__name__)

# First key of the two-int advisory-lock form, so Hangar's locks can't collide
# with any other advisory lock user of the same database. ASCII "HNGR".
LOCK_NAMESPACE = 0x484E4752
LEADER_LOCK_NAME = "scheduler-leader"


def lock_key(name: str) -> int:
    """Stable signed int4 for ``name`` (the second key of the two-int form)."""
    unsigned = zlib.crc32(name.encode())
    return unsigned - 2**32 if unsigned >= 2**31 else unsigned


def _is_postgres(engine: Engine) -> bool:
    return engine.dialect.name == "postgresql"


class LeaderLock:
    """Session-level advisory lock held on one long-lived connection.

    ``is_leader()`` is called at the top of every scheduled job. It (re)acquires
    the lock if this instance doesn't hold it, and confirms the connection is
    still alive if it does: a dropped connection means Postgres already released
    the lock, so leadership must be given up rather than assumed.
    """

    def __init__(self, engine: Engine, name: str = LEADER_LOCK_NAME) -> None:
        self._engine = engine
        self._key = lock_key(name)
        self._conn: Connection | None = None
        self._held = False
        self._mu = threading.Lock()

    def is_leader(self) -> bool:
        if not _is_postgres(self._engine):
            return True
        with self._mu:
            try:
                if self._conn is None:
                    # AUTOCOMMIT: a session-level lock outlives transactions, and a
                    # connection left "idle in transaction" for days invites the
                    # server to kill it -- silently dropping the lock.
                    self._conn = self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")
                got = bool(
                    self._conn.execute(
                        text("SELECT pg_try_advisory_lock(:ns, :key)"),
                        {"ns": LOCK_NAMESPACE, "key": self._key},
                    ).scalar()
                )
                if got and self._held:
                    # Advisory locks are reentrant and counted; undo this re-take so
                    # the count stays at 1 and a single close still releases it.
                    self._conn.execute(
                        text("SELECT pg_advisory_unlock(:ns, :key)"),
                        {"ns": LOCK_NAMESPACE, "key": self._key},
                    )
                if got != self._held:
                    log.info("Scheduler leadership %s", "acquired" if got else "lost")
                self._held = got
            except Exception:
                log.exception("Leader-lock check failed; treating this instance as follower")
                self._reset()
            return self._held

    def release(self) -> None:
        """Drop leadership (on shutdown) so another instance can take over at once."""
        with self._mu:
            self._reset()

    def _reset(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                log.debug("Closing leader-lock connection failed", exc_info=True)
        self._conn = None
        self._held = False


@contextmanager
def exclusive(engine: Engine, name: str) -> Iterator[bool]:
    """Yield True if this caller now runs ``name`` exclusively, False if busy.

    Never blocks: if another instance (or thread) is already running the same
    source, the caller skips it rather than queueing a duplicate run behind it.
    """
    if not _is_postgres(engine):
        yield True
        return
    key = {"ns": LOCK_NAMESPACE, "key": lock_key(f"source:{name}")}
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:ns, :key)"), key).scalar())
        try:
            yield got
        finally:
            if got:
                try:
                    conn.execute(text("SELECT pg_advisory_unlock(:ns, :key)"), key)
                except Exception:
                    # A dead connection already released the lock server-side; don't
                    # let the unlock failure mask whatever the sync itself raised.
                    log.warning("Unlocking source %s failed", name, exc_info=True)
