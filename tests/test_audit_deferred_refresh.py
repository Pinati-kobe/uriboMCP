"""Tests for audit item #9: deferring colliding scheduled refreshes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from filelock import FileLock

from uribo_mcp import scheduler, sync
from uribo_mcp.config import Settings, load_settings
from uribo_mcp.db import database
from uribo_mcp.sync import (
    get_refresh_status,
    reclaim_orphaned_jobs,
    recover_stale_jobs,
    run_job,
    start_deferred_refresh,
    start_refresh,
)


def _settings(tmp_path: Path, name: str = "授業 データ") -> Settings:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    settings = load_settings(root=root)
    settings.ensure_directories()
    with database(settings.paths.db_path):
        pass
    return settings


class _FakePopen:
    def __init__(
        self,
        *,
        fail: Exception | None = None,
        failures: list[Exception | None] | None = None,
        pid: int = 54321,
    ) -> None:
        self.fail = fail
        self.failures = list(failures) if failures is not None else None
        self.pid = pid
        self.attempts: list[list[str]] = []
        self.commands: list[list[str]] = []

    def __call__(self, command, **_kwargs):
        self.attempts.append(list(command))
        if self.failures:
            exc = self.failures.pop(0)
            if exc is not None:
                raise exc
        if self.fail is not None:
            raise self.fail
        self.commands.append(list(command))
        return SimpleNamespace(pid=self.pid)


def _insert_job(
    settings: Settings,
    job_id: str,
    *,
    scope: str = "beef",
    status: str = "queued",
    pid: int | None = None,
    minutes_ago: int = 0,
    course_ids: list[str] | None = None,
    current_step: str | None = None,
) -> str:
    requested_at = (
        (datetime.now(UTC) - timedelta(minutes=minutes_ago))
        .replace(microsecond=0)
        .strftime("%Y-%m-%d %H:%M:%S")
    )
    parameters_json = json.dumps({"course_ids": course_ids or []}, ensure_ascii=False)
    with database(settings.paths.db_path) as conn:
        conn.execute(
            """INSERT INTO sync_jobs
               (id, scope, parameters_json, status, current_step, pid, requested_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (job_id, scope, parameters_json, status, current_step, pid, requested_at),
        )
        conn.commit()
    return requested_at


def _read_scheduler_log(settings: Settings) -> list[dict]:
    log_path = settings.paths.jobs_log_dir / "scheduler.log"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_scheduled_refresh_defers_all_when_beef_is_queued_and_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    active = start_refresh(settings, scope="beef")
    assert active["started"] is True
    assert len(popen.commands) == 1

    first = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="all",
    )
    second = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="all",
    )

    assert first["started"] is False
    assert first["reason"] == "deferred_until_active_finishes"
    assert first["job"]["status"] == "deferred"
    assert first["job"]["scope"] == "all"
    assert first["job"]["current_step"] == "waiting for the active refresh"
    assert second == first
    assert len(popen.commands) == 1

    status_payload = get_refresh_status(settings, first["job"]["id"])
    assert status_payload["found"] is True
    assert status_payload["job"]["status"] == "deferred"

    all_jobs = get_refresh_status(settings)["jobs"]
    deferred_jobs = [job for job in all_jobs if job["status"] == "deferred"]
    assert len(deferred_jobs) == 1
    assert deferred_jobs[0]["id"] == first["job"]["id"]

    entries = _read_scheduler_log(settings)
    assert [entry["status"] for entry in entries] == ["deferred", "deferred"]
    assert all(entry["job_id"] == first["job"]["id"] for entry in entries)


def test_scheduled_refresh_skips_beef_when_all_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    _insert_job(settings, "active-all", scope="all", status="running", pid=11111)

    with FileLock(str(settings.paths.lock_path)):
        result = scheduler.run_scheduled_refresh(
            root=settings.paths.root,
            config_path=None,
            scope="beef",
        )

    assert result["started"] is False
    assert result["reason"] == "refresh_already_active"
    assert result["job"]["id"] == "active-all"
    assert popen.commands == []

    jobs = get_refresh_status(settings)["jobs"]
    assert [job["id"] for job in jobs] == ["active-all"]

    entries = _read_scheduler_log(settings)
    assert len(entries) == 1
    assert entries[0]["status"] == "skipped"
    assert entries[0]["reason"] == "refresh_already_active"


