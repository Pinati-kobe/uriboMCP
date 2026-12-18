import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from filelock import FileLock

from uribo_mcp.cli import main
from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.repository import utc_now
from uribo_mcp.sync import (
    get_refresh_status,
    reclaim_orphaned_jobs,
    recover_stale_jobs,
    run_job,
    start_refresh,
)


class FakeProcess:
    pid = 4242


def test_start_refresh_is_nonblocking_and_deduplicates(
    tmp_path: Path, monkeypatch
) -> None:
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    first = start_refresh(settings, scope="courses", course_ids=["C1"])
    assert first["started"]
    assert first["job"]["pid"] == 4242
    second = start_refresh(settings, scope="all")
    assert not second["started"]
    state = get_refresh_status(settings, first["job"]["id"])
    assert state["job"]["status"] == "queued"
    with database(settings.paths.db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM sync_jobs").fetchone()[0] == 1


def test_worker_persists_structured_result(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.local.toml").write_text(
        '[sync]\nenabled_sources = ["csi"]\n', encoding="utf-8"
    )
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    started = start_refresh(settings, scope="csi")
    monkeypatch.setattr(
        "uribo_mcp.sync.synchronize",
        lambda *args, **kwargs: {"csi": {"status": "ok", "created": 2}},
    )
    run_job(settings, started["job"]["id"])
    state = get_refresh_status(settings, started["job"]["id"])["job"]
    assert state["status"] == "completed"
    assert state["result"]["csi"]["created"] == 2


def test_recover_stale_jobs_uses_sqlite_timestamp_format(
    tmp_path: Path, monkeypatch
) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 7, 30, 6, 30, tzinfo=tz or UTC)

    settings = load_settings(root=tmp_path)
    monkeypatch.setattr("uribo_mcp.sync.datetime", FixedDateTime)
    with database(settings.paths.db_path) as connection:
        connection.execute(
            """INSERT INTO sync_jobs
               (id,scope,parameters_json,status,current_step,requested_at)
               VALUES ('fresh','csi','{}','running','syncing','2026-07-30 06:00:00'),
                      ('stale','csi','{}','running','syncing','2026-07-29 23:00:00')"""
        )
        connection.commit()
    assert recover_stale_jobs(settings) == 1
    with database(settings.paths.db_path) as connection:
        rows = {
            row["id"]: row["status"]
            for row in connection.execute(
                "SELECT id,status FROM sync_jobs ORDER BY id"
            ).fetchall()
        }
    assert rows == {"fresh": "running", "stale": "failed"}


# --- issue #20: abnormally terminated jobs must not block new refreshes ---


def _insert_job(settings, job_id: str, status: str, requested_at: str) -> None:
    with database(settings.paths.db_path) as connection:
        connection.execute(
            """INSERT INTO sync_jobs
               (id,scope,parameters_json,status,current_step,requested_at)
               VALUES (?,'all','{}',?,'syncing',?)""",
            (job_id, status, requested_at),
        )
        connection.commit()


def _job_status(settings, job_id: str) -> str:
    with database(settings.paths.db_path) as connection:
        return connection.execute(
            "SELECT status FROM sync_jobs WHERE id=?", (job_id,)
        ).fetchone()[0]


def _stale_timestamp(settings) -> str:
    hours = settings.sync.job_stale_hours + 1
    moment = datetime.now(UTC) - timedelta(hours=hours)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _recent_timestamp() -> str:
    return (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.parametrize("status", ["queued", "running"])
def test_start_refresh_recovers_stale_job_before_the_active_check(
    tmp_path: Path, monkeypatch, status: str
) -> None:
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    _insert_job(settings, "dead", status, _stale_timestamp(settings))
    result = start_refresh(settings, scope="courses")
    assert result["started"] is True, result
    assert _job_status(settings, "dead") == "failed"


def test_cli_refresh_recovers_stale_job(tmp_path: Path, monkeypatch, capsys) -> None:
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    _insert_job(settings, "dead", "running", _stale_timestamp(settings))
    code = main(["--root", str(tmp_path), "refresh", "--scope", "courses"])
    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert output["started"] is True, output
    assert output.get("reason") != "refresh_already_active"
    assert _job_status(settings, "dead") == "failed"


def test_start_refresh_reclaims_running_job_whose_worker_is_gone(
    tmp_path: Path, monkeypatch
) -> None:
    """A recent 'running' job with no lock holder is a crashed worker."""
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    _insert_job(settings, "crashed", "running", _recent_timestamp())
    result = start_refresh(settings, scope="courses")
    assert result["started"] is True, result
    assert _job_status(settings, "crashed") == "failed"


def test_start_refresh_keeps_running_job_while_its_worker_holds_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    _insert_job(settings, "alive", "running", _recent_timestamp())
    with FileLock(str(settings.paths.lock_path)):
        result = start_refresh(settings, scope="courses")
    assert result["started"] is False
    assert result["reason"] == "refresh_already_active"
    assert _job_status(settings, "alive") == "running"


def test_start_refresh_keeps_recent_queued_job(tmp_path: Path, monkeypatch) -> None:
    """A queued job's worker may not have taken the lock yet."""
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: FakeProcess()
    )
    _insert_job(settings, "waiting", "queued", _recent_timestamp())
    result = start_refresh(settings, scope="courses")
    assert result["started"] is False
    assert result["reason"] == "refresh_already_active"
    assert _job_status(settings, "waiting") == "queued"


def test_run_job_waits_while_reclaim_orphaned_jobs_holds_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """A worker that starts during a reclaim must wait for the lock.

    Wave1 review SUGGESTION 1: ``reclaim_orphaned_jobs`` holds the sync lock
    for one database update.  A worker that calls ``lock.acquire(timeout=0)``
    in that window failed its own job with 'Another refresh is already
    running' instead of waiting.
    """
    settings = load_settings(root=tmp_path)
    monkeypatch.setattr(
        "uribo_mcp.sync.synchronize",
        lambda *args, **kwargs: {"csi": {"status": "ok"}},
    )
    _insert_job(settings, "queued-job", "queued", _recent_timestamp())
    real_utc_now = utc_now
    reclaim_holding = threading.Event()

    def slow_utc_now() -> str:
        # Only the reclaim thread is slowed down: it marks the moment the lock
        # is already held and keeps it for a second.
        if threading.current_thread().name == "reclaim-holder":
            reclaim_holding.set()
            time.sleep(1.0)
        return real_utc_now()

    monkeypatch.setattr("uribo_mcp.sync.utc_now", slow_utc_now)
    holder_errors: list[BaseException] = []

    def hold_lock() -> None:
        try:
            reclaim_orphaned_jobs(settings)
        except BaseException as exc:  # surfaced through the assertion below
            holder_errors.append(exc)

    holder = threading.Thread(target=hold_lock, name="reclaim-holder")
    holder.start()
    try:
        assert reclaim_holding.wait(timeout=5), "reclaim never took the lock"
        try:
            run_job(settings, "queued-job")
        except RuntimeError as exc:
            pytest.fail(f"worker gave up while the reclaim held the lock: {exc}")
    finally:
        holder.join(timeout=10)
    assert holder_errors == []
    assert _job_status(settings, "queued-job") == "completed"
