from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.legacy.beef import parse_timetable
from uribo_mcp.models import CourseRecord, ItemRecord
from uribo_mcp.repository import Repository
from uribo_mcp.sync import _sync_beef, synchronize

BROKEN_TIMETABLE_HTML = "<html><body>temporary error</body></html>"

EMPTY_TIMETABLE_HTML = """
<html><body>
  <select id="kikanCd"><option value="1" selected>1Q</option></select>
  <div class="div-table-data-row">
    <div class="div-table-colomn-period">1</div>
    <div class="1-yobicol"></div>
    <div class="2-yobicol"></div>
  </div>
</body></html>
"""

VALID_TIMETABLE_HTML = """
<html><body>
  <select id="kikanCd"><option value="1" selected>1Q</option></select>
  <div class="div-table-data-row">
    <div class="div-table-colomn-period">1</div>
    <div class="1-yobicol">
      <div class="clearfix">
        <div class="divTableCellHeader" id="20261A0001">3X001 線形代数</div>
        <div class="div-table-cell-info">B101</div>
      </div>
    </div>
  </div>
</body></html>
"""


class _FakeDriver:
    current_url = "https://beefplus.center.kobe-u.ac.jp/lms/timetable"
    page_source = ""

    def get(self, url: str) -> None:
        return None


class _FakeClient:
    def configure_announcement_form(self, html: str) -> dict[str, str]:
        return {}


def _seed_beef_state(settings) -> None:
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        course = repository.upsert_course(
            CourseRecord(
                source="beef",
                idnumber="20261A0001",
                course_name="線形代数",
                source_url="https://beefplus.center.kobe-u.ac.jp/lms/course?idnumber=20261A0001",
            )
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="assignment/20261A0001/10",
                category="assignment",
                title="レポート1",
                course_name="線形代数",
                course_id=course.id,
            )
        )
        conn.execute(
            """INSERT INTO timetable(day_of_week, period, course_name, room, quarter, idnumber)
               VALUES (1, 1, '線形代数', 'B101', '1Q', '20261A0001')"""
        )
        conn.commit()


def _db_snapshot(settings) -> dict[str, list[tuple]]:
    with database(settings.paths.db_path, readonly=True) as conn:
        courses = [
            tuple(row)
            for row in conn.execute(
                "SELECT source, idnumber, course_name, available FROM courses ORDER BY id"
            ).fetchall()
        ]
        items = [
            tuple(row)
            for row in conn.execute(
                "SELECT source, source_id, title, available FROM items ORDER BY id"
            ).fetchall()
        ]
        timetable = [
            tuple(row)
            for row in conn.execute(
                "SELECT day_of_week, period, course_name, room, quarter, idnumber FROM timetable ORDER BY id"
            ).fetchall()
        ]
    return {"courses": courses, "items": items, "timetable": timetable}


def _patch_beef_live(monkeypatch, *, timetable_html: str) -> None:
    @contextmanager
    def fake_authenticated_lms(*args, **kwargs):
        yield _FakeDriver(), _FakeClient()

    def fake_fetch_pages(driver, urls, *, logged_in=None):
        return {
            "timetable": timetable_html,
            "task": "<html><body><div id='taskList'></div></body></html>",
            "information": "<html><body></body></html>",
            "updateinfo": "<html><body></body></html>",
        }

    monkeypatch.setattr("uribo_mcp.live.authenticated_lms", fake_authenticated_lms)
    monkeypatch.setattr("uribo_mcp.legacy.beef.fetch_pages", fake_fetch_pages)


def test_parse_timetable_raises_when_grid_is_missing() -> None:
    with pytest.raises(ValueError, match="BEEF\\+ timetable page has no timetable grid"):
        parse_timetable(BROKEN_TIMETABLE_HTML)


def test_parse_timetable_returns_empty_list_for_empty_grid_rows() -> None:
    assert parse_timetable(EMPTY_TIMETABLE_HTML) == []


def test_parse_timetable_parses_course_cells() -> None:
    assert parse_timetable(VALID_TIMETABLE_HTML) == [
        {
            "day_of_week": 1,
            "period": 1,
            "course_name": "線形代数",
            "room": "B101",
            "quarter": "1Q",
            "idnumber": "20261A0001",
        }
    ]


def test_sync_beef_broken_timetable_raises_and_preserves_database(
    tmp_path: Path, monkeypatch
) -> None:
    settings = load_settings(root=tmp_path)
    _seed_beef_state(settings)
    before = _db_snapshot(settings)
    _patch_beef_live(monkeypatch, timetable_html=BROKEN_TIMETABLE_HTML)

    with pytest.raises(ValueError, match="BEEF\\+ timetable page has no timetable grid"):
        _sync_beef(settings)

    assert _db_snapshot(settings) == before


def test_synchronize_records_beef_error_and_continues_other_sources(
    tmp_path: Path, monkeypatch
) -> None:
    base = load_settings(root=tmp_path)
    settings = replace(
        base,
        sync=replace(
            base.sync,
            enabled_sources=("beef", "csi"),
            source_interval_seconds=0.0,
        ),
    )
    _seed_beef_state(settings)
    before = _db_snapshot(settings)
    _patch_beef_live(monkeypatch, timetable_html=BROKEN_TIMETABLE_HTML)
    monkeypatch.setattr("uribo_mcp.legacy.csi.fetch_html", lambda *args, **kwargs: "<html></html>")

    result = synchronize(settings, scope="all")

    assert result["beef"]["status"] == "error"
    assert "ValueError" in result["beef"]["error"]
    assert "no timetable grid" in result["beef"]["error"]
    assert result["csi"]["status"] == "ok"
    assert _db_snapshot(settings) == before
    with database(settings.paths.db_path, readonly=True) as conn:
        log = conn.execute(
            "SELECT status, error_message FROM scrape_log WHERE source='beef' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert log is not None
    assert log["status"] == "error"
    assert "no timetable grid" in log["error_message"]
