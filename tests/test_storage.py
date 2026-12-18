"""`uribo-mcp storage` and `storage prune` (design D14) on a synthetic cache and database."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from filelock import FileLock

from uribo_mcp import cli, storage
from uribo_mcp.config import load_settings
from uribo_mcp.db import database

NOW = datetime(2026, 12, 16, 3, 0, 0, tzinfo=UTC)


def days_ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


@pytest.fixture
def settings(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'[paths]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    loaded = load_settings(config, root=tmp_path)
    loaded.ensure_directories()
    with database(loaded.paths.db_path):
        pass
    return loaded


def add_course(settings, idnumber, name, *, academic_year=None, term=None):
    with database(settings.paths.db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO courses(source, idnumber, course_name, academic_year, term) "
            "VALUES ('beef', ?, ?, ?, ?)",
            (idnumber, name, academic_year, term),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def add_file(settings, course_id, attachment_id, name, data: bytes, *, reference=True) -> Path:
    folder = settings.paths.cache_dir / "attachments" / str(course_id) / str(attachment_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    if reference:
        with database(settings.paths.db_path) as conn:
            conn.execute(
                "INSERT INTO attachments(id, course_id, stable_key, file_name, local_path) "
                "VALUES (?, ?, ?, ?, ?)",
                (attachment_id, course_id, f"k{attachment_id}", name, str(path)),
            )
            conn.commit()
    return path


def rows(settings, table, where="1=1"):
    with database(settings.paths.db_path, readonly=True) as conn:
        return conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()


def snapshot(settings):
    """mtime + size of every file under data/, and the row count of every table."""
    files = {
        str(p.relative_to(settings.paths.data_dir)): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in settings.paths.data_dir.rglob("*")
        if p.is_file() and p.name != "sync.lock"
    }
    with database(settings.paths.db_path, readonly=True) as conn:
        tables = storage._table_counts(conn)
    return files, tables


def set_mtime(path, days_old):
    stamp = NOW.timestamp() - days_old * 86400
    os.utime(path, (stamp, stamp))


def actions(payload):
    return {action["kind"]: action for action in payload["actions"]}


def make_symlink(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    """Create a symlink, or skip the test when the OS denies symlink creation."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 1314:
            pytest.skip(f"symlink creation requires privilege: {exc}")
        raise


# --- display ------------------------------------------------------------------------------------


def test_report_counts_the_cache_by_course_term_kind_and_duplicates(settings):
    stated = add_course(settings, "20263X0992001", "Stated", academic_year=2025, term="前期")
    guessed = add_course(settings, "20263X0993001", "Guessed")  # idnumber -> 2026 第1クォーター
    add_file(settings, stated, 1, "a.pdf", b"A" * 100)
    add_file(settings, stated, 2, "copy.pdf", b"A" * 100)  # referenced duplicate
    add_file(settings, guessed, 3, "b.PDF", b"B" * 50)
    add_file(settings, guessed, 4, "orphan.pdf", b"B" * 50, reference=False)  # identical orphan
    add_file(settings, guessed, 5, "lonely.txt", b"unique", reference=False)  # orphan, no twin
    (settings.paths.jobs_log_dir / "x.log").write_bytes(b"12345")

    report = storage.storage_report(settings)

    assert report["cache"] == {"bytes": 100 + 100 + 50 + 50 + 6, "files": 5}
    by_course = {row["course_id"]: row for row in report["by_course"]}
    assert (by_course[stated]["bytes"], by_course[stated]["files"]) == (200, 2)
    assert by_course[stated]["course_name"] == "Stated"
    assert by_course[stated]["term_estimated"] is False
    assert (by_course[guessed]["academic_year"], by_course[guessed]["term"]) == (2026, "第1クォーター")
    assert by_course[guessed]["term_estimated"] is True
    assert {(r["academic_year"], r["term"], r["term_estimated"]): r["bytes"] for r in report["by_term"]} == {
        (2025, "前期", False): 200,
        (2026, "第1クォーター", True): 106,
    }
    assert {row["ext"]: row["files"] for row in report["by_kind"]} == {".pdf": 4, ".txt": 1}
    assert report["duplicates"] == {
        "groups": 2,
        "redundant_bytes": 150,
        "orphan_identical": {"files": 1, "bytes": 50},
    }
    assert report["orphans"] == {"files": 2, "bytes": 56}
    assert report["logs"] == {"files": 1, "bytes": 5}
    assert report["tables"]["courses"] == 2 and report["tables"]["attachments"] == 3
    assert set(report["db"]) == {"bytes", "wal_bytes", "page_count", "freelist_count"}
    assert report["db"]["bytes"] > 0 and report["db"]["page_count"] > 0


