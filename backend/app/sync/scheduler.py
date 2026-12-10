"""APScheduler setup for periodic sync jobs."""
from __future__ import annotations

import logging
from collections.abc import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from .. import cache
from ..config import settings
from ..database import SessionLocal, engine
from .leader import LeaderLock, exclusive

log = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_leader = LeaderLock(engine)


def _run_puppet() -> None:
    from . import puppet
    with SessionLocal() as db:
        puppet.run_sync(db)


def _run_simplemdm() -> None:
    from . import simplemdm
    with SessionLocal() as db:
        simplemdm.run_sync(db)


def _run_taskcluster() -> None:
    from . import taskcluster
    with SessionLocal() as db:
        taskcluster.run_sync(db)


def _run_sheets() -> None:
    from . import google_sheets
    with SessionLocal() as db:
        google_sheets.run_sync(db)


def _run_windows_inventory() -> None:
    from . import windows_inventory
    with SessionLocal() as db:
        windows_inventory.run_sync(db)


def _run_github_prs() -> None:
    from . import github_prs
    with SessionLocal() as db:
        github_prs.run_sync(db)


def _run_prune() -> None:
    from . import reconcile
    with SessionLocal() as db:
        reconcile.run_sync(db)


def _run_load_sampler() -> None:
    from . import load_sampler
    with SessionLocal() as db:
        load_sampler.run_sync(db)


def _run_pool_sources_warm() -> None:
    """Keep the per-pool job-source cache warm so the macOS tab fills instantly."""
    from ..api import fleet
    try:
        n = fleet.warm_pool_sources()
        log.debug("Warmed job-source cache for %d pool(s)", n)
    except Exception:
        log.exception("Pool-sources warm failed")
    # The Overview's "right now" card looks up every running task's project; warming it
    # here means the first visitor after a deploy doesn't wait on that pass.
    from ..api import right_now
    try:
        cache.set(right_now.CACHE_KEY, right_now.compute_right_now())
    except Exception:
        log.exception("Right-now warm failed")


def _run_source(name: str, fn: Callable[[], None], *, require_leader: bool) -> bool:
    """Run one DB-writing sync unless another instance should (or already does).

    Returns True if it ran. ``require_leader`` is set for scheduled and startup runs,
    so only one instance syncs on a timer; a manual run skips that check but still
    takes the per-source lock, so it never overlaps the same source elsewhere.
    """
    if require_leader and not _leader.is_leader():
        log.debug("Skipping %s: not the scheduler leader", name)
        return False
    with exclusive(engine, name) as got:
        if not got:
            log.info("Skipping %s: already running on another instance", name)
            return False
        fn()
        return True


# Order matters for run_all_sync: the decommission prune runs last, after every
# source has refreshed, so it judges presence against up-to-date sync timestamps.
SOURCES: tuple[tuple[str, Callable[[], None], str], ...] = (
    ("puppet", _run_puppet, "sync_interval_puppet"),
    ("windows_inventory", _run_windows_inventory, "sync_interval_windows_inventory"),
    ("simplemdm", _run_simplemdm, "sync_interval_simplemdm"),
    ("taskcluster", _run_taskcluster, "sync_interval_tc"),
    ("load_sampler", _run_load_sampler, "sync_interval_load"),
    ("sheets", _run_sheets, "sync_interval_sheets"),
    ("github_prs", _run_github_prs, "sync_interval_github_prs"),
    ("prune", _run_prune, "sync_interval_prune"),
)


def run_all_sync(*, require_leader: bool = False) -> None:
    """Run all sync jobs sequentially.

    Startup passes ``require_leader=True`` so a scale-out instance doesn't kick
    off a full duplicate sync; the manual ``POST /api/sync/run`` leaves it False.
    """
    log.info("Full sync: starting all sources")
    for name, fn, _ in SOURCES:
        try:
            _run_source(name, fn, require_leader=require_leader)
        except Exception:
            log.exception("Sync job %s failed", name)
    log.info("Full sync: complete")


def start_scheduler() -> None:
    global _scheduler
    _scheduler = BackgroundScheduler(daemon=True)

    for name, fn, interval_attr in SOURCES:
        _scheduler.add_job(
            _run_source,
            IntervalTrigger(seconds=getattr(settings, interval_attr)),
            args=(name, fn),
            kwargs={"require_leader": True},
            id=name,
            replace_existing=True,
        )
    # Not leader-gated: it fills this instance's in-process cache, so every
    # instance has to run it for itself.
    _scheduler.add_job(_run_pool_sources_warm, IntervalTrigger(seconds=settings.sync_interval_pool_sources_warm), id="pool_sources_warm", replace_existing=True)

    _scheduler.start()
    log.info("Background sync scheduler started")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
    _leader.release()