def test_scheduled_refresh_coverage_checks_same_scope_and_course_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    # A full beef job covers a scheduled beef refresh -> skipped.
    full_beef = start_refresh(settings, scope="beef")
    assert full_beef["started"] is True
    skipped = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="beef",
    )
    assert skipped["started"] is False
    assert skipped["reason"] == "refresh_already_active"

    # A course-limited beef job does NOT cover a full scheduled beef refresh -> deferred.
    with database(settings.paths.db_path) as conn:
        conn.execute("UPDATE sync_jobs SET status='completed' WHERE id=?", (full_beef["job"]["id"],))
        conn.commit()
    limited = start_refresh(settings, scope="beef", course_ids=["C1"])
    assert limited["started"] is True
    deferred = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="beef",
    )
    assert deferred["started"] is False
    assert deferred["reason"] == "deferred_until_active_finishes"
    assert deferred["job"]["status"] == "deferred"

    entries = _read_scheduler_log(settings)
    assert [entry["status"] for entry in entries] == ["skipped", "deferred"]


def test_run_job_promotes_deferred_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    monkeypatch.setattr(
        sync,
        "synchronize",
        lambda *_args, **_kwargs: {"beef": {"status": "ok"}},
    )

    beef = start_refresh(settings, scope="beef")
    deferred = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="all",
    )
    assert len(popen.commands) == 1

    result = run_job(settings, beef["job"]["id"])
    assert result == {"beef": {"status": "ok"}}
    assert len(popen.commands) == 2
    assert deferred["job"]["id"] in popen.commands[1]

    beef_after = get_refresh_status(settings, beef["job"]["id"])["job"]
    deferred_after = get_refresh_status(settings, deferred["job"]["id"])["job"]
    assert beef_after is not None and beef_after["status"] == "completed"
    assert deferred_after is not None
    assert deferred_after["status"] == "queued"
    assert deferred_after["current_step"] == "queued"
    assert deferred_after["pid"] == 54321


def test_run_job_promotes_deferred_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    def failing_sync(*_args, **_kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(sync, "synchronize", failing_sync)

    beef = start_refresh(settings, scope="beef")
    deferred = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="all",
    )
    assert len(popen.commands) == 1

    with pytest.raises(RuntimeError, match="network down"):
        run_job(settings, beef["job"]["id"])

    assert len(popen.commands) == 2
    assert deferred["job"]["id"] in popen.commands[1]

    beef_after = get_refresh_status(settings, beef["job"]["id"])["job"]
    deferred_after = get_refresh_status(settings, deferred["job"]["id"])["job"]
    assert beef_after is not None and beef_after["status"] == "failed"
    assert deferred_after is not None
    assert deferred_after["status"] == "queued"
    assert deferred_after["pid"] == 54321


def test_run_job_promotes_deferred_on_1b_early_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    _insert_job(settings, "reclaimed-beef", scope="beef", status="queued", pid=None, minutes_ago=11)
    assert reclaim_orphaned_jobs(settings) == 1
    _insert_job(
        settings,
        "deferred-all",
        scope="all",
        status="deferred",
        current_step="waiting for the active refresh",
    )

    sync_calls: list[str] = []
    monkeypatch.setattr(
        sync,
        "synchronize",
        lambda *_args, scope, **_kwargs: sync_calls.append(scope) or {},
    )

    result = run_job(settings, "reclaimed-beef")
    assert result == {}
    assert sync_calls == []
    assert len(popen.commands) == 1
    assert "deferred-all" in popen.commands[0]

    reclaimed = get_refresh_status(settings, "reclaimed-beef")["job"]
    promoted = get_refresh_status(settings, "deferred-all")["job"]
    assert reclaimed is not None and reclaimed["status"] == "failed"
    assert promoted is not None and promoted["status"] == "queued"
    assert promoted["pid"] == 54321

    lock = FileLock(str(settings.paths.lock_path))
    lock.acquire(timeout=0)
    lock.release()


