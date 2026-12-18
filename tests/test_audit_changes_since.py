from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from uribo_mcp.config import Settings, load_settings
from uribo_mcp.db import database
from uribo_mcp.models import CourseRecord, ItemRecord
from uribo_mcp.repository import Repository
from uribo_mcp.server import build_server


def _seed_revision(tmp_path: Path, *, detected_at: str) -> Settings:
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="解析学")
        )
        result = repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="第1回資料",
                course_name="解析学",
                course_id=course.id,
            )
        )
        connection.execute(
            "UPDATE item_revisions SET detected_at=? WHERE id=?",
            (detected_at, result.revision_id),
        )
        connection.commit()
    return settings


def _call_get_changes(settings: Settings, **arguments: object) -> dict:
    server = build_server(settings)

    async def run() -> dict:
        return (await server.call_tool("get_changes", arguments))[1]

    return asyncio.run(run())


@pytest.mark.parametrize(
    "since",
    [
        "2026-12-17T00:00:00+09:00",
        "2026-12-17",
        "2026-12-16T15:00:00Z",
        "2026-12-17T00:00:00",
        "2026-12-16T15:30:00Z",
        "2026-12-16T15:30:00.000Z",
        "2026-12-16T15:29:59.500Z",
        "",
        None,
    ],
)
def test_get_changes_since_matches_utc_detected_at(tmp_path: Path, since: str | None) -> None:
    settings = _seed_revision(tmp_path, detected_at="2026-12-16 15:30:00")
    result = _call_get_changes(settings, since=since)
    assert result["found"] is True
    assert result["count"] == 1
    assert result["changes"][0]["detected_at"] == "2026-12-16 15:30:00"


@pytest.mark.parametrize(
    "since",
    [
        "2026-12-17T01:00:00+09:00",
        "2026-12-17T01:00:00",
        "2026-12-16T15:30:01Z",
        "2026-12-16T15:30:00.500Z",
        "2026-12-16T15:30:00.000001Z",
    ],
)
def test_get_changes_since_excludes_older_detected_at(tmp_path: Path, since: str) -> None:
    settings = _seed_revision(tmp_path, detected_at="2026-12-16 15:30:00")
    result = _call_get_changes(settings, since=since)
    assert result["found"] is True
    assert result["count"] == 0
    assert result["changes"] == []


@pytest.mark.parametrize(
    "since",
    [
        "bogus",
        "2026-13-45",
        "0001-01-01T00:00:00+09:00",
        "9999-12-31T23:59:59.500Z",
    ],
)
def test_get_changes_since_rejects_invalid_iso_values(tmp_path: Path, since: str) -> None:
    settings = _seed_revision(tmp_path, detected_at="2026-12-16 15:30:00")
    with pytest.raises(ToolError, match="since must be an ISO 8601 date or datetime") as exc_info:
        _call_get_changes(settings, since=since)
    assert isinstance(exc_info.value.__cause__, ValueError)