def test_report_on_an_empty_install_creates_nothing(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'[paths]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    fresh = load_settings(config, root=tmp_path)

    report = storage.storage_report(fresh)

    assert report["cache"] == {"bytes": 0, "files": 0}
    assert report["tables"] == {} and report["db"]["bytes"] == 0
    assert not fresh.paths.db_path.exists()  # a plain look must not create the database


def test_the_cache_walk_does_not_follow_or_count_symlinks(settings, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.bin").write_bytes(b"x" * 1000)
    make_symlink(settings.paths.cache_dir / "link", outside, target_is_directory=True)
    make_symlink(settings.paths.cache_dir / "file-link", outside / "big.bin")

    assert storage.storage_report(settings)["cache"] == {"bytes": 0, "files": 0}


# --- prune: nothing changes without --apply ------------------------------------------------------


def seed_everything(settings):
    """One of every trimmable thing, so a plan has something to say."""
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"K" * 64)
    add_file(settings, course, 2, "twin.pdf", b"K" * 64, reference=False)
    old_log = settings.paths.jobs_log_dir / ("a" * 32 + ".log")
    old_log.write_text("old", encoding="utf-8")
    set_mtime(old_log, 90)
    big = settings.paths.jobs_log_dir / "scheduler.log"
    big.write_bytes(b"s" * (storage.LOG_ROTATE_BYTES + 1))
    with database(settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO sync_jobs(id, scope, status, finished_at) VALUES ('j-old', 'all', 'completed', ?)",
            (days_ago(60),),
        )
        conn.execute(
            "INSERT INTO scrape_log(source, status, run_at) VALUES ('beef', 'ok', ?), ('beef', 'ok', ?)",
            (days_ago(400), days_ago(200)),
        )
        conn.execute(
            "INSERT INTO item_revisions(source, source_id, change_type, detected_at) "
            "VALUES ('beef', 's', 'created', ?)",
            (days_ago(500),),
        )
        conn.commit()


def test_without_apply_neither_files_nor_database_change(settings):
    seed_everything(settings)
    cache_before = {p: p.stat().st_mtime_ns for p in settings.paths.cache_dir.rglob("*") if p.is_file()}
    before = snapshot(settings)

    payload, code = storage.prune(settings, orphans=True, logs=True, history=True, vacuum=True, now=NOW)

    assert code == 0 and payload["apply"] is False and payload["db_after"] is None
    plan = actions(payload)
    assert (plan["orphan_identical_files"]["count"], plan["orphan_identical_files"]["bytes"]) == (1, 64)
    assert plan["job_logs"]["count"] == 1 and plan["rotated_logs"]["count"] == 1
    assert (plan["sync_jobs"]["count"], plan["scrape_log"]["count"], plan["item_revisions"]["count"]) == (1, 1, 1)
    assert plan["vacuum"]["count"] == 1
    assert snapshot(settings) == before
    assert {p: p.stat().st_mtime_ns for p in settings.paths.cache_dir.rglob("*") if p.is_file()} == cache_before


def test_cli_without_apply_prints_the_plan_and_changes_nothing(settings, capsys, tmp_path):
    seed_everything(settings)
    before = snapshot(settings)
    config = tmp_path / "config.toml"

    assert cli.main(["--config", str(config), "--root", str(tmp_path), "storage", "prune"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["apply"] is False
    assert actions(payload)["orphan_identical_files"]["count"] == 1
    assert "vacuum" not in actions(payload)  # never implied
    assert snapshot(settings) == before


def test_cli_storage_prints_the_report(settings, capsys, tmp_path):
    seed_everything(settings)
    config = tmp_path / "config.toml"

    assert cli.main(["--config", str(config), "--root", str(tmp_path), "storage"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["cache"]["files"] == 2 and report["orphans"]["files"] == 1


# --- prune --orphans -----------------------------------------------------------------------------


def test_only_orphans_identical_to_a_referenced_file_are_deleted(settings):
    course = add_course(settings, "20263X0992001", "Course")
    kept = add_file(settings, course, 1, "kept.pdf", b"same bytes")
    twin = add_file(settings, course, 2, "twin.pdf", b"same bytes", reference=False)
    same_size = add_file(settings, course, 3, "other.pdf", b"diff bytes", reference=False)  # same length
    unique = add_file(settings, course, 4, "unique.pdf", b"nothing like it", reference=False)
    pair_a = add_file(settings, course, 5, "pair-a.pdf", b"only orphans", reference=False)
    pair_b = add_file(settings, course, 6, "pair-b.pdf", b"only orphans", reference=False)
    referenced_copy = add_file(settings, course, 7, "kept-copy.pdf", b"same bytes")

    payload, code = storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert code == 0 and payload["failed"] == []
    assert not twin.exists()
    for survivor in (kept, same_size, unique, pair_a, pair_b, referenced_copy):
        assert survivor.exists(), survivor.name
    assert actions(payload)["orphan_identical_files"] == {
        "kind": "orphan_identical_files",
        "count": 1,
        "bytes": len(b"same bytes"),
    }
    assert len(rows(settings, "attachments")) == 2  # the database is untouched


def test_an_orphan_that_changed_after_the_scan_is_kept_and_reported(settings):
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"same bytes")
    twin = add_file(settings, course, 2, "twin.pdf", b"same bytes", reference=False)
    with database(settings.paths.db_path, readonly=True) as conn:
        scan = storage.scan_cache(settings.paths.cache_dir, conn)
    (orphan, referenced), = scan.identical_orphans
    twin.write_bytes(b"edited later")

    error = storage._delete_identical_orphan(scan, orphan, referenced)

    assert error and "identical" in error
    assert twin.exists()


def test_a_referenced_file_is_never_deleted_even_when_it_is_a_duplicate(settings):
    course = add_course(settings, "20263X0992001", "Course")
    first = add_file(settings, course, 1, "a.pdf", b"dup")
    second = add_file(settings, course, 2, "b.pdf", b"dup")

    payload, _code = storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert first.exists() and second.exists()
    assert actions(payload)["orphan_identical_files"]["count"] == 0
    assert storage.storage_report(settings)["duplicates"]["redundant_bytes"] == 3  # shown only


def test_empty_files_are_never_treated_as_duplicates(settings):
    course = add_course(settings, "20263X0992001", "Course")
    empty_attachment = add_file(settings, course, 1, "empty.txt", b"")  # referenced, 0 bytes
    keep_marker = settings.paths.cache_dir / ".keep"
    keep_marker.write_bytes(b"")  # an unreferenced 0-byte file that is not a copy of anything

    payload, code = storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert code == 0 and payload["failed"] == []
    assert keep_marker.exists() and empty_attachment.exists()
    assert actions(payload)["orphan_identical_files"]["count"] == 0
    assert storage.storage_report(settings)["duplicates"]["groups"] == 0


def test_a_cache_file_outside_attachments_is_judged_by_content_not_by_folder(settings):
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"payload")
    stray = settings.paths.cache_dir / "stray.pdf"
    stray.write_bytes(b"payload")

    storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert not stray.exists()


def test_a_file_that_a_symlink_points_at_is_not_removed_through_the_link(settings, tmp_path):
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"payload")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"payload")
    make_symlink(settings.paths.cache_dir / "link.pdf", outside)

    storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert outside.exists() and (settings.paths.cache_dir / "link.pdf").is_symlink()


# --- prune --logs --------------------------------------------------------------------------------


def test_job_logs_are_judged_by_the_job_row_then_by_mtime(settings):
    logs = settings.paths.jobs_log_dir

    def make(name, *, mtime_days):
        path = logs / name
        path.write_text("log", encoding="utf-8")
        set_mtime(path, mtime_days)
        return path

    ended_long_ago = make("1" * 32 + ".log", mtime_days=1)  # row says 45 days: old although mtime is new
    ended_recently = make("2" * 32 + ".log", mtime_days=90)  # row says 2 days: new although mtime is old
    still_running = make("3" * 32 + ".log", mtime_days=90)  # no finished_at: not over yet
    no_row_old = make("4" * 32 + ".log", mtime_days=45)  # row gone (--history): mtime decides
    no_row_new = make("5" * 32 + ".log", mtime_days=5)
    odd_name = make("notes.log", mtime_days=400)  # not a job log: never deleted
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO sync_jobs(id, scope, status, finished_at) VALUES (?, 'all', 'completed', ?)",
            [("1" * 32, days_ago(45)), ("2" * 32, days_ago(2)), ("3" * 32, None)],
        )
        conn.commit()

    payload, code = storage.prune(settings, logs=True, apply=True, now=NOW)

    assert code == 0
    assert not ended_long_ago.exists() and not no_row_old.exists()
    for kept in (ended_recently, still_running, no_row_new, odd_name):
        assert kept.exists(), kept.name
    assert actions(payload)["job_logs"]["count"] == 2


