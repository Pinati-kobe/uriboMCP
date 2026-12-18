"""Tests for audit item #8: worker start failure and orphaned job reclamation."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from filelock import FileLock

from uribo_mcp import sync
from uribo_mcp.config import Settings, load_settings
from uribo_mcp.db import database
from uribo_mcp.sync import (
    get_refresh_status,
    reclaim_orphaned_jobs,
    run_job,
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
    def __init__(self, *, fail: Exception | None = None, pid: int = 43210) -> None:
        self.fail = fail
        self.pid = pid
        self.attempts: list[list[str]] = []
        self.commands: list[list[str]] = []

    def __call__(self, command, **_kwargs):
        recorded = list(command)
        self.attempts.append(recorded)
        if self.fail is not None:
            raise self.fail
        self.commands.append(recorded)
        return SimpleNamespace(pid=self.pid)


def _insert_job(
    settings: Settings,
    job_id: str,
    *,
    status: str = "queued",
    pid: int | None = None,
    minutes_ago: int = 0,
    scope: str = "beef",
) -> None:
    requested_at = (
        (datetime.now(UTC) - timedelta(minutes=minutes_ago))
        .replace(microsecond=0)
        .strftime("%Y-%m-%d %H:%M:%S")
    )
    with database(settings.paths.db_path) as conn:
        conn.execute(
            """INSERT INTO sync_jobs(id, scope, parameters_json, status, pid, requested_at)
               VALUES (?, ?, '{}', ?, ?, ?)""",
            (job_id, scope, status, pid, requested_at),
        )
        conn.commit()


def test_popen_oserror_marks_job_failed_and_unblocks_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen(fail=OSError("cannot spawn worker"))
    monkeypatch.setattr(sync.subprocess, "Popen", popen)

    with pytest.raises(OSError, match="cannot spawn worker"):
        start_refresh(settings, scope="beef")

    assert len(popen.attempts) == 1
    assert popen.commands == []
    jobs = get_refresh_status(settings)["jobs"]
    assert len(jobs) == 1
    failed = jobs[0]
    assert failed["status"] == "failed"
    assert failed["current_step"] == "failed"
    assert failed["finished_at"] is not None
    assert failed["pid"] is None
    assert failed["error_message"] == "worker could not start: OSError: cannot spawn worker"

    popen.fail = None
    started = start_refresh(settings, scope="beef")
    assert started["started"] is True
    assert started["job"]["id"] != failed["id"]
    assert started["job"]["status"] == "queued"
    assert started["job"]["pid"] == 43210
    assert len(popen.attempts) == 2
    assert len(popen.commands) == 1


def test_missing_log_dir_marks_job_failed_and_unblocks_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    shutil.rmtree(settings.paths.jobs_log_dir)

    with pytest.raises(FileNotFoundError):
        start_refresh(settings, scope="beef")

    assert popen.attempts == []
    assert popen.commands == []
    jobs = get_refresh_status(settings)["jobs"]
    assert len(jobs) == 1
    failed = jobs[0]
    assert failed["status"] == "failed"
    assert failed["current_step"] == "failed"
    assert failed["finished_at"] is not None
    assert failed["pid"] is None
    assert str(failed["error_message"]).startswith("worker could not start: FileNotFoundError:")

    settings.ensure_directories()
    started = start_refresh(settings, scope="beef")
    assert started["started"] is True
    assert started["job"]["id"] != failed["id"]
    assert len(popen.commands) == 1


def test_log_open_error_marks_job_failed_and_unblocks_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    original_open = Path.open
    fail_open = True

    def guarded_open(self: Path, *args, **kwargs):
        if fail_open and self.parent == settings.paths.jobs_log_dir:
            raise PermissionError("log permission denied")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    with pytest.raises(PermissionError, match="log permission denied"):
        start_refresh(settings, scope="beef")

    assert popen.attempts == []
    assert popen.commands == []
    failed = get_refresh_status(settings)["jobs"][0]
    assert failed["status"] == "failed"
    assert failed["current_step"] == "failed"
    assert failed["finished_at"] is not None
    assert failed["error_message"] == "worker could not start: PermissionError: log permission denied"

    fail_open = False
    started = start_refresh(settings, scope="beef")
    assert started["started"] is True
    assert started["job"]["id"] != failed["id"]
    assert len(popen.commands) == 1


def test_reclaim_orphaned_jobs_only_fails_stale_pidless_queued_jobs(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _insert_job(settings, "old-no-pid", status="queued", pid=None, minutes_ago=11)
    _insert_job(settings, "fresh-no-pid", status="queued", pid=None, minutes_ago=1)
    _insert_job(settings, "old-with-pid", status="queued", pid=99999, minutes_ago=11)

    reclaimed = reclaim_orphaned_jobs(settings)
    assert reclaimed == 1

    old_no_pid = get_refresh_status(settings, "old-no-pid")["job"]
    fresh_no_pid = get_refresh_status(settings, "fresh-no-pid")["job"]
    old_with_pid = get_refresh_status(settings, "old-with-pid")["job"]
    assert old_no_pid is not None
    assert fresh_no_pid is not None
    assert old_with_pid is not None

    assert old_no_pid["status"] == "failed"
    assert old_no_pid["error_message"] == "worker never started"
    assert old_no_pid["finished_at"] is not None

    assert fresh_no_pid["status"] == "queued"
    assert fresh_no_pid["finished_at"] is None
    assert fresh_no_pid["error_message"] is None

    assert old_with_pid["status"] == "queued"
    assert old_with_pid["finished_at"] is None
    assert old_with_pid["error_message"] is None


def test_reclaim_orphaned_jobs_skips_when_sync_lock_is_held(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _insert_job(settings, "old-no-pid", status="queued", pid=None, minutes_ago=11)

    with FileLock(str(settings.paths.lock_path)):
        reclaimed = reclaim_orphaned_jobs(settings)

    assert reclaimed == 0
    job = get_refresh_status(settings, "old-no-pid")["job"]
    assert job is not None
    assert job["status"] == "queued"


def test_run_job_does_not_revive_reclaimed_failed_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    _insert_job(settings, "reclaimed-job", status="queued", pid=None, minutes_ago=11)
    assert reclaim_orphaned_jobs(settings) == 1

    sync_calls: list[str] = []

    def fake_synchronize(_settings, *, scope: str, **_kwargs):
        sync_calls.append(scope)
        return {"ok": True}

    monkeypatch.setattr(sync, "synchronize", fake_synchronize)

    result = run_job(settings, "reclaimed-job")
    assert result == {}
    assert sync_calls == []

    job = get_refresh_status(settings, "reclaimed-job")["job"]
    assert job is not None
    assert job["status"] == "failed"
    assert job["error_message"] == "worker never started"
    assert job["started_at"] is None

    lock = FileLock(str(settings.paths.lock_path))
    lock.acquire(timeout=0)
    lock.release()


def test_run_job_completes_queued_job_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    popen = _FakePopen()
    monkeypatch.setattr(sync.subprocess, "Popen", popen)
    started = start_refresh(settings, scope="beef")
    job_id = started["job"]["id"]

    sync_calls: list[str] = []

    def fake_synchronize(_settings, *, scope: str, progress=None, **_kwargs):
        if progress:
            progress(0.5, "syncing beef")
        sync_calls.append(scope)
        return {"beef": {"status": "ok"}}

    monkeypatch.setattr(sync, "synchronize", fake_synchronize)

    result = run_job(settings, job_id)
    assert result == {"beef": {"status": "ok"}}
    assert sync_calls == ["beef"]

    job = get_refresh_status(settings, job_id)["job"]
    assert job is not None
    assert job["status"] == "completed"
    assert job["progress"] == 1.0
    assert job["started_at"] is not None
    assert job["finished_at"] is not None
