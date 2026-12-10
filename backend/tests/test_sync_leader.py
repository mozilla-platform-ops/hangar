"""Only one Cloud Run instance may run the scheduled syncs.

Cloud Run scales Hangar to as many as three instances and each starts its own
APScheduler, so without coordination every sync ran up to three times at once.
These pin the coordination rules without a real Postgres: a fake connection
plays the advisory-lock server, and SQLite covers the single-process fallback.
"""
from __future__ import annotations

from typing import Self

import pytest
from app.sync import leader, scheduler
from app.sync.leader import LeaderLock, exclusive, lock_key
from sqlalchemy import create_engine

# ---------------------------------------------------------------- fakes


class FakeLockServer:
    """Postgres advisory-lock semantics: per-session, reentrant, counted."""

    def __init__(self) -> None:
        self.owner: dict[tuple[int, int], object] = {}
        self.count: dict[tuple[int, int], int] = {}

    def try_lock(self, session: object, key: tuple[int, int]) -> bool:
        if self.owner.get(key) not in (None, session):
            return False
        self.owner[key] = session
        self.count[key] = self.count.get(key, 0) + 1
        return True

    def unlock(self, session: object, key: tuple[int, int]) -> bool:
        if self.owner.get(key) is not session:
            return False
        self.count[key] -= 1
        if self.count[key] == 0:
            del self.owner[key], self.count[key]
        return True

    def drop_session(self, session: object) -> None:
        for key in [k for k, s in self.owner.items() if s is session]:
            del self.owner[key], self.count[key]


class FakeResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar(self) -> object:
        return self._value