def test_big_out_files_and_scheduler_log_move_to_dot_one_once(settings):
    logs = settings.paths.jobs_log_dir
    big_out = logs / "task.out"
    big_out.write_bytes(b"o" * (storage.LOG_ROTATE_BYTES + 10))
    small_out = logs / "small.out"
    small_out.write_bytes(b"o" * 10)
    scheduler = logs / "scheduler.log"
    scheduler.write_bytes(b"n" * (storage.LOG_ROTATE_BYTES + 1))
    (logs / "scheduler.log.1").write_bytes(b"previous generation")

    payload, _code = storage.prune(settings, logs=True, apply=True, now=NOW)

    assert not big_out.exists() and (logs / "task.out.1").stat().st_size == storage.LOG_ROTATE_BYTES + 10
    assert small_out.exists()
    assert not scheduler.exists() and (logs / "scheduler.log.1").stat().st_size == storage.LOG_ROTATE_BYTES + 1
    assert actions(payload)["rotated_logs"]["count"] == 2


def test_rotating_a_log_reports_only_the_space_the_overwritten_dot_one_frees(settings):
    logs = settings.paths.jobs_log_dir
    (logs / "task.out").write_bytes(b"o" * (storage.LOG_ROTATE_BYTES + 10))  # no .1 yet: frees nothing
    (logs / "scheduler.log").write_bytes(b"n" * (storage.LOG_ROTATE_BYTES + 1))
    (logs / "scheduler.log.1").write_bytes(b"previous generation")  # 19 bytes are overwritten

    plan, _ = storage.prune(settings, logs=True, now=NOW)
    assert actions(plan)["rotated_logs"] == {"kind": "rotated_logs", "count": 2, "bytes": len(b"previous generation")}

    payload, code = storage.prune(settings, logs=True, apply=True, now=NOW)

    assert code == 0
    assert actions(payload)["rotated_logs"] == {"kind": "rotated_logs", "count": 2, "bytes": len(b"previous generation")}
    assert (logs / "scheduler.log.1").stat().st_size == storage.LOG_ROTATE_BYTES + 1


# --- prune --history -----------------------------------------------------------------------------


def test_history_keeps_the_newest_and_the_newest_ok_scrape_log_per_source(settings):
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO scrape_log(id, source, status, run_at) VALUES (?, ?, ?, ?)",
            [
                (1, "beef", "ok", days_ago(400)),  # old, not the newest ok -> goes
                (2, "beef", "ok", days_ago(200)),  # newest ok -> stays although old
                (3, "beef", "error", days_ago(150)),  # newest row -> stays although old
                (4, "beef", "error", days_ago(160)),  # old error, neither newest -> goes
                (5, "csi", "error", days_ago(300)),  # the only row of its source -> stays
                (6, "uribo", "ok", days_ago(100)),  # old, but the newest ok and newest row -> stays
                (7, "uribo", "error", days_ago(95)),  # old; newest row -> stays
                (8, "uribo", "error", days_ago(120)),  # old, neither -> goes
            ],
        )
        conn.commit()

    payload, code = storage.prune(settings, history=True, apply=True, now=NOW)

    assert code == 0
    assert sorted(row["id"] for row in rows(settings, "scrape_log")) == [2, 3, 5, 6, 7]
    assert actions(payload)["scrape_log"]["count"] == 3