def test_run_job_swallows_deferred_spawn_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    monkeypatch.setattr(
        sync,
        "synchronize",
        lambda *_args, **_kwargs: {"beef": {"status": "ok"}},
    )

    beef = start_refresh(settings, scope="beef")
    deferred = scheduler.run_scheduled_refresh(
        root=settings.paths.root,
        config_path=None,
        scope="all",
    )

    popen.fail = OSError("cannot spawn deferred")
    result = run_job(settings, beef["job"]["id"])
    assert result == {"beef": {"status": "ok"}}

    beef_after = get_refresh_status(settings, beef["job"]["id"])["job"]
    deferred_after = get_refresh_status(settings, deferred["job"]["id"])["job"]
    assert beef_after is not None and beef_after["status"] == "completed"
    assert deferred_after is not None
    assert deferred_after["status"] == "failed"
    assert deferred_after["error_message"] == "worker could not start: OSError: cannot spawn deferred"


def test_start_refresh_without_defer_keeps_existing_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    first = start_refresh(settings, scope="beef")
    assert first["started"] is True

    second = start_refresh(settings, scope="all")
    assert second["started"] is False
    assert second["reason"] == "refresh_already_active"
    assert second["job"]["id"] == first["job"]["id"]

    jobs = get_refresh_status(settings)["jobs"]
    assert len(jobs) == 1
    assert jobs[0]["status"] == "queued"


