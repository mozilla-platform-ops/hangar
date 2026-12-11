"""The decommission prune must count the Windows inventory as a live source.

Offline Windows NUCs are listed in worker-images pools.yml but absent from
Puppet, Taskcluster and SimpleMDM. When the prune only checked those three, it
deleted every such NUC (with its alerts) each hour, and the Windows inventory
sync, ticking at the same moment, crashed with StaleDataError on the rows
deleted under it. In prod: ~24 nuc13 hosts deleted 12 times each in a day.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from app.database import Base
from app.models import Alert, SyncLog, Worker
from app.sync.reconcile import _SOURCE_ATTR, prune_decommissioned
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

NOW = datetime.utcnow()
SYNC_START = NOW - timedelta(minutes=30)   # every source's latest successful sync began here
STAMPED = NOW - timedelta(minutes=20)      # seen by that sync
STALE = NOW - timedelta(days=3)            # last seen long before it


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


def _synced(db: Session, *sources: str, started: datetime = SYNC_START) -> None:
    for source in sources:
        db.add(SyncLog(source=source, started_at=started, finished_at=started + timedelta(minutes=1), success=True))


def _worker(db: Session, hostname: str, **seen: datetime) -> None:
    db.add(Worker(hostname=hostname, **seen))


def _hosts(db: Session) -> set[str]:
    return {w.hostname for w in db.query(Worker).all()}


def test_windows_inventory_is_a_source() -> None:
    assert _SOURCE_ATTR["windows_inventory"] == "last_synced_windows_inventory"


def test_offline_nuc_in_windows_inventory_is_kept(db: Session) -> None:
    _synced(db, *_SOURCE_ATTR)
    nuc = "nuc13-152.wintest2.releng.mdc1.mozilla.com"
    _worker(db, nuc, last_synced_tc=STALE, last_synced_windows_inventory=STAMPED)
    db.add(Alert(alert_type="missing_from_tc", hostname=nuc, created_at=NOW, acknowledged=True))
    db.commit()

    assert prune_decommissioned(db) == 0
    db.commit()
    assert nuc in _hosts(db)
    assert db.query(Alert).filter_by(hostname=nuc).count() == 1, "the host's alert (and its ack) must survive"


def test_host_gone_from_every_source_is_deleted_with_its_alerts(db: Session) -> None:
    _synced(db, *_SOURCE_ATTR)
    gone = "nuc13-001.wintest2.releng.mdc1.mozilla.com"
    _worker(db, gone, last_synced_tc=STALE, last_synced_windows_inventory=STALE)
    db.add(Alert(alert_type="missing_from_tc", hostname=gone, created_at=NOW))
    db.commit()

    assert prune_decommissioned(db) == 1
    db.commit()
    assert gone not in _hosts(db)
    assert db.query(Alert).filter_by(hostname=gone).count() == 0


@pytest.mark.parametrize("source", sorted(_SOURCE_ATTR))
def test_present_in_any_one_source_is_kept(db: Session, source: str) -> None:
    _synced(db, *_SOURCE_ATTR)
    _worker(db, "macmini-m4-80.test.releng.mdc1.mozilla.com", **{_SOURCE_ATTR[source]: STAMPED})
    db.commit()
    assert prune_decommissioned(db) == 0


@pytest.mark.parametrize("missing", sorted(_SOURCE_ATTR))
def test_guard_skips_when_any_source_has_no_recent_success(db: Session, missing: str) -> None:
    _synced(db, *(s for s in _SOURCE_ATTR if s != missing))
    _synced(db, missing, started=NOW - timedelta(days=2))  # last success far outside the window
    _worker(db, "nuc13-001.wintest2.releng.mdc1.mozilla.com")  # absent from everything
    db.commit()
    assert prune_decommissioned(db) == 0, f"a stale {missing} sync must block all deletion"