def test_a_newer_scrape_log_row_ends_the_protection_of_the_older_ones(settings):
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO scrape_log(id, source, status, run_at) VALUES (?, 'beef', ?, ?)",
            [(1, "ok", days_ago(200)), (2, "error", days_ago(150)), (3, "ok", days_ago(10))],
        )
        conn.commit()

    storage.prune(settings, history=True, apply=True, now=NOW)

    assert [row["id"] for row in rows(settings, "scrape_log")] == [3]


def test_history_removes_old_finished_jobs_and_old_revisions_only(settings):
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO sync_jobs(id, scope, status, finished_at) VALUES (?, 'all', ?, ?)",
            [
                ("old", "completed", days_ago(31)),
                ("recent", "completed", days_ago(29)),
                ("running", "running", None),
                ("old-zulu", "failed", (NOW - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")),
            ],
        )
        conn.executemany(
            "INSERT INTO item_revisions(source, source_id, change_type, detected_at) VALUES ('beef', ?, 'c', ?)",
            [("old", days_ago(366)), ("recent", days_ago(364))],
        )
        conn.commit()

    payload, _code = storage.prune(settings, history=True, apply=True, now=NOW)

    assert sorted(r["id"] for r in rows(settings, "sync_jobs")) == ["recent", "running"]
    assert [r["source_id"] for r in rows(settings, "item_revisions")] == ["recent"]
    assert actions(payload)["sync_jobs"]["count"] == 2


# --- the lock and VACUUM -------------------------------------------------------------------------


def test_apply_exits_2_and_changes_nothing_while_sync_lock_is_held(settings, capsys, tmp_path):
    seed_everything(settings)
    before = snapshot(settings)
    config = tmp_path / "config.toml"

    with FileLock(str(settings.paths.lock_path)):
        code = cli.main(
            ["--config", str(config), "--root", str(tmp_path), "storage", "prune", "--orphans", "--logs", "--history", "--apply"]
        )

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is True and "sync is running" in payload["reason"]
    assert snapshot(settings) == before
    assert len(list(settings.paths.cache_dir.rglob("twin.pdf"))) == 1


def test_apply_without_a_target_flag_changes_nothing_and_names_the_flags(settings, capsys, tmp_path):
    seed_everything(settings)
    before = snapshot(settings)
    config = tmp_path / "config.toml"

    code = cli.main(["--config", str(config), "--root", str(tmp_path), "storage", "prune", "--apply"])

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is True and payload["actions"] == []
    for flag in ("--orphans", "--logs", "--history"):
        assert flag in payload["reason"]
    assert snapshot(settings) == before
    assert len(list(settings.paths.cache_dir.rglob("twin.pdf"))) == 1


def test_apply_without_a_target_flag_is_refused_before_the_lock_is_taken(settings):
    with FileLock(str(settings.paths.lock_path)):
        payload, code = storage.prune(settings, apply=True, now=NOW)
    assert code == 2 and "--history" in payload["reason"] and "sync is running" not in payload["reason"]


def test_a_plan_without_a_target_flag_still_shows_orphans_logs_and_history(settings, capsys, tmp_path):
    seed_everything(settings)
    config = tmp_path / "config.toml"

    assert cli.main(["--config", str(config), "--root", str(tmp_path), "storage", "prune"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["apply"] is False and "refused" not in payload
    assert {"orphan_identical_files", "job_logs", "rotated_logs", "sync_jobs"} <= set(actions(payload))


def test_a_plan_without_apply_does_not_need_the_lock(settings):
    seed_everything(settings)
    with FileLock(str(settings.paths.lock_path)):
        _payload, code = storage.prune(settings, now=NOW)
    assert code == 0


def test_apply_releases_the_lock_when_it_is_done(settings):
    storage.prune(settings, orphans=True, logs=True, history=True, apply=True, now=NOW)
    with FileLock(str(settings.paths.lock_path)).acquire(timeout=0):
        pass


def test_vacuum_reports_the_size_before_and_after(settings):
    padding = "x" * 2000
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO item_revisions(source, source_id, change_type, before_json, detected_at) "
            "VALUES ('beef', ?, 'c', ?, ?)",
            [(str(n), padding, days_ago(500)) for n in range(400)],
        )
        conn.commit()

    plan, _ = storage.prune(settings, history=True, vacuum=True, now=NOW)
    assert plan["db_after"] is None
    assert plan["db_before"]["bytes"] > 0

    payload, code = storage.prune(settings, history=True, vacuum=True, apply=True, now=NOW)

    assert code == 0 and payload["failed"] == []
    before, after = payload["db_before"], payload["db_after"]
    assert before["bytes"] > 500_000
    assert after["bytes"] < before["bytes"] // 2
    assert after["freelist_count"] == 0 and after["wal_bytes"] == 0
    assert actions(payload)["item_revisions"]["count"] == 400
    assert actions(payload)["vacuum"]["bytes"] == before["bytes"] + before["wal_bytes"] - after["bytes"]
    assert sqlite3.connect(settings.paths.db_path).execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_choosing_nothing_selects_orphans_logs_and_history_but_not_vacuum(settings):
    seed_everything(settings)

    payload, _code = storage.prune(settings, now=NOW)

    assert set(actions(payload)) == {
        "orphan_identical_files", "job_logs", "rotated_logs", "sync_jobs", "scrape_log", "item_revisions",
    }


def test_choosing_only_vacuum_leaves_files_and_rows_alone(settings):
    seed_everything(settings)
    before = snapshot(settings)

    payload, _code = storage.prune(settings, vacuum=True, apply=True, now=NOW)

    assert set(actions(payload)) == {"vacuum"}
    files, tables = snapshot(settings)
    assert tables == before[1]
    assert {k: v for k, v in files.items() if not k.startswith("uribo.db")} == {
        k: v for k, v in before[0].items() if not k.startswith("uribo.db")
    }


def test_storage_never_links_files():
    source = Path(storage.__file__).read_text(encoding="utf-8")
    assert "os.link" not in source and "hardlink" not in source


# --- archive / restore ---------------------------------------------------------------------------

BEFORE = "2025H2"  # moves everything up to and including 2025 前期


@pytest.fixture
def archive_dir(tmp_path):
    return tmp_path / "archive"


def set_available(settings, course_id, available):
    with database(settings.paths.db_path) as conn:
        conn.execute("UPDATE courses SET available=? WHERE id=?", (available, course_id))
        conn.commit()


def add_old_course(settings, idnumber="x-old", name="Old course", *, year=2024, term="前期", available=0):
    course = add_course(settings, idnumber, name, academic_year=year, term=term)
    set_available(settings, course, available)
    return course


def add_text(settings, attachment_id, text):
    with database(settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO document_pages(attachment_id, page_number, text, extraction_method, char_count) "
            "VALUES (?, 1, ?, 'native', ?)",
            (attachment_id, text, len(text)),
        )
        conn.commit()


def local_path(settings, attachment_id):
    return rows(settings, "attachments", f"id={attachment_id}")[0]["local_path"]


def read_text(settings, attachment_id):
    from uribo_mcp.repository import Repository

    with database(settings.paths.db_path, readonly=True) as conn:
        pages = Repository(conn).read_document(attachment_id)["pages"]
    return "".join(page["text"] for page in pages)


def archived_course_ids(payload):
    return {row["course_id"] for row in payload["courses"]}


def cache_snapshot(settings):
    return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in settings.paths.cache_dir.rglob("*") if p.is_file()}


def test_archive_without_apply_shows_the_plan_and_changes_nothing(settings, archive_dir):
    course = add_old_course(settings)
    add_file(settings, course, 1, "slides.pdf", b"S" * 40)
    add_file(settings, course, 2, "notes.txt", b"N" * 10)
    before = snapshot(settings)
    cache_before = cache_snapshot(settings)

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, now=NOW)

    assert code == 0 and payload["apply"] is False and payload["cutoff"] == BEFORE
    assert (payload["files"], payload["bytes"], payload["moved"], payload["failed"]) == (2, 50, 0, [])
    (row,) = payload["courses"]
    assert (row["course_id"], row["course_name"], row["files"], row["bytes"]) == (course, "Old course", 2, 50)
    assert (row["academic_year"], row["term"], row["term_estimated"]) == (2024, "前期", False)
    assert snapshot(settings) == before
    assert cache_snapshot(settings) == cache_before
    assert not archive_dir.exists()  # not even the folder is made


