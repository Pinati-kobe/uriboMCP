"""Background synchronization jobs shared by all desktop MCP clients."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from filelock import FileLock, Timeout

from uribo_mcp.config import ENV_CONFIG, Settings, load_settings
from uribo_mcp.db import database
from uribo_mcp.errors import AuthenticationRequired
from uribo_mcp.ingest import CourseIngestor, ingest_items, summary_fingerprint
from uribo_mcp.legacy import classifier, dedup, inference
from uribo_mcp.repository import Repository, canonical_json, utc_now
from uribo_mcp.subprocesses import hidden_process_kwargs

LOGGER = logging.getLogger(__name__)
# Sources that sign in through KNOSSOS.  After one of them reports
# AuthenticationRequired, later ones in the same run are skipped so a wrong
# password costs one form submission per run, not one per source.
SSO_SOURCES = frozenset({"beef", "venture", "uribo", "moodle"})
TIMETABLE_FIELDS = (
    "day_of_week",
    "period",
    "course_name",
    "room",
    "quarter",
    "idnumber",
)
# A worker that starts while another process holds the sync lock waits this
# long for it.  reclaim_orphaned_jobs holds the lock for a single database
# update, so a zero timeout would fail a job whose worker was merely starting
# at that moment.  A real second sync still fails after the wait.
LOCK_WAIT_SECONDS = 5.0
ORPHAN_QUEUED_MINUTES = 10


def _timetable_values(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted(
        (tuple(row.get(field) for field in TIMETABLE_FIELDS) for row in rows),
        key=lambda values: tuple("" if value is None else str(value) for value in values),
    )


def _replace_timetable_if_changed(conn, rows: list[dict[str, Any]]) -> bool:
    existing = [
        {field: row[field] for field in TIMETABLE_FIELDS}
        for row in conn.execute(
            f"SELECT {', '.join(TIMETABLE_FIELDS)} FROM timetable"
        ).fetchall()
    ]
    if _timetable_values(existing) == _timetable_values(rows):
        return False
    conn.execute("DELETE FROM timetable")
    conn.executemany(
        """INSERT INTO timetable
           (day_of_week,period,course_name,room,quarter,idnumber)
           VALUES (:day_of_week,:period,:course_name,:room,:quarter,:idnumber)""",
        rows,
    )
    conn.commit()
    return True


def _beef_item_course(
    item: dict[str, Any],
    info_map: dict[str, str],
) -> str | None:
    if item["category"] == "announcement":
        information_id = str(item["source_id"]).rsplit("/", 1)[-1]
        mapped = info_map.get(information_id)
        if mapped:
            return mapped
    return _source_id_course(str(item["source_id"]))


def _source_id_course(source_id: str) -> str | None:
    parts = source_id.split("/")
    if len(parts) >= 3 and parts[1] not in {"info", "unknown"}:
        return parts[1]
    return None


def _job_row(conn, job_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM sync_jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return None
    value = dict(row)
    value["parameters"] = json.loads(value.pop("parameters_json") or "{}")
    value["result"] = (
        json.loads(value.pop("result_json")) if value.get("result_json") else None
    )
    value.pop("result_json", None)
    return value


def get_refresh_status(settings: Settings, job_id: str | None = None) -> dict[str, Any]:
    with database(settings.paths.db_path, readonly=True) as conn:
        if job_id:
            job = _job_row(conn, job_id)
            return {"found": bool(job), "job": job}
        rows = conn.execute(
            "SELECT id FROM sync_jobs ORDER BY requested_at DESC LIMIT 20"
        ).fetchall()
        return {"jobs": [_job_row(conn, row["id"]) for row in rows]}


def _spawn_worker(settings: Settings, job_id: str) -> tuple[dict[str, Any] | None, Path]:
    """Open the job log, spawn the background worker, and record its PID."""
    log_path = settings.paths.jobs_log_dir / f"{job_id}.log"
    command = [
        sys.executable,
        "-m",
        "uribo_mcp",
        "_worker",
        "--job-id",
        job_id,
        "--root",
        str(settings.paths.root),
    ]
    if settings.config_path:
        command.extend(["--config", str(settings.config_path)])
    environment = os.environ.copy()
    if settings.config_path:
        environment[ENV_CONFIG] = str(settings.config_path)
    try:
        with log_path.open("a", encoding="utf-8") as log:
            process = subprocess.Popen(
                command,
                cwd=settings.paths.root,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                **hidden_process_kwargs(),
            )
    except Exception as exc:
        _set_job(
            settings,
            job_id,
            status="failed",
            step="failed",
            error=f"worker could not start: {type(exc).__name__}: {exc}",
            finished=True,
        )
        raise
    with database(settings.paths.db_path) as conn:
        conn.execute("UPDATE sync_jobs SET pid=? WHERE id=?", (process.pid, job_id))
        conn.commit()
        job = _job_row(conn, job_id)
    return job, log_path


def _utc_sqlite_now() -> str:
    return (
        datetime.now(UTC)
        .replace(microsecond=0)
        .strftime("%Y-%m-%d %H:%M:%S")
    )


def _active_covers_request(
    active_job: dict[str, Any], *, scope: str
) -> bool:
    """Return True when an active job already covers ``scope``."""
    active_scope = active_job["scope"]
    if active_scope == "all":
        return True
    active_course_ids = list(
        (active_job.get("parameters") or {}).get("course_ids") or []
    )
    return active_scope == scope and not active_course_ids


def start_refresh(
    settings: Settings,
    *,
    scope: str = "all",
    course_ids: list[str] | None = None,
    defer_if_active: bool = False,
) -> dict[str, Any]:
    allowed_scopes = {"all", "courses", *settings.sync.enabled_sources}
    if scope not in allowed_scopes:
        raise ValueError(
            f"Unknown refresh scope {scope!r}; choose one of {sorted(allowed_scopes)}"
        )
    parameters = {"course_ids": sorted(set(course_ids or []))}
    # Every entry point (CLI, MCP tool, scheduler) goes through here, so jobs
    # left behind by a dead worker are cleared before the active check.
    recover_stale_jobs(settings)
    reclaim_orphaned_jobs(settings)
    with database(settings.paths.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                """SELECT id FROM sync_jobs
                   WHERE status IN ('queued','running')
                   ORDER BY requested_at DESC LIMIT 1"""
            ).fetchone()
            if active:
                active_job = _job_row(conn, active["id"])
                if not defer_if_active or (
                    active_job is not None
                    and _active_covers_request(active_job, scope=scope)
                ):
                    conn.commit()
                    return {
                        "started": False,
                        "reason": "refresh_already_active",
                        "job": active_job,
                    }
                existing = conn.execute(
                    """SELECT id FROM sync_jobs
                       WHERE status='deferred' AND scope=?
                       ORDER BY requested_at ASC, rowid ASC LIMIT 1""",
                    (scope,),
                ).fetchone()
                if existing:
                    deferred_job = _job_row(conn, existing["id"])
                    conn.commit()
                    return {
                        "started": False,
                        "reason": "deferred_until_active_finishes",
                        "job": deferred_job,
                    }
                job_id = uuid.uuid4().hex
                conn.execute(
                    """INSERT INTO sync_jobs(id, scope, parameters_json, status, current_step)
                       VALUES (?, ?, ?, 'deferred', 'waiting for the active refresh')""",
                    (job_id, scope, json.dumps(parameters, ensure_ascii=False)),
                )
                conn.commit()
                return {
                    "started": False,
                    "reason": "deferred_until_active_finishes",
                    "job": _job_row(conn, job_id),
                }
            job_id = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO sync_jobs(id, scope, parameters_json, status, current_step)
                   VALUES (?, ?, ?, 'queued', 'waiting for worker')""",
                (job_id, scope, json.dumps(parameters, ensure_ascii=False)),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    job, log_path = _spawn_worker(settings, job_id)
    return {"started": True, "job": job, "log_path": str(log_path)}


