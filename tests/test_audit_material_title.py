from __future__ import annotations

import json
from pathlib import Path

from uribo_mcp.config import load_settings
from uribo_mcp.course.client import DownloadedFile
from uribo_mcp.course.parser import parse_course_page
from uribo_mcp.db import database
from uribo_mcp.ingest import CourseIngestor
from uribo_mcp.models import CourseRecord, ItemRecord
from uribo_mcp.repository import TRACKED_ITEM_FIELDS, Repository

HIDDEN_FIELDS_MATERIAL_HTML = """
<h1 class="course-title">物理数学</h1>
<div class="course-result-list materialCss" data-content-id="300507">
  <div class="course-view-material-file-name">
    <label class="material-file-name fileDownload">2026_物理数学_11.pdf</label>
    <span class="fileName" style="display:none">2026_物理数学_11.pdf</span>
    <span class="objectName" style="display:none">2026/77/33/obj11</span>
    <span class="scanStatus" style="display:none">1</span>
    <span class="resource_Id" style="display:none">300507</span>
    <span class="openEndDate" style="display:none">2027-03-31 23:59:00.0</span>
    <input type="hidden" id="dlMaterialId" value="131923">
  </div>
</div>
"""

EXPECTED_LEGACY_TITLE = (
    "2026_物理数学_11.pdf 2026_物理数学_11.pdf 2026/77/33/obj11 1 300507 2027-03-31 23:59:00.0"
)


class _MaterialClient:
    base_url = "https://beefplus.center.kobe-u.ac.jp"

    def __init__(self, html: str) -> None:
        self.html = html

    def fetch_course(self, idnumber: str) -> str:
        return self.html

    def fetch_assignment_detail(self, url: str) -> str:
        raise AssertionError("not expected")

    def fetch_announcement_detail(self, **kwargs) -> str:
        raise AssertionError("not expected")

    def download_attachment(
        self, attachment, *, destination_dir: Path, max_bytes: int
    ) -> DownloadedFile:
        destination_dir.mkdir(parents=True, exist_ok=True)
        path = destination_dir / "notes.txt"
        path.write_text("material body", encoding="utf-8")
        return DownloadedFile(
            path=path,
            file_name="notes.txt",
            media_type="text/plain",
            size_bytes=path.stat().st_size,
            response_url="https://beefplus.center.kobe-u.ac.jp/lms/course/material/setfiledown/notes",
        )


def test_parse_course_page_strips_hidden_fields_from_material_title() -> None:
    page = parse_course_page(HIDDEN_FIELDS_MATERIAL_HTML, idnumber="C1")
    assert len(page["contents"]) == 1
    content = page["contents"][0]
    assert content["category"] == "material"
    assert content["title"] == "2026_物理数学_11.pdf"
    assert content["legacy_title"] == EXPECTED_LEGACY_TITLE


def test_parse_course_page_keeps_plain_material_announcement_and_assignment_titles() -> None:
    html = """
<h1 class="course-title">解析学</h1>
<article class="contents-material" data-module="material" data-content-id="1">
  <a class="material-title" href="/lms/course/material?idnumber=C1&materialId=1">第1回資料</a>
</article>
<div class="course-result-list materialCss" data-content-id="2">
  <label class="material-file-name fileDownload">直接クラス.pdf</label>
</div>
<div class="course-result-list sortInformationBlock">
  <a href="/lms/course/information?idnumber=C1&amp;infoId=41">休講のお知らせ</a>
</div>
<div class="course-result-list sortReportBlock">
  <a class="report-title" href="/lms/course/report/submission?idnumber=C1&amp;reportId=7">課題1</a>
</div>
"""
    page = parse_course_page(html, idnumber="C1")
    by_id = {item["stable_id"]: item for item in page["contents"]}
    assert by_id["material/C1/1"]["title"] == "第1回資料"
    assert by_id["material/C1/1"]["legacy_title"] is None
    assert by_id["material/C1/2"]["title"] == "直接クラス.pdf"
    assert by_id["material/C1/2"]["legacy_title"] is None
    assert by_id["announcement/C1/41"]["title"] == "休講のお知らせ"
    assert by_id["announcement/C1/41"]["legacy_title"] is None
    assert by_id["assignment/C1/7"]["title"] == "課題1"
    assert by_id["assignment/C1/7"]["legacy_title"] is None


def test_parse_course_page_picks_first_matching_descendant_in_document_order() -> None:
    html = """
<div class="course-result-list materialCss" data-content-id="10">
  <div class="course-view-material-file-name">
    <span class="fileDownload">最初の題名</span>
    <span class="material-file-name">2番目の題名</span>
    <span class="fileName" style="display:none">隠し</span>
  </div>
</div>
"""
    page = parse_course_page(html, idnumber="C1")
    content = page["contents"][0]
    assert content["title"] == "最初の題名"
    assert content["legacy_title"] == "最初の題名 2番目の題名 隠し"