def test_archive_cli_without_apply_prints_the_plan_and_changes_nothing(settings, archive_dir, capsys, tmp_path):
    course = add_old_course(settings)
    add_file(settings, course, 1, "slides.pdf", b"S" * 40)
    before = snapshot(settings)
    config = tmp_path / "config.toml"
    base = ["--config", str(config), "--root", str(tmp_path), "storage"]

    assert cli.main([*base, "archive", "--before", BEFORE, "--to", str(archive_dir)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["apply"] is False and payload["files"] == 1 and payload["moved"] == 0
    assert snapshot(settings) == before and not archive_dir.exists()

    assert cli.main([*base, "restore", "--from", str(archive_dir)]) == 2  # nothing there to restore
    assert "archive-manifest.json" in json.loads(capsys.readouterr().out)["reason"]


def test_archive_leaves_courses_that_are_still_available(settings, archive_dir):
    live = add_old_course(settings, "x-live", "Live", available=1)
    old = add_old_course(settings, "x-gone", "Gone", available=0)
    kept = add_file(settings, live, 1, "live.pdf", b"live")
    moved = add_file(settings, old, 2, "gone.pdf", b"gone")

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 0 and archived_course_ids(payload) == {old}
    assert kept.exists() and not moved.exists()
    assert local_path(settings, 1) == str(kept)
    assert payload["excluded_courses"] == {"available": 1}


@pytest.mark.parametrize(
    ("year", "term", "archived"),
    [
        (2024, "後期", True),
        (2025, "前期", True),
        (2025, "第1クォーター", True),
        (2025, "第２クォーター", True),  # full-width digit
        (2025, "後期", False),  # the cut-off term itself is kept: "before" is strict
        (2025, "第3クォーター", False),
        (2025, "第4クォーター", False),
        (2026, "前期", False),  # newer than the cut-off
        (2024, "通年", False),  # no half: unknown
        (2024, "集中", False),
        (2024, None, False),
        (None, "前期", False),
    ],
)
def test_archive_picks_only_terms_strictly_before_the_cutoff(settings, archive_dir, year, term, archived):
    course = add_old_course(settings, "x-case", "Case", year=year, term=term)
    add_file(settings, course, 1, "a.pdf", b"payload")

    payload, _code = storage.archive(settings, before=BEFORE, to=archive_dir, now=NOW)

    assert (course in archived_course_ids(payload)) is archived


def test_archive_never_takes_a_course_whose_term_is_unknown(settings, archive_dir):
    odd_id = add_old_course(settings, "2026_3X004", "Odd id", year=None, term=None)
    short_id = add_old_course(settings, "26", "Short id", year=None, term=None)
    for number, course in enumerate((odd_id, short_id), start=1):
        add_file(settings, course, number, "a.pdf", b"payload")
    unknown_before = snapshot(settings)

    payload, code = storage.archive(settings, before="2099H2", to=archive_dir, apply=True, now=NOW)

    assert code == 0 and payload["courses"] == [] and payload["files"] == 0
    assert payload["excluded_courses"] == {"term_unknown": 2}
    assert snapshot(settings) == unknown_before and not archive_dir.exists()


def test_archive_includes_a_term_guessed_from_the_idnumber_and_says_so(settings, archive_dir):
    guessed_old = add_old_course(settings, "20243X0992001", "Guessed old", year=None, term=None)  # 2024 後期
    guessed_new = add_old_course(settings, "20263X0992001", "Guessed new", year=None, term=None)  # 2026 第1Q
    add_file(settings, guessed_old, 1, "a.pdf", b"aaa")
    add_file(settings, guessed_new, 2, "b.pdf", b"bbb")

    payload, _code = storage.archive(settings, before=BEFORE, to=archive_dir, now=NOW)

    (row,) = payload["courses"]
    assert row["course_id"] == guessed_old
    assert (row["academic_year"], row["term"], row["term_estimated"]) == (2024, "後期", True)
    assert payload["excluded_courses"] == {"not_older": 1}


def test_archive_moves_the_files_but_read_document_still_reads_the_text(settings, archive_dir):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    add_text(settings, 1, "extracted slide text")

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 0 and payload["failed"] == [] and (payload["moved"], payload["files"]) == (1, 1)
    assert not original.exists()
    moved = Path(local_path(settings, 1))
    assert moved != original and archive_dir.resolve() in moved.parents
    assert moved.read_bytes() == b"%PDF slides"
    assert read_text(settings, 1) == "extracted slide text"
    entry = json.loads((archive_dir / "archive-manifest.json").read_text(encoding="utf-8"))["entries"]["1"]
    assert entry["sha256"] == hashlib.sha256(b"%PDF slides").hexdigest()
    assert entry["original_rel"] == original.resolve().relative_to(settings.paths.cache_dir.resolve()).as_posix()
    assert storage.storage_report(settings)["cache"] == {"bytes": 0, "files": 0}


def test_archive_to_a_relative_folder_stores_an_absolute_path_that_survives_a_cd(settings, tmp_path, monkeypatch):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    add_text(settings, 1, "extracted slide text")
    here = tmp_path / "here"
    elsewhere = tmp_path / "elsewhere"
    here.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(here)

    payload, code = storage.archive(settings, before=BEFORE, to=Path("archive-2024"), apply=True, now=NOW)

    assert code == 0 and payload["failed"] == [] and payload["moved"] == 1
    stored = Path(local_path(settings, 1))
    assert stored.is_absolute() and stored == (here / "archive-2024").resolve() / "files" / "1" / "slides.pdf"
    monkeypatch.chdir(elsewhere)  # the server and the CLI may run from any working directory
    assert stored.read_bytes() == b"%PDF slides" and read_text(settings, 1) == "extracted slide text"

    restored, restore_code = storage.restore(settings, source=here / "archive-2024", apply=True)
    assert restore_code == 0 and restored["moved"] == 1 and original.read_bytes() == b"%PDF slides"


def test_archive_keeps_the_original_when_the_copy_does_not_match(settings, archive_dir, monkeypatch):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"the real bytes")

    def bad_copy(source, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"corrupted on the way")

    monkeypatch.setattr(storage, "_copy_file", bad_copy)

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 1 and payload["moved"] == 0
    (failure,) = payload["failed"]
    assert failure["attachment_id"] == 1 and "sha256" in failure["error"]
    assert original.read_bytes() == b"the real bytes"
    assert local_path(settings, 1) == str(original)
    assert not list(archive_dir.rglob("slides.pdf"))  # the bad copy is cleaned up
    manifest = archive_dir / "archive-manifest.json"
    assert not manifest.exists() or json.loads(manifest.read_text(encoding="utf-8"))["entries"] == {}


def test_archive_puts_everything_back_when_the_original_cannot_be_removed(settings, archive_dir, monkeypatch):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"stuck")
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == original.resolve():
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 1 and "could not be removed" in payload["failed"][0]["error"]
    assert original.read_bytes() == b"stuck" and local_path(settings, 1) == str(original)
    assert not list(archive_dir.rglob("slides.pdf"))
    assert json.loads((archive_dir / "archive-manifest.json").read_text(encoding="utf-8"))["entries"] == {}