def test_recover_stale_jobs_expires_old_deferred_only(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    stale_minutes = (settings.sync.job_stale_hours + 1) * 60
    _insert_job(settings, "old-deferred", scope="all", status="deferred", minutes_ago=stale_minutes)
    _insert_job(settings, "fresh-deferred", scope="all", status="deferred", minutes_ago=30)

    recovered = recover_stale_jobs(settings)
    assert recovered == 1

    old_job = get_refresh_status(settings, "old-deferred")["job"]
    fresh_job = get_refresh_status(settings, "fresh-deferred")["job"]
    assert old_job is not None
    assert old_job["status"] == "failed"
    assert old_job["error_message"] == "deferred refresh expired"
    assert old_job["finished_at"] is not None

    assert fresh_job is not None
    assert fresh_job["status"] == "deferred"
    assert fresh_job["finished_at"] is None


def test_promoted_deferred_updates_requested_at_and_survives_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    monkeypatch.setattr(
        sync,
        "synchronize",
        lambda *_args, **_kwargs: {"beef": {"status": "ok"}},
    )

    _insert_job(settings, "active-beef", scope="beef", status="queued", pid=11111, minutes_ago=1)
    old_requested_at = _insert_job(
        settings,
        "old-deferred",
        scope="all",
        status="deferred",
        minutes_ago=120,
        current_step="waiting for the active refresh",
    )

    before_promotion = (
        (datetime.now(UTC) - timedelta(seconds=5))
        .replace(microsecond=0)
        .strftime("%Y-%m-%d %H:%M:%S")
    )
    run_job(settings, "active-beef")

    promoted = get_refresh_status(settings, "old-deferred")["job"]
    assert promoted is not None
    assert promoted["status"] == "queued"
    assert promoted["current_step"] == "queued"
    assert promoted["requested_at"] != old_requested_at
    assert promoted["requested_at"] >= before_promotion

    # Even if PID had not been recorded yet, the refreshed requested_at keeps
    # reclaim_orphaned_jobs from failing the newly promoted job.
    with database(settings.paths.db_path) as conn:
        conn.execute("UPDATE sync_jobs SET pid=NULL WHERE id='old-deferred'")
        conn.commit()
    assert reclaim_orphaned_jobs(settings) == 0

    still_queued = get_refresh_status(settings, "old-deferred")["job"]
    assert still_queued is not None and still_queued["status"] == "queued"


def test_start_deferred_refresh_waits_for_active_and_promotes_oldest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    _insert_job(settings, "running-job", scope="beef", status="running", pid=22222)
    _insert_job(settings, "deferred-older", scope="all", status="deferred", minutes_ago=20)
    _insert_job(settings, "deferred-newer", scope="csi", status="deferred", minutes_ago=5)

    assert start_deferred_refresh(settings) is None
    assert popen.commands == []

    with database(settings.paths.db_path) as conn:
        conn.execute("UPDATE sync_jobs SET status='completed' WHERE id='running-job'")
        conn.commit()

    promoted = start_deferred_refresh(settings)
    assert promoted is not None
    assert promoted["id"] == "deferred-older"
    assert promoted["status"] == "queued"
    assert len(popen.commands) == 1

    newer = get_refresh_status(settings, "deferred-newer")["job"]
    assert newer is not None and newer["status"] == "deferred"


def test_run_job_expires_stale_deferred_and_promotes_fresh_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    monkeypatch.setattr(
        sync,
        "synchronize",
        lambda *_args, **_kwargs: {"beef": {"status": "ok"}},
    )

    stale_minutes = (settings.sync.job_stale_hours + 1) * 60
    _insert_job(settings, "active-beef", scope="beef", status="queued", pid=11111, minutes_ago=1)
    _insert_job(
        settings,
        "expired-deferred",
        scope="all",
        status="deferred",
        minutes_ago=stale_minutes,
        current_step="waiting for the active refresh",
    )
    _insert_job(
        settings,
        "fresh-deferred",
        scope="csi",
        status="deferred",
        minutes_ago=10,
        current_step="waiting for the active refresh",
    )

    result = run_job(settings, "active-beef")
    assert result == {"beef": {"status": "ok"}}
    assert len(popen.commands) == 1
    assert "fresh-deferred" in popen.commands[0]

    expired = get_refresh_status(settings, "expired-deferred")["job"]
    fresh = get_refresh_status(settings, "fresh-deferred")["job"]
    assert expired is not None
    assert expired["status"] == "failed"
    assert expired["error_message"] == "deferred refresh expired"
    assert expired["finished_at"] is not None

    assert fresh is not None
    assert fresh["status"] == "queued"
    assert fresh["current_step"] == "queued"
    assert fresh["pid"] == 54321


def test_run_job_expires_only_stale_deferred_without_spawning_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    monkeypatch.setattr(
        sync,
        "synchronize",
        lambda *_args, **_kwargs: {"beef": {"status": "ok"}},
    )

    stale_minutes = (settings.sync.job_stale_hours + 1) * 60
    _insert_job(settings, "active-beef", scope="beef", status="queued", pid=11111, minutes_ago=1)
    _insert_job(
        settings,
        "expired-deferred",
        scope="all",
        status="deferred",
        minutes_ago=stale_minutes,
        current_step="waiting for the active refresh",
    )

    result = run_job(settings, "active-beef")
    assert result == {"beef": {"status": "ok"}}
    assert popen.commands == []

    active = get_refresh_status(settings, "active-beef")["job"]
    expired = get_refresh_status(settings, "expired-deferred")["job"]
    assert active is not None and active["status"] == "completed"
    assert expired is not None
    assert expired["status"] == "failed"
    assert expired["error_message"] == "deferred refresh expired"
    assert expired["finished_at"] is not None


def test_start_deferred_refresh_retries_next_deferred_row_when_spawn_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen(failures=[OSError("first spawn failed"), None])
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    _insert_job(
        settings,
        "deferred-first",
        scope="all",
        status="deferred",
        minutes_ago=20,
        current_step="waiting for the active refresh",
    )
    _insert_job(
        settings,
        "deferred-second",
        scope="csi",
        status="deferred",
        minutes_ago=5,
        current_step="waiting for the active refresh",
    )

    started = start_deferred_refresh(settings)
    assert started is not None
    assert started["id"] == "deferred-second"
    assert started["status"] == "queued"
    assert started["current_step"] == "queued"
    assert started["pid"] == 54321

    assert len(popen.attempts) == 2
    assert "deferred-first" in popen.attempts[0]
    assert "deferred-second" in popen.attempts[1]
    assert len(popen.commands) == 1
    assert "deferred-second" in popen.commands[0]

    first = get_refresh_status(settings, "deferred-first")["job"]
    second = get_refresh_status(settings, "deferred-second")["job"]
    assert first is not None
    assert first["status"] == "failed"
    assert first["error_message"] == "worker could not start: OSError: first spawn failed"
    assert first["finished_at"] is not None

    assert second is not None
    assert second["status"] == "queued"
    assert second["current_step"] == "queued"
    assert second["pid"] == 54321