def test_upsert_item_suppresses_notification_only_for_exact_legacy_title_cleanup(
    tmp_path: Path,
) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="物理数学")
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/300507",
                category="material",
                title=EXPECTED_LEGACY_TITLE,
                course_name="物理数学",
                course_id=course.id,
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 1

        cleaned = repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/300507",
                category="material",
                title="2026_物理数学_11.pdf",
                course_name="物理数学",
                course_id=course.id,
                legacy_title=EXPECTED_LEGACY_TITLE,
            )
        )
        assert cleaned.changed_fields == ("title",)
        assert cleaned.revision_id is not None
        item = repository.get_item(cleaned.id)
        assert item["title"] == "2026_物理数学_11.pdf"
        assert "legacy_title" not in TRACKED_ITEM_FIELDS
        assert "legacy_title" not in item["metadata"]
        revisions = repository.get_changes(course_id=course.id)
        assert len(revisions) == 2
        assert revisions[0]["change_type"] == "updated"
        assert revisions[0]["changed_fields"] == ["title"]
        assert len(repository.get_notifications(acknowledged=None)) == 1


def test_upsert_item_notifies_on_meaningful_title_change_or_missing_legacy_title(
    tmp_path: Path,
) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="物理数学")
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="第1回資料",
                course_name="物理数学",
                course_id=course.id,
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 1

        # Stored title differs from legacy_title -> notification is created.
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="第1回資料 追加版",
                course_name="物理数学",
                course_id=course.id,
                legacy_title="第1回資料 追加版 2026/77/33/obj",
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 2

        # legacy_title is None -> notification is created.
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="第1回資料 最終版",
                course_name="物理数学",
                course_id=course.id,
                legacy_title=None,
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 3


def test_upsert_item_legacy_title_comparison_normalizes_whitespace_only(
    tmp_path: Path,
) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="物理数学")
        )
        # Whitespace variation (ideographic space and newline) matches parser _text().
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="2026_物理数学_11.pdf\u30002026_物理数学_11.pdf\n 1",
                course_name="物理数学",
                course_id=course.id,
            )
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="2026_物理数学_11.pdf",
                course_name="物理数学",
                course_id=course.id,
                legacy_title="2026_物理数学_11.pdf 2026_物理数学_11.pdf 1",
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 1

        # Case / full-width differences must NOT be normalized away.
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/2",
                category="material",
                title="2026_物理数学_11.PDF 1",
                course_name="物理数学",
                course_id=course.id,
            )
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/2",
                category="material",
                title="2026_物理数学_11.pdf",
                course_name="物理数学",
                course_id=course.id,
                legacy_title="2026_物理数学_11.pdf 1",
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 3


def test_upsert_item_notifies_when_other_fields_also_change(tmp_path: Path) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="物理数学")
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title=EXPECTED_LEGACY_TITLE,
                url="https://example.invalid/old",
                course_name="物理数学",
                course_id=course.id,
            )
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="2026_物理数学_11.pdf",
                url="https://example.invalid/new",
                course_name="物理数学",
                course_id=course.id,
                legacy_title=EXPECTED_LEGACY_TITLE,
            )
        )
        assert len(repository.get_notifications(acknowledged=None)) == 2


def test_course_ingestor_cleans_legacy_material_title_without_notification(
    tmp_path: Path,
) -> None:
    settings = load_settings(root=tmp_path)
    client = _MaterialClient(HIDDEN_FIELDS_MATERIAL_HTML)
    with database(settings.paths.db_path) as connection:
        repository = Repository(connection)
        ingestor = CourseIngestor(
            settings=settings,
            repository=repository,
            client=client,
            pause=lambda: None,
        )
        ingestor.sync_course(idnumber="C1")
        # Simulate a row saved by the pre-fix parser.
        connection.execute(
            "UPDATE items SET title=? WHERE source_id='material/C1/300507'",
            (EXPECTED_LEGACY_TITLE,),
        )
        connection.commit()
        revisions_before = connection.execute("SELECT COUNT(*) FROM item_revisions").fetchone()[0]
        notifications_before = connection.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]

        result = ingestor.sync_course(idnumber="C1")
        assert result["items_updated"] == 1
        row = connection.execute(
            "SELECT title FROM items WHERE source_id='material/C1/300507'"
        ).fetchone()
        assert row["title"] == "2026_物理数学_11.pdf"
        assert (
            connection.execute("SELECT COUNT(*) FROM item_revisions").fetchone()[0]
            == revisions_before + 1
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
            == notifications_before
        )
        latest = json.loads(
            connection.execute(
                "SELECT changed_fields_json FROM item_revisions ORDER BY id DESC LIMIT 1"
            ).fetchone()["changed_fields_json"]
        )
        assert latest == ["title"]

        # A real subsequent title change still emits a notification.
        client.html = HIDDEN_FIELDS_MATERIAL_HTML.replace(
            ">2026_物理数学_11.pdf</label>",
            ">2026_物理数学_11_改訂.pdf</label>",
        )
        ingestor.sync_course(idnumber="C1")
        assert (
            connection.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
            == notifications_before + 1
        )