def test_archive_a_failure_on_one_file_does_not_stop_the_others(settings, archive_dir, monkeypatch):
    course = add_old_course(settings)
    first = add_file(settings, course, 1, "a.pdf", b"first")
    second = add_file(settings, course, 2, "b.pdf", b"second")
    real_copy = storage._copy_file

    def flaky_copy(source, destination):
        if source.name == "a.pdf":
            raise OSError("disk full")
        real_copy(source, destination)

    monkeypatch.setattr(storage, "_copy_file", flaky_copy)

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 1 and payload["moved"] == 1
    assert first.exists() and not second.exists()
    assert [f["attachment_id"] for f in payload["failed"]] == [1]


def test_restore_puts_the_file_back_at_its_original_path(settings, archive_dir):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    assert not original.exists()

    plan, plan_code = storage.restore(settings, source=archive_dir)
    assert plan_code == 0 and plan["apply"] is False and (plan["files"], plan["bytes"], plan["moved"]) == (1, 11, 0)
    assert plan["courses"] == [{"course_id": course, "course_name": "Old course", "files": 1, "bytes": 11}]
    assert not original.exists()  # a plan changes nothing

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 0 and payload["failed"] == [] and payload["moved"] == 1
    assert original.read_bytes() == b"%PDF slides"
    assert local_path(settings, 1) == str(original.resolve())
    assert not list(archive_dir.rglob("slides.pdf"))
    assert json.loads((archive_dir / "archive-manifest.json").read_text(encoding="utf-8"))["entries"] == {}
    assert storage.storage_report(settings)["cache"] == {"bytes": 11, "files": 1}