def _stale_job_cutoff(settings: Settings) -> str:
    return (
        (datetime.now(UTC) - timedelta(hours=settings.sync.job_stale_hours))
        .replace(microsecond=0)
        .strftime("%Y-%m-%d %H:%M:%S")
    )


def _expire_deferred_jobs(
    conn,
    settings: Settings,
    *,
    finished_at: str | None = None,
    cutoff: str | None = None,
) -> int:
    """Mark deferred jobs older than ``job_stale_hours`` as failed."""
    cursor = conn.execute(
        """UPDATE sync_jobs
           SET status='failed', finished_at=?, error_message='deferred refresh expired'
           WHERE status='deferred' AND requested_at<?""",
        (finished_at or utc_now(), cutoff or _stale_job_cutoff(settings)),
    )
    return cursor.rowcount


def _promote_next_deferred_job(
    settings: Settings, tried_ids: set[str]
) -> str | None:
    """Expire stale deferred jobs and promote the oldest remaining one."""
    with database(settings.paths.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _expire_deferred_jobs(conn, settings)
            active = conn.execute(
                """SELECT 1 FROM sync_jobs
                   WHERE status IN ('queued','running')
                   LIMIT 1"""
            ).fetchone()
            if active is not None:
                conn.commit()
                return None
            row = conn.execute(
                """SELECT id FROM sync_jobs
                   WHERE status='deferred'
                   ORDER BY requested_at ASC, rowid ASC
                   LIMIT 1"""
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            candidate_id = str(row["id"])
            if candidate_id in tried_ids:
                conn.commit()
                return None
            tried_ids.add(candidate_id)
            cursor = conn.execute(
                """UPDATE sync_jobs
                   SET status='queued',
                       requested_at=?,
                       current_step='queued'
                   WHERE id=? AND status='deferred'""",
                (_utc_sqlite_now(), candidate_id),
            )
            conn.commit()
            return candidate_id if cursor.rowcount > 0 else None
        except BaseException:
            conn.rollback()
            raise


def start_deferred_refresh(settings: Settings) -> dict[str, Any] | None:
    """Expire stale deferred jobs, then promote and start the oldest remaining one."""
    tried_ids: set[str] = set()
    try:
        while True:
            job_id = _promote_next_deferred_job(settings, tried_ids)
            if job_id is None:
                return None
            try:
                job, _log_path = _spawn_worker(settings, job_id)
                return job
            except Exception:
                LOGGER.exception("failed to start deferred refresh %s", job_id)
    except Exception:
        LOGGER.exception("failed to start deferred refresh")
        return None


def run_job(settings: Settings, job_id: str) -> dict[str, Any]:
    lock = FileLock(str(settings.paths.lock_path))
    with database(settings.paths.db_path) as conn:
        job = _job_row(conn, job_id)
        if not job:
            raise KeyError(f"Unknown sync job: {job_id}")
    try:
        with lock.acquire(timeout=LOCK_WAIT_SECONDS):
            with database(settings.paths.db_path) as conn:
                cursor = conn.execute(
                    """UPDATE sync_jobs
                       SET status='running',
                           started_at=COALESCE(started_at, ?),
                           progress=?,
                           current_step=?
                       WHERE id=? AND status='queued'""",
                    (utc_now(), 0.01, "starting", job_id),
                )
                conn.commit()
                claimed = cursor.rowcount > 0
            if not claimed:
                return {}
            result = synchronize(
                settings,
                scope=str(job["scope"]),
                course_ids=list(job["parameters"].get("course_ids") or []),
                progress=lambda value, step: _set_job(
                    settings, job_id, progress=value, step=step
                ),
            )
            _set_job(
                settings,
                job_id,
                status="completed",
                progress=1.0,
                step="completed",
                result=result,
                finished=True,
            )
            return result
    except Timeout as exc:
        _set_job(
            settings,
            job_id,
            status="failed",
            step="another sync owns the lock",
            error="Another refresh is already running",
            finished=True,
        )
        raise RuntimeError("Another refresh is already running") from exc
    except Exception as exc:
        LOGGER.exception("sync job %s failed", job_id)
        _set_job(
            settings,
            job_id,
            status="failed",
            step="failed",
            error=f"{type(exc).__name__}: {exc}",
            finished=True,
        )
        raise
    finally:
        start_deferred_refresh(settings)


def _set_job(
    settings: Settings,
    job_id: str,
    *,
    status: str | None = None,
    progress: float | None = None,
    step: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    finished: bool = False,
) -> None:
    assignments: list[str] = []
    values: list[Any] = []
    if status:
        assignments.append("status=?")
        values.append(status)
        if status == "running":
            assignments.append("started_at=COALESCE(started_at, ?)")
            values.append(utc_now())
    if progress is not None:
        assignments.append("progress=?")
        values.append(max(0.0, min(1.0, progress)))
    if step is not None:
        assignments.append("current_step=?")
        values.append(step)
    if error is not None:
        assignments.append("error_message=?")
        values.append(error[:4000])
    if result is not None:
        assignments.append("result_json=?")
        values.append(json.dumps(result, ensure_ascii=False, default=str))
    if finished:
        assignments.append("finished_at=?")
        values.append(utc_now())
    if not assignments:
        return
    values.append(job_id)
    with database(settings.paths.db_path) as conn:
        conn.execute(
            f"UPDATE sync_jobs SET {', '.join(assignments)} WHERE id=?", values
        )
        conn.commit()


def recover_stale_jobs(settings: Settings) -> int:
    cutoff = _stale_job_cutoff(settings)
    now = utc_now()
    with database(settings.paths.db_path) as conn:
        stale_active = conn.execute(
            """UPDATE sync_jobs
               SET status='failed', finished_at=?, error_message='worker became stale'
               WHERE status IN ('queued','running') AND requested_at<?""",
            (now, cutoff),
        )
        stale_deferred = _expire_deferred_jobs(
            conn, settings, finished_at=now, cutoff=cutoff
        )
        conn.commit()
        return stale_active.rowcount + stale_deferred


def reclaim_orphaned_jobs(settings: Settings) -> int:
    """Fail orphaned 'running' jobs and stale pid-less 'queued' jobs.

    A worker takes the lock before it marks its job 'running' and keeps it
    until the job is finished, so a free lock means the worker died (crash,
    sleep, forced exit) and waiting for ``job_stale_hours`` would only delay
    the next refresh.  A 'queued' job with no PID older than
    ``ORPHAN_QUEUED_MINUTES`` means the launcher died before spawning a
    worker; 'queued' jobs that already have a PID are left alone because
    their worker may still be waiting for the lock.
    """
    lock = FileLock(str(settings.paths.lock_path))
    cutoff = (
        (datetime.now(UTC) - timedelta(minutes=ORPHAN_QUEUED_MINUTES))
        .replace(microsecond=0)
        .strftime("%Y-%m-%d %H:%M:%S")
    )
    try:
        with lock.acquire(timeout=0):
            now = utc_now()
            with database(settings.paths.db_path) as conn:
                running = conn.execute(
                    """UPDATE sync_jobs
                       SET status='failed', finished_at=?,
                           error_message='worker exited without finishing'
                       WHERE status='running'""",
                    (now,),
                )
                queued = conn.execute(
                    """UPDATE sync_jobs
                       SET status='failed', finished_at=?,
                           error_message='worker never started'
                       WHERE status='queued' AND pid IS NULL
                         AND datetime(requested_at) < ?""",
                    (now, cutoff),
                )
                conn.commit()
                return running.rowcount + queued.rowcount
    except Timeout:
        return 0


def synchronize(
    settings: Settings,
    *,
    scope: str = "all",
    course_ids: list[str] | None = None,
    progress=None,
) -> dict[str, Any]:
    """Run selected sources. Source failures are isolated and recorded."""
    progress = progress or (lambda value, step: None)
    requested = (
        list(settings.sync.enabled_sources)
        if scope == "all"
        else ["beef"] if scope == "courses" else [scope]
    )
    # The frequent "beef" schedule covers both LMSs once Moodle is enabled, so
    # course material and deadlines from LMS BEEF (Moodle) stay as fresh as BEEF+.
    if scope == "beef" and "moodle" in settings.sync.enabled_sources:
        requested.append("moodle")
    if scope == "all" and "beef" not in requested:
        requested.append("beef")
    results: dict[str, Any] = {}
    sso_blocked: str | None = None
    for index, source in enumerate(requested):
        progress(index / max(len(requested), 1), f"syncing {source}")
        if sso_blocked and source in SSO_SOURCES:
            reason = f"skipped: KNOSSOS sign-in failed earlier in this run ({sso_blocked})"
            results[source] = {"status": "skipped", "error": reason}
            _log_source(settings, source, "error", {}, reason)
            continue
        try:
            if source == "beef":
                result = _sync_beef(settings, course_ids=course_ids)
            elif source == "venture":
                result = _sync_venture(settings)
            elif source == "csi":
                result = _sync_csi(settings)
            elif source == "pdf_calendar":
                result = _sync_pdf_calendar(settings)
            elif source == "newsnet":
                result = _sync_newsnet(settings)
            elif source == "uribo":
                result = _sync_uribo(settings)
            elif source == "mail":
                result = _sync_mail(settings)
            elif source == "moodle":
                result = _sync_moodle(settings, course_ids=course_ids)
            else:
                raise ValueError(f"Unknown source: {source}")
            results[source] = {"status": "ok", **result}
            _log_source(settings, source, "ok", result)
        except Exception as exc:
            if isinstance(exc, AuthenticationRequired) and source in SSO_SOURCES:
                sso_blocked = source
            LOGGER.exception("source %s failed", source)
            results[source] = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }
            _log_source(settings, source, "error", {}, str(exc))
        if index + 1 < len(requested):
            time.sleep(settings.sync.source_interval_seconds)
    with database(settings.paths.db_path) as conn:
        keywords = _classification_keywords(conn)
        results["classification"] = classifier.apply(conn, keywords=keywords)
        results["dedup"] = dedup.apply(conn)
    progress(0.99, "finalizing")
    return results


def _session_get(url: str):
    return requests.get(
        url,
        timeout=60,
        headers={"User-Agent": "uribo-mcp/0.1 (personal course sync)"},
    )


def _upsert_snapshot(
    settings: Settings,
    *,
    source: str,
    items: list[dict[str, Any]],
    mark_missing: bool = False,
) -> dict[str, Any]:
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        result = ingest_items(repository, items)
        result["unavailable"] = (
            repository.mark_items_missing(
                source=source, seen_source_ids=result["seen_source_ids"]
            )
            if mark_missing
            else 0
        )
        result.pop("seen_source_ids", None)
        return result


def _sync_csi(settings: Settings) -> dict[str, Any]:
    from uribo_mcp.legacy.csi import fetch_html, parse_announcements

    return _upsert_snapshot(
        settings,
        source="csi",
        items=parse_announcements(fetch_html(_session_get)),
        mark_missing=True,
    )


def _sync_newsnet(settings: Settings) -> dict[str, Any]:
    import feedparser

    from uribo_mcp.legacy.newsnet import fetch_feed, parse_feed

    return _upsert_snapshot(
        settings,
        source="newsnet",
        items=parse_feed(fetch_feed(_session_get), feedparser.parse),
    )


def _sync_pdf_calendar(settings: Settings) -> dict[str, Any]:
    import pdfplumber

    from uribo_mcp.legacy.pdf_calendar import current_term, fetch_pdf, parse_calendar

    year, first_half = current_term()
    return _upsert_snapshot(
        settings,
        source="pdf_calendar",
        items=parse_calendar(fetch_pdf(_session_get, year, first_half), pdfplumber.open),
        mark_missing=True,
    )


def _sync_uribo(settings: Settings) -> dict[str, Any]:
    """Uribo-net notices: every genre list, hiding rows only after a full read.

    A sign-in error or a start screen without the genre table raises before
    anything is written.  Rows are marked unavailable only when every genre
    with notices was read in full, and only rows under ``keiji/`` (other
    Uribo-net rows such as class changes are owned by other screens).  A genre
    that failed is reported as an error after the rows that were read are
    stored; a genre that merely read fewer rows than shown leaves
    ``complete: false`` with status ok.
    """
    from uribo_mcp.legacy.uribo import KEIJI_PREFIX, UriboPageError, collect_keiji
    from uribo_mcp.live import fetch_uribo_pages

    pages = fetch_uribo_pages(settings)
    errors: list[str] = []
    result: dict[str, Any]
    if pages.keiji_top:
        snapshot = collect_keiji(pages.keiji_top, pages.keiji_genres)
        failures = [*pages.failures, *snapshot.failures]
        complete = snapshot.complete and not failures
        with database(settings.paths.db_path) as conn:
            repository = Repository(conn)
            result = ingest_items(repository, snapshot.items)
            result["unavailable"] = (
                repository.mark_items_missing(
                    source="uribo",
                    seen_source_ids=result["seen_source_ids"],
                    source_id_prefixes=(KEIJI_PREFIX,),
                )
                if complete
                else 0
            )
            result.pop("seen_source_ids", None)
        result["complete"] = complete
        if snapshot.shortfalls:
            result["shortfalls"] = snapshot.shortfalls
    else:  # the notice-board start screen failed: no notice row is touched
        failures = list(pages.failures) or ["keiji: the notice-board start screen was not read"]
        result = {"created": 0, "updated": 0, "unchanged": 0, "unavailable": 0, "complete": False}
    errors.extend(failures)
    result["class_sessions"] = _store_class_sessions(settings, pages, errors)
    seen_courses: list[tuple[int, str, str]] = []
    result["registered_courses"] = _store_registered_courses(
        settings, pages, errors, seen=seen_courses
    )
    # Last, so that a syllabus problem never keeps the Uribo-net data above from being stored.
    result["syllabi"] = _fetch_syllabi(settings, seen_courses)
    if errors:
        raise UriboPageError("; ".join(errors))
    return result


def _now_jst_text() -> str:
    """Local (JST) time as stored in ``published_at`` of Uribo-net rows."""
    jst = timezone(timedelta(hours=9))
    return datetime.now(jst).replace(tzinfo=None, microsecond=0).isoformat()


def _store_class_sessions(settings: Settings, pages, errors: list[str]) -> dict[str, Any]:
    """Replace ``class_sessions`` week by week and mirror changes into ``items``.

    Only weeks whose page parsed are touched (design H5b): their date range is
    deleted and re-inserted in one transaction, cells that are not ``kaiko``
    are upserted as ``class_change`` items (keeping the first ``published_at``),
    and ``kyuko/{YYYYMMDD}/`` rows of those dates that were not seen again
    (a cancellation that was withdrawn) become unavailable.  A cell whose status is
    none of the five known ones is stored nowhere; ``unknown_status`` counts it.
    """
    from uribo_mcp.legacy.uribo import (
        KYUKO_PREFIX,
        UriboPageError,
        class_change_item,
        parse_kyuko_week,
    )

    errors.extend(pages.kyuko_failures)
    weeks = []
    for index, html in enumerate(pages.kyuko_weeks):
        try:
            weeks.append(parse_kyuko_week(html))
        except UriboPageError as exc:
            errors.append(f"kyuko week {index + 1}: {exc}")
    summary = {
        "weeks": [],
        "sessions": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "unavailable": 0,
        "unknown_status": 0,
    }
    if not weeks:
        return summary
    fetched_at = utc_now()
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        for week in weeks:
            dates = week.dates
            with conn:  # DELETE then INSERT of this week in one transaction
                conn.execute(
                    "DELETE FROM class_sessions WHERE date BETWEEN ? AND ?", (dates[0], dates[-1])
                )
                conn.executemany(
                    """INSERT OR REPLACE INTO class_sessions(date, period, course_code, status,
                           room, course_name, instructors_json, fetched_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    [
                        (
                            s["date"],
                            s["period"],
                            s["course_code"],
                            s["status"],
                            s["room"],
                            s["course_name"],
                            canonical_json(s["instructors"]),
                            fetched_at,
                        )
                        for s in week.sessions
                    ],
                )
            items = []
            for session in week.sessions:
                if session["status"] == "kaiko":
                    continue
                item = class_change_item(session, published_at=None)
                existing = conn.execute(
                    "SELECT published_at FROM items WHERE source='uribo' AND source_id=?",
                    (item["source_id"],),
                ).fetchone()
                item["published_at"] = (
                    existing["published_at"] if existing and existing["published_at"] else _now_jst_text()
                )
                items.append(item)
            counts = ingest_items(repository, items)
            unavailable = repository.mark_items_missing(
                source="uribo",
                seen_source_ids=counts["seen_source_ids"],
                source_id_prefixes=tuple(
                    f"{KYUKO_PREFIX}{day.replace('-', '')}/" for day in dates
                ),
            )
            summary["weeks"].append(week.monday)
            summary["sessions"] += len(week.sessions)
            summary["unknown_status"] += week.unknown_status
            for key in ("created", "updated", "unchanged"):
                summary[key] += counts[key]
            summary["unavailable"] += unavailable
    return summary


def _store_registered_courses(
    settings: Settings,
    pages,
    errors: list[str],
    *,
    seen: list[tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Upsert the portfolio's registered courses; rows are never deleted here.

    The keys ``(academic_year, shozoku_code, course_code)`` read in this fetch are
    appended to ``seen``: rows of earlier terms that stay in the table are not in it.
    """
    from uribo_mcp.legacy.uribo import UriboPageError, parse_portfolio

    errors.extend(pages.portfolio_failures)
    if pages.portfolio is None:
        return {"seen": 0}
    try:
        portfolio = parse_portfolio(pages.portfolio)
    except UriboPageError as exc:
        errors.append(str(exc))
        return {"seen": 0}
    now = utc_now()
    with database(settings.paths.db_path) as conn:
        with conn:
            conn.executemany(
                """INSERT INTO registered_courses(academic_year, shozoku_code, course_code,
                       course_name, schedule_text, term_label, last_seen_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(academic_year, shozoku_code, course_code) DO UPDATE SET
                       course_name=excluded.course_name,
                       schedule_text=excluded.schedule_text,
                       term_label=excluded.term_label,
                       last_seen_at=excluded.last_seen_at""",
                [
                    (
                        c["academic_year"],
                        c["shozoku_code"],
                        c["course_code"],
                        c["course_name"],
                        c["schedule_text"],
                        c["term_label"],
                        now,
                    )
                    for c in portfolio.courses
                ],
            )
    if seen is not None:
        seen.extend(
            (c["academic_year"], c["shozoku_code"], c["course_code"]) for c in portfolio.courses
        )
    return {"seen": len(portfolio.courses), "term_label": portfolio.term_label}


def _syllabus_session():
    """The session public syllabus pages are fetched with (no cookie, no sign-in)."""
    from uribo_mcp.legacy.syllabus import new_session

    return new_session()


def _syllabus_pause(settings: Settings) -> None:
    time.sleep(settings.sync.request_interval_seconds)


# The only answers that settle a course: the page, or "there is no page".
SETTLED_SYLLABUS_STATUSES = (200, 404)


def _fetch_syllabi(settings: Settings, keys: list[tuple[int, str, str]]) -> dict[str, Any]:
    """Fetch the public syllabus of each course seen in this sync that has none yet (D11).

    Only an answer about the page settles a course: HTTP 200 (stored with its fields)
    and 404 (stored as "no page") are stored and the key is never requested again.
    Any other status (5xx, a redirect, 403, ...) says nothing about the page, so
    nothing is stored and the course is asked again at the next sync; it is counted
    in ``retry_later``.  At most ``MAX_SYLLABUS_REQUESTS`` pages per sync (retried
    ones included), ``request_interval_seconds`` apart, never with a cookie.
    A network error stores nothing (the course is retried next time) and ends the
    batch.  Nothing here raises for a syllabus problem: the sync status is unaffected.
    """
    import requests

    from uribo_mcp.legacy.syllabus import (
        MAX_SYLLABUS_REQUESTS,
        fetch_syllabus,
        parse_syllabus,
        valid_key,
    )

    summary: dict[str, Any] = {
        "fetched": 0,
        "ok": 0,
        "http_errors": 0,
        "retry_later": 0,
        "pending": 0,
        "network_error": None,
    }
    unique = list(dict.fromkeys(key for key in keys if valid_key(*key)))
    if not unique:
        return summary
    with database(settings.paths.db_path) as conn:
        known = {
            (r["academic_year"], r["shozoku_code"], r["course_code"])
            for r in conn.execute("SELECT academic_year, shozoku_code, course_code FROM syllabi")
        }
    todo = [key for key in unique if key not in known]
    batch = todo[:MAX_SYLLABUS_REQUESTS]
    summary["pending"] = len(todo) - len(batch)
    if not batch:
        return summary
    session = _syllabus_session()
    for position, (year, shozoku, code) in enumerate(batch):
        _syllabus_pause(settings)
        try:
            fetched = fetch_syllabus(session, year, shozoku, code)
        except requests.RequestException as exc:
            summary["network_error"] = type(exc).__name__
            summary["pending"] += len(batch) - position
            break
        if fetched.http_status not in SETTLED_SYLLABUS_STATUSES:
            summary["retry_later"] += 1  # nothing is stored: the next sync asks again
            continue
        parsed = parse_syllabus(fetched.content) if fetched.content is not None else None
        with database(settings.paths.db_path) as conn, conn:
            conn.execute(
                """INSERT OR IGNORE INTO syllabi(academic_year, shozoku_code, course_code, url,
                       http_status, fetched_at, last_updated, fields_json)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    year,
                    shozoku,
                    code,
                    fetched.url,
                    fetched.http_status,
                    utc_now(),
                    parsed.last_updated if parsed else None,
                    canonical_json(parsed.to_json_value() if parsed else {}),
                ),
            )
        summary["fetched"] += 1
        summary["ok" if fetched.http_status == 200 else "http_errors"] += 1
    return summary


def _sync_mail(settings: Settings) -> dict[str, Any]:
    from datetime import datetime as dt

    from uribo_mcp.legacy.mail import build_query, fetch_messages
    from uribo_mcp.live import gmail_service

    with database(settings.paths.db_path) as conn:
        row = conn.execute(
            "SELECT value FROM user_preferences WHERE key='mail_last_epoch'"
        ).fetchone()
        after = int(row["value"]) if row else None
    items = fetch_messages(
        gmail_service(settings),
        build_query(after),
        pause=lambda: time.sleep(settings.sync.request_interval_seconds),
    )
    result = _upsert_snapshot(settings, source="mail", items=items)
    epochs = []
    for item in items:
        try:
            epochs.append(int(dt.fromisoformat(item["published_at"]).timestamp()))
        except (TypeError, ValueError):
            continue
    if epochs:
        with database(settings.paths.db_path) as conn:
            conn.execute(
                """INSERT INTO user_preferences(key,value,updated_at)
                   VALUES('mail_last_epoch',?,datetime('now'))
                   ON CONFLICT(key) DO UPDATE SET
                     value=excluded.value, updated_at=excluded.updated_at""",
                (str(max(epochs)),),
            )
            conn.commit()
    return result


BEEF_FULL_DETAIL_KEY = "beef_full_detail_at"
BEEF_FULL_DETAIL_HOURS = 20
BEEF_GLOBAL_FINGERPRINT_KEY = "detail_fingerprints:beef:_global"


def _parse_json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _load_json_preference(conn, key: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT value FROM user_preferences WHERE key=?", (key,)
    ).fetchone()
    return _parse_json_object(row[0] if row else None)


def _restore_stored_detail(enriched: dict[str, Any], stored: dict[str, Any]) -> None:
    enriched["body"] = stored["body"]
    enriched["deadline"] = stored["deadline"]
    enriched["published_at"] = stored["published_at"]
    enriched["metadata"] = _parse_json_object(stored["metadata_json"])


def _set_preference(conn, key: str, value: str) -> None:
    conn.execute(
        """INSERT INTO user_preferences(key,value,updated_at)
           VALUES(?,?,datetime('now'))
           ON CONFLICT(key) DO UPDATE SET
             value=excluded.value, updated_at=excluded.updated_at""",
        (key, value),
    )
    conn.commit()


MOODLE_FULL_DETAIL_KEY = "moodle_full_detail_at"


def _beef_full_detail_due(conn) -> bool:
    return _full_detail_due(conn, BEEF_FULL_DETAIL_KEY)


def _full_detail_due(conn, key: str) -> bool:
    row = conn.execute(
        "SELECT value FROM user_preferences WHERE key=?", (key,)
    ).fetchone()
    if not row:
        return True
    try:
        last = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return datetime.now(UTC) - last >= timedelta(hours=BEEF_FULL_DETAIL_HOURS)


def _sync_beef(
    settings: Settings, *, course_ids: list[str] | None = None
) -> dict[str, Any]:
    from uribo_mcp.course.parser import (
        parse_announcement_detail,
        parse_assignment_detail,
    )
    from uribo_mcp.legacy.beef import (
        BASE,
        fetch_pages,
        info_idnumbers,
        parse_information_list,
        parse_tasks,
        parse_timetable,
        parse_updateinfo,
    )
    from uribo_mcp.live import authenticated_lms

    urls = {
        "timetable": f"{BASE}/lms/timetable",
        "task": f"{BASE}/lms/task",
        "information": f"{BASE}/lms/course/information/list",
        "updateinfo": f"{BASE}/updateinfo",
    }
    with authenticated_lms(settings, base_url=BASE, source="beef") as (driver, client):
        pages = fetch_pages(
            driver,
            urls,
            logged_in=lambda value: value.current_url.startswith(BASE),
        )
        client.configure_announcement_form(pages["information"])
        timetable = parse_timetable(pages["timetable"])
        tasks = parse_tasks(pages["task"])
        info_map = info_idnumbers(pages["updateinfo"], pages["information"])
        items = (
            tasks
            + parse_information_list(pages["information"], info_map)
            + parse_updateinfo(pages["updateinfo"])
        )
        timetable_courses = {
            str(row["idnumber"]) for row in timetable if row.get("idnumber")
        }
        selected = sorted(set(course_ids or []) or timetable_courses)
        selected_courses = set(selected)
        # A run limited by course_ids changes the requested courses only: it
        # stores nothing from the global lists, retires no course and leaves
        # the global fingerprints and the full-detail timestamp as they are.
        limited = bool(course_ids)
        # Every timetable course has a course page, whether or not this run
        # syncs it.
        course_page_courses = timetable_courses | selected_courses
        # Detail pages are reopened only for rows whose list/course-page summary
        # changed, except for one full pass a day that catches edits only
        # visible on the detail page.
        with database(settings.paths.db_path) as conn:
            full_details = _beef_full_detail_due(conn)
            global_fingerprints = _load_json_preference(conn, BEEF_GLOBAL_FINGERPRINT_KEY)
            stored_rows = {
                str(row["source_id"]): dict(row)
                for row in conn.execute(
                    """SELECT source_id, body, deadline, published_at, metadata_json, available
                       FROM items WHERE source='beef'
                         AND category IN ('assignment','announcement')"""
                )
            }
        new_global_fingerprints: dict[str, str] = {}
        global_details_skipped = 0
        enriched_items = []
        for item in items:
            enriched = dict(item)
            attachments: list[dict[str, Any]] = []
            item_course = _beef_item_course(item, info_map)
            # Course pages are the richer canonical source for their own assignments
            # and announcements. Processing the global-list copy as well causes the
            # same item and attachments to oscillate between two representations.
            if limited or item_course in course_page_courses:
                continue
            source_id = str(item["source_id"])
            fingerprint = summary_fingerprint(item)
            stored = stored_rows.get(source_id)
            if (
                not full_details
                and global_fingerprints.get(source_id) == fingerprint
                and stored
                and stored["available"]
            ):
                # Unchanged since the detail page was last read: keep stored data.
                _restore_stored_detail(enriched, stored)
                new_global_fingerprints[source_id] = fingerprint
                global_details_skipped += 1
                enriched_items.append(enriched)
                continue
            try:
                if item["category"] == "assignment" and item.get("url"):
                    idnumber = item["source_id"].split("/")[1]
                    report_id = item["source_id"].rsplit("/", 1)[-1]
                    detail = parse_assignment_detail(
                        client.fetch_assignment_detail(item["url"]),
                        idnumber=idnumber,
                        report_id=report_id,
                        base_url=BASE,
                    )
                    enriched["body"] = detail.get("body") or enriched.get("body")
                    enriched["deadline"] = (
                        detail.get("deadline") or enriched.get("deadline")
                    )
                    enriched["metadata"] = {
                        "idnumber": idnumber,
                        "submission_status": detail.get("submission_status"),
                        "available_until": detail.get("available_until"),
                    }
                    attachments = list(detail.get("attachments") or [])
                    new_global_fingerprints[source_id] = fingerprint
                    time.sleep(settings.sync.request_interval_seconds)
                elif item["category"] == "announcement":
                    information_id = item["source_id"].rsplit("/", 1)[-1]
                    idnumber = info_map.get(information_id)
                    if idnumber and not information_id.startswith("derived-"):
                        detail = parse_announcement_detail(
                            client.fetch_announcement_detail(
                                information_id=information_id,
                                idnumber=idnumber,
                            ),
                            idnumber=idnumber,
                            info_id=information_id,
                            base_url=BASE,
                        )
                        enriched["body"] = detail.get("body") or enriched.get("body")
                        enriched["published_at"] = (
                            detail.get("published_at")
                            or enriched.get("published_at")
                        )
                        enriched["metadata"] = {"idnumber": idnumber}
                        attachments = list(detail.get("attachments") or [])
                        new_global_fingerprints[source_id] = fingerprint
                        time.sleep(settings.sync.request_interval_seconds)
            except Exception as exc:
                LOGGER.warning(
                    "BEEF detail fetch failed for %s: %s",
                    item.get("source_id"),
                    exc,
                )
                attachments = []
                new_global_fingerprints.pop(source_id, None)
                if stored is not None:
                    _restore_stored_detail(enriched, stored)
            if attachments:
                enriched["metadata"] = {
                    **(enriched.get("metadata") or {}),
                    "attachment_manifest": [
                        {
                            key: attachment.get(key)
                            for key in (
                                "stable_id",
                                "name",
                                "content_id",
                                "resource_id",
                                "object_name",
                                "scan_status",
                                "open_end_at",
                            )
                        }
                        for attachment in attachments
                    ],
                }
                enriched["_detail_attachments"] = attachments
            enriched_items.append(enriched)
        items = enriched_items
        with database(settings.paths.db_path) as conn:
            repository = Repository(conn)
            _replace_timetable_if_changed(conn, timetable)
            course_lookup: dict[str, int] = {}
            for row in timetable:
                idnumber = row.get("idnumber")
                if not idnumber or (limited and idnumber not in selected_courses):
                    continue
                # The timetable knows a course only by name. The course page
                # (sync_course below) owns term, schedule and summary, so this
                # must not write them.
                course_lookup[idnumber] = repository.ensure_course(
                    "beef",
                    idnumber,
                    row["course_name"],
                    f"{BASE}/lms/course?idnumber={idnumber}",
                )
            missing_course_ids = (
                []
                if limited
                else repository.mark_courses_missing(
                    source="beef",
                    seen_idnumbers=course_lookup,
                )
            )
            for missing_course_id in missing_course_ids:
                repository.mark_items_missing(
                    source="beef",
                    seen_source_ids=[],
                    course_id=missing_course_id,
                )
            legacy_counts = ingest_items(
                repository, items, course_lookup=course_lookup
            )
            current_task_ids = {str(item["source_id"]) for item in tasks}
            if limited:
                # Carry the other courses' snapshot entries over untouched so
                # the next all-course run still sees their tasks disappear.
                current_task_ids = {
                    source_id
                    for source_id in current_task_ids
                    if _source_id_course(source_id) in selected_courses
                } | {
                    source_id
                    for source_id in inference.load_task_snapshot(conn)
                    if _source_id_course(source_id) not in selected_courses
                }
            inference.apply_task_inference(
                conn,
                current_task_ids,
                source="beef",
            )
            ingestor = CourseIngestor(
                settings=settings, repository=repository, client=client
            )
            detail_attachment_counts = {"downloaded": 0, "reused": 0, "failed": 0}
            for item in items:
                attachments = list(item.get("_detail_attachments") or [])
                if not attachments:
                    continue
                row = conn.execute(
                    "SELECT id,course_id FROM items WHERE source=? AND source_id=?",
                    (item["source"], item["source_id"]),
                ).fetchone()
                idnumber = str(
                    (item.get("metadata") or {}).get("idnumber") or ""
                )
                if not row or not row["course_id"] or not idnumber:
                    continue
                attachment_result = ingestor.sync_item_attachments(
                    item_id=row["id"],
                    course_id=row["course_id"],
                    idnumber=idnumber,
                    attachments=attachments,
                )
                detail_attachment_counts["downloaded"] += attachment_result[
                    "downloaded"
                ]
                detail_attachment_counts["reused"] += attachment_result["reused"]
                detail_attachment_counts["failed"] += attachment_result["failed"]
            course_results = {}
            names = {
                str(row["idnumber"]): str(row["course_name"])
                for row in timetable
                if row.get("idnumber")
            }
            # The task list (/lms/task) carries deadlines for open assignments
            # and tests; use them when a course page row has none.
            task_deadlines = {
                str(task["source_id"]): str(task["deadline"])
                for task in tasks
                if task.get("deadline")
            }
            if not limited:
                _set_preference(
                    conn,
                    BEEF_GLOBAL_FINGERPRINT_KEY,
                    canonical_json(new_global_fingerprints),
                )
            for idnumber in selected:
                course_results[idnumber] = ingestor.sync_course(
                    idnumber=idnumber,
                    known_name=names.get(idnumber),
                    known_deadlines=task_deadlines,
                    skip_unchanged_details=not full_details,
                )
            if full_details and not limited:
                _set_preference(conn, BEEF_FULL_DETAIL_KEY, utc_now())
            legacy_counts.pop("seen_source_ids", None)
            return {
                **legacy_counts,
                "timetable_rows": len(timetable),
                "courses_unavailable": len(missing_course_ids),
                "full_detail_pass": full_details,
                "global_details_skipped": global_details_skipped,
                "detail_attachments": detail_attachment_counts,
                "courses": course_results,
            }


def _sync_venture(settings: Settings) -> dict[str, Any]:
    from uribo_mcp.legacy.beef import (
        VENTURE_BASE,
        VENTURE_IDNUMBER,
        fetch_pages,
        parse_venture_pages,
    )
    from uribo_mcp.live import authenticated_lms

    urls = {
        "task": f"{VENTURE_BASE}/lms/task",
        "information": f"{VENTURE_BASE}/lms/course/information/list",
        "updateinfo": f"{VENTURE_BASE}/updateinfo",
    }
    landing = f"/lms/course?idnumber={VENTURE_IDNUMBER}"
    with authenticated_lms(
        settings,
        base_url=VENTURE_BASE,
        source="venture",
        landing_path=landing,
    ) as (driver, client):
        pages = fetch_pages(
            driver,
            urls,
            logged_in=lambda value: value.current_url.startswith(VENTURE_BASE),
        )
        client.configure_announcement_form(pages["information"])
        items = parse_venture_pages(pages)["items"]
        with database(settings.paths.db_path) as conn:
            repository = Repository(conn)
            legacy = ingest_items(repository, items)
            course = CourseIngestor(
                settings=settings, repository=repository, client=client
            ).sync_course(idnumber=VENTURE_IDNUMBER, source="venture")
            legacy.pop("seen_source_ids", None)
            return {**legacy, "courses": {VENTURE_IDNUMBER: course}}


def _sync_moodle(
    settings: Settings, *, course_ids: list[str] | None = None
) -> dict[str, Any]:
    from uribo_mcp.live import open_moodle
    from uribo_mcp.moodle.sync import MoodleSynchronizer

    client = open_moodle(settings)
    with database(settings.paths.db_path) as conn:
        full = _full_detail_due(conn, MOODLE_FULL_DETAIL_KEY)
        result = MoodleSynchronizer(
            settings=settings,
            repository=Repository(conn),
            client=client,
            pause=lambda: time.sleep(settings.sync.request_interval_seconds),
            skip_unchanged_details=not full,
        ).run(course_ids=course_ids)
        # A run limited by course_ids is not a full pass over every course.
        if full and not course_ids:
            _set_preference(conn, MOODLE_FULL_DETAIL_KEY, utc_now())
        return {**result, "full_detail_pass": full}


def _classification_keywords(conn) -> list[str]:
    row = conn.execute(
        "SELECT value FROM user_preferences WHERE key='classification_keywords'"
    ).fetchone()
    if not row:
        return []
    try:
        value = json.loads(row["value"])
        return [str(item) for item in value] if isinstance(value, list) else []
    except json.JSONDecodeError:
        return [part.strip() for part in row["value"].split(",") if part.strip()]


def _log_source(
    settings: Settings,
    source: str,
    status: str,
    result: dict[str, Any],
    error: str | None = None,
) -> None:
    new_items = int(result.get("created", 0))
    updated = int(result.get("updated", 0))
    with database(settings.paths.db_path) as conn:
        conn.execute(
            """INSERT INTO scrape_log
               (source,status,new_items,updated_items,error_message,run_at)
               VALUES (?,?,?,?,?,?)""",
            (source, status, new_items, updated, error, utc_now()),
        )
        conn.commit()


def configure_logging(settings: Settings, *, job_id: str | None = None) -> None:
    log_path = settings.paths.jobs_log_dir / f"{job_id or 'server'}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stderr),
        ],
        force=True,
    )


def worker_main(
    *,
    job_id: str,
    config_path: str | Path | None = None,
    root: str | Path | None = None,
) -> int:
    settings = load_settings(config_path, root=Path(root).resolve() if root else None)
    configure_logging(settings, job_id=job_id)
    recover_stale_jobs(settings)
    run_job(settings, job_id)
    return 0


__all__ = [
    "get_refresh_status",
    "reclaim_orphaned_jobs",
    "recover_stale_jobs",
    "run_job",
    "start_deferred_refresh",
    "start_refresh",
    "synchronize",
    "worker_main",
]