class FakeConn:
    def __init__(self, server: FakeLockServer) -> None:
        self.server = server
        self.dead = False
        self.closed = False

    def execution_options(self, **_: object) -> FakeConn:
        return self

    def execute(self, stmt: object, params: dict[str, int]) -> FakeResult:
        if self.dead:
            raise ConnectionError("server closed the connection")
        key = (params["ns"], params["key"])
        if "pg_try_advisory_lock" in str(stmt):
            return FakeResult(self.server.try_lock(self, key))
        return FakeResult(self.server.unlock(self, key))

    def close(self) -> None:
        self.closed = True
        self.server.drop_session(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class FakeEngine:
    """Looks like Postgres to the leader module; every connect() is a new session."""

    class dialect:  # mirrors engine.dialect.name
        name = "postgresql"

    def __init__(self, server: FakeLockServer) -> None:
        self.server = server
        self.conns: list[FakeConn] = []

    def connect(self) -> FakeConn:
        conn = FakeConn(self.server)
        self.conns.append(conn)
        return conn


@pytest.fixture
def server() -> FakeLockServer:
    return FakeLockServer()


# ---------------------------------------------------------------- lock keys


def test_lock_key_is_stable_signed_int4() -> None:
    for name in ("scheduler-leader", "source:taskcluster", "source:prune", ""):
        key = lock_key(name)
        assert key == lock_key(name)
        assert -(2**31) <= key < 2**31
    assert lock_key("source:taskcluster") != lock_key("source:simplemdm")


# ---------------------------------------------------------------- leadership


def test_only_one_instance_leads(server: FakeLockServer) -> None:
    a, b = LeaderLock(FakeEngine(server)), LeaderLock(FakeEngine(server))
    assert a.is_leader()
    assert not b.is_leader()
    # Re-checking every tick must not stack reentrant holds on the lock...
    for _ in range(5):
        assert a.is_leader()
    assert server.count[(leader.LOCK_NAMESPACE, lock_key(leader.LEADER_LOCK_NAME))] == 1
    # ...so one release is enough for the follower to take over.
    a.release()
    assert b.is_leader()
    assert not a.is_leader()


def test_dead_leader_connection_hands_over(server: FakeLockServer) -> None:
    engine_a = FakeEngine(server)
    a, b = LeaderLock(engine_a), LeaderLock(FakeEngine(server))
    assert a.is_leader()
    # Cloud SQL drops the session: Postgres releases the lock with it.
    engine_a.conns[0].dead = True
    server.drop_session(engine_a.conns[0])
    assert not a.is_leader(), "a dropped connection must give up leadership, not assume it"
    assert b.is_leader()
    # a reconnects on its next tick and stays a follower while b holds the lock.
    assert not a.is_leader()
    assert len(engine_a.conns) == 2


def test_sqlite_is_always_leader() -> None:
    lock = LeaderLock(create_engine("sqlite://"))
    assert lock.is_leader()
    lock.release()


# ---------------------------------------------------------------- per-source exclusion


def test_exclusive_skips_a_source_already_running(server: FakeLockServer) -> None:
    engine = FakeEngine(server)
    with exclusive(engine, "taskcluster") as first:
        assert first
        with exclusive(engine, "taskcluster") as second:
            assert not second
        with exclusive(engine, "simplemdm") as other:
            assert other, "different sources must not block each other"
    with exclusive(engine, "taskcluster") as again:
        assert again, "the lock must be released when the sync finishes"


def test_exclusive_releases_when_the_sync_raises(server: FakeLockServer) -> None:
    engine = FakeEngine(server)
    with pytest.raises(RuntimeError), exclusive(engine, "sheets"):
        raise RuntimeError("sheets API down")
    with exclusive(engine, "sheets") as got:
        assert got


def test_exclusive_on_sqlite_always_runs() -> None:
    with exclusive(create_engine("sqlite://"), "taskcluster") as got:
        assert got


# ---------------------------------------------------------------- scheduler wiring


@pytest.fixture
def follower(monkeypatch: pytest.MonkeyPatch, server: FakeLockServer) -> FakeEngine:
    """Make this process a follower: another instance already holds leadership."""
    engine = FakeEngine(server)
    assert LeaderLock(FakeEngine(server)).is_leader()
    monkeypatch.setattr(scheduler, "engine", engine)
    monkeypatch.setattr(scheduler, "_leader", LeaderLock(engine))
    return engine


def test_follower_skips_scheduled_syncs(follower: FakeEngine) -> None:
    ran: list[str] = []
    assert not scheduler._run_source("taskcluster", lambda: ran.append("tc"), require_leader=True)
    assert ran == []


def test_manual_sync_runs_on_a_follower(follower: FakeEngine) -> None:
    ran: list[str] = []
    assert scheduler._run_source("taskcluster", lambda: ran.append("tc"), require_leader=False)
    assert ran == ["tc"]


def test_manual_sync_skips_a_source_running_elsewhere(follower: FakeEngine, server: FakeLockServer) -> None:
    ran: list[str] = []
    with exclusive(FakeEngine(server), "taskcluster"):
        assert not scheduler._run_source("taskcluster", lambda: ran.append("tc"), require_leader=False)
    assert ran == []


def test_run_all_sync_keeps_order_and_survives_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    def job(name: str):
        def run() -> None:
            ran.append(name)
            if name == "simplemdm":
                raise RuntimeError("SimpleMDM 500")
        return run

    sources = tuple((name, job(name), attr) for name, _, attr in scheduler.SOURCES)
    monkeypatch.setattr(scheduler, "SOURCES", sources)
    monkeypatch.setattr(scheduler, "engine", create_engine("sqlite://"))
    monkeypatch.setattr(scheduler, "_leader", LeaderLock(create_engine("sqlite://")))
    scheduler.run_all_sync(require_leader=True)
    assert ran == [name for name, _, _ in scheduler.SOURCES]
    assert ran[-1] == "prune", "prune must judge presence after every source refreshed"


def test_every_source_has_a_configured_interval() -> None:
    from app.config import settings

    for name, _, attr in scheduler.SOURCES:
        assert getattr(settings, attr) > 0, name