def test_restore_still_works_after_the_same_attachment_was_upserted(settings, archive_dir):
    from uribo_mcp.repository import Repository

    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    with database(settings.paths.db_path) as conn:
        conn.execute("UPDATE attachments SET metadata_json='{\"keep\": true}' WHERE id=1")
        conn.commit()
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    with database(settings.paths.db_path) as conn:  # the next sync replaces metadata_json wholesale
        result = Repository(conn).upsert_attachment(
            {"course_id": course, "stable_key": "k1", "file_name": "slides.pdf", "metadata": {"fresh": 1}}
        )
    assert result.id == 1 and "metadata_json" in result.changed_fields
    row = rows(settings, "attachments", "id=1")[0]
    assert json.loads(row["metadata_json"]) == {"fresh": 1} and "archive" not in row["metadata_json"]
    assert row["available"] == 1
    assert row["local_path"] != str(original)  # upsert does not bring the path back

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 0 and payload["moved"] == 1
    assert original.read_bytes() == b"%PDF slides"
    assert local_path(settings, 1) == str(original.resolve())


def test_restore_does_not_touch_anything_when_the_archived_copy_changed(settings, archive_dir):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    (archived,) = archive_dir.rglob("slides.pdf")
    archived.write_bytes(b"damaged")
    archived_path = local_path(settings, 1)

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 1 and payload["moved"] == 0 and "sha256" in payload["failed"][0]["error"]
    assert not original.exists() and archived.read_bytes() == b"damaged"
    assert local_path(settings, 1) == archived_path
    assert "1" in json.loads((archive_dir / "archive-manifest.json").read_text(encoding="utf-8"))["entries"]


def test_restore_will_not_overwrite_a_different_file_at_the_original_path(settings, archive_dir):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"downloaded again, newer")

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 1 and "different file" in payload["failed"][0]["error"]
    assert original.read_bytes() == b"downloaded again, newer"
    assert list(archive_dir.rglob("slides.pdf"))


def test_restore_refuses_manifest_paths_that_leave_the_folders(settings, archive_dir, tmp_path):
    course = add_old_course(settings)
    add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    manifest_path = archive_dir / "archive-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entries"]["1"]["original_rel"] = "../../escaped.pdf"
    manifest["entries"]["1"]["archived_rel"] = "/etc/hosts"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 1 and payload["moved"] == 0 and "malformed" in payload["failed"][0]["error"]
    assert not (tmp_path / "escaped.pdf").exists() and not (settings.paths.data_dir.parent / "escaped.pdf").exists()


@pytest.mark.parametrize("field", ["archived_rel", "original_rel"])
@pytest.mark.parametrize("value", ["files\\1\\slides.pdf", "..\\..\\escaped.pdf", "a/b\\c.pdf"])
def test_restore_refuses_manifest_paths_with_a_backslash(settings, archive_dir, field, value):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    manifest_path = archive_dir / "archive-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entries"]["1"][field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 1 and payload["moved"] == 0 and "malformed" in payload["failed"][0]["error"]
    assert not original.exists() and Path(local_path(settings, 1)).is_file()  # still archived, untouched


def test_restore_reads_the_manifest_only_after_it_holds_the_sync_lock(settings, archive_dir, monkeypatch):
    from filelock import Timeout

    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    real_load = storage._load_manifest
    lock_was_held: list[bool] = []

    def spy(directory):
        probe = FileLock(str(settings.paths.lock_path))
        try:
            probe.acquire(timeout=0)
        except Timeout:
            lock_was_held.append(True)
        else:
            probe.release()
            lock_was_held.append(False)
        return real_load(directory)

    monkeypatch.setattr(storage, "_load_manifest", spy)

    payload, code = storage.restore(settings, source=archive_dir, apply=True)

    assert code == 0 and payload["moved"] == 1 and original.exists()
    assert lock_was_held == [True]


def test_archive_twice_into_the_same_folder_keeps_the_earlier_records(settings, archive_dir):
    first = add_old_course(settings, "x-first", "First")
    add_file(settings, first, 1, "a.pdf", b"aaa")
    storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)
    second = add_old_course(settings, "x-second", "Second", year=2023)
    add_file(settings, second, 2, "b.pdf", b"bbb")

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 0 and archived_course_ids(payload) == {second}  # the first is already outside the cache
    manifest = json.loads((archive_dir / "archive-manifest.json").read_text(encoding="utf-8"))
    assert sorted(manifest["entries"]) == ["1", "2"]

    restored, restore_code = storage.restore(settings, source=archive_dir, apply=True)
    assert restore_code == 0 and restored["moved"] == 2 and restored["files"] == 2


def test_archive_and_restore_exit_2_and_change_nothing_while_sync_lock_is_held(settings, archive_dir, capsys, tmp_path):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"%PDF slides")
    config = tmp_path / "config.toml"
    base = ["--config", str(config), "--root", str(tmp_path), "storage"]
    before = snapshot(settings)

    with FileLock(str(settings.paths.lock_path)):
        code = cli.main([*base, "archive", "--before", BEFORE, "--to", str(archive_dir), "--apply"])

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is True and "sync is running" in payload["reason"]
    assert original.exists() and snapshot(settings) == before and not archive_dir.exists()

    assert cli.main([*base, "archive", "--before", BEFORE, "--to", str(archive_dir), "--apply"]) == 0
    capsys.readouterr()
    with FileLock(str(settings.paths.lock_path)):
        assert cli.main([*base, "restore", "--from", str(archive_dir), "--apply"]) == 2
    assert not original.exists()  # still archived
    capsys.readouterr()
    assert cli.main([*base, "restore", "--from", str(archive_dir), "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["moved"] == 1 and original.exists()


def test_archive_refuses_a_bad_cutoff_or_a_folder_inside_the_cache(settings):
    course = add_old_course(settings)
    original = add_file(settings, course, 1, "slides.pdf", b"x")
    for bad in ("2025", "2025H3", "H1", "2025-H1", "前期"):
        payload, code = storage.archive(settings, before=bad, to=settings.paths.data_dir.parent / "out", apply=True)
        assert code == 2 and payload["refused"] is True, bad
    payload, code = storage.archive(settings, before=BEFORE, to=settings.paths.cache_dir / "inside", apply=True)
    assert code == 2 and "outside the cache" in payload["reason"]
    assert original.exists() and not (settings.paths.cache_dir / "inside").exists()


def test_archive_leaves_symlinks_and_files_outside_the_cache_alone(settings, archive_dir, tmp_path):
    course = add_old_course(settings)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"not in the cache")
    link = settings.paths.cache_dir / "attachments" / str(course) / "link.pdf"
    link.parent.mkdir(parents=True)
    make_symlink(link, outside)
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO attachments(id, course_id, stable_key, file_name, local_path) VALUES (?, ?, ?, ?, ?)",
            [(1, course, "k1", "outside.pdf", str(outside)), (2, course, "k2", "link.pdf", str(link))],
        )
        conn.commit()

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 0 and payload["files"] == 0 and payload["moved"] == 0
    assert outside.exists() and link.is_symlink()


def test_archive_skips_a_file_that_two_attachments_share(settings, archive_dir):
    course = add_old_course(settings)
    shared = add_file(settings, course, 1, "shared.pdf", b"shared")
    with database(settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO attachments(id, course_id, stable_key, file_name, local_path) VALUES (2, ?, 'k2', 'shared.pdf', ?)",
            (course, str(shared)),
        )
        conn.commit()

    payload, code = storage.archive(settings, before=BEFORE, to=archive_dir, apply=True, now=NOW)

    assert code == 1 and payload["moved"] == 0 and {f["kind"] for f in payload["failed"]} == {"shared_file"}
    assert shared.read_bytes() == b"shared"


# --- the syllabus' 開講区分 is the second source of a term (D6, RW3 S7) ---------------------------


def add_coded_course(settings, idnumber, name, code, *, year, syllabus_term, available=1, status=200):
    """A course with no term of its own and a public syllabus that names one."""
    with database(settings.paths.db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO courses(source, idnumber, course_name, academic_year, term, course_code, available) "
            "VALUES ('beef', ?, ?, ?, NULL, ?, ?)",
            (idnumber, name, year, code, available),
        )
        conn.execute(
            "INSERT INTO syllabi(academic_year, shozoku_code, course_code, http_status, fields_json) "
            "VALUES (?, '15', ?, ?, ?)",
            (year, code, status, json.dumps({"fields": {"開講区分": syllabus_term}}, ensure_ascii=False)),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def test_report_takes_the_term_from_the_syllabus_before_the_idnumber(settings):
    # The idnumber would be read as 2026 前期; the syllabus says 後期 and is not an estimate.
    course = add_coded_course(settings, "20263X9991001", "Syl", "3X999", year=2026, syllabus_term="後期")
    add_file(settings, course, 1, "a.pdf", b"A" * 10)

    report = storage.storage_report(settings)

    (row,) = report["by_course"]
    assert (row["academic_year"], row["term"], row["term_estimated"]) == (2026, "後期", False)
    assert [(r["academic_year"], r["term"], r["term_estimated"]) for r in report["by_term"]] == [(2026, "後期", False)]


def test_archive_judges_the_term_by_the_syllabus_too(settings, archive_dir):
    old = add_coded_course(
        settings, "x-old", "Old by syllabus", "3X998", year=2024, syllabus_term="前期", available=0
    )
    unfetched = add_coded_course(
        settings, "x-404", "No syllabus", "3X997", year=2024, syllabus_term="前期", available=0, status=404
    )
    with database(settings.paths.db_path) as conn:  # a 404 page holds no fields
        conn.execute("UPDATE syllabi SET fields_json='{}' WHERE course_code='3X997'")
        conn.commit()
    add_file(settings, old, 1, "a.pdf", b"aaa")
    add_file(settings, unfetched, 2, "b.pdf", b"bbb")

    payload, _code = storage.archive(settings, before=BEFORE, to=archive_dir, now=NOW)

    (row,) = payload["courses"]
    assert row["course_id"] == old
    assert (row["academic_year"], row["term"], row["term_estimated"]) == (2024, "前期", False)
    assert payload["excluded_courses"] == {"term_unknown": 1}
