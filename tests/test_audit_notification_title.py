from __future__ import annotations

from pathlib import Path

from uribo_mcp.db import database
from uribo_mcp.models import CourseRecord, ItemRecord
from uribo_mcp.repository import Repository


def test_body_only_update_notification_carries_title_and_course_name(tmp_path: Path) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="線形代数")
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="announcement/C1/42",
                category="announcement",
                title="休講のお知らせ",
                body="第3回の講義は休講です。",
                course_name="線形代数",
                course_id=course.id,
            )
        )
        result = repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="announcement/C1/42",
                category="announcement",
                title="休講のお知らせ",
                body="第3回の講義は休講です。補講は後日連絡します。",
                course_name="線形代数",
                course_id=course.id,
            )
        )
        assert result.changed_fields == ("body",)
        notifications = repository.get_notifications()
        assert len(notifications) == 2
        latest = notifications[0]
        assert latest["kind"] == "updated_announcement"
        assert latest["title"] == "休講のお知らせ"
        assert latest["message"] == "線形代数: 休講のお知らせ"


def test_mark_items_missing_notification_carries_title_and_course_name(tmp_path: Path) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="線形代数")
        )
        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="assignment/C1/99",
                category="assignment",
                title="第2回レポート",
                course_name="線形代数",
                course_id=course.id,
            )
        )
        assert (
            repository.mark_items_missing(
                source="beef",
                seen_source_ids=[],
                course_id=course.id,
            )
            == 1
        )
        notifications = repository.get_notifications()
        assert len(notifications) == 2
        latest = notifications[0]
        assert latest["kind"] == "availability_changed"
        assert latest["title"] == "第2回レポート"
        assert latest["message"] == "線形代数: 第2回レポート"


def test_update_notification_without_course_name_uses_title_only(tmp_path: Path) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        repository.upsert_item(
            ItemRecord(
                source="csi",
                source_id="notice/7",
                category="announcement",
                title="学務システムメンテナンス",
                body="午前2時〜4時",
            )
        )
        repository.upsert_item(
            ItemRecord(
                source="csi",
                source_id="notice/7",
                category="announcement",
                title="学務システムメンテナンス",
                body="午前2時〜5時",
            )
        )
        latest = repository.get_notifications()[0]
        assert latest["kind"] == "updated_announcement"
        assert latest["title"] == "学務システムメンテナンス"
        assert latest["message"] == "学務システムメンテナンス"


def test_existing_notifications_are_not_modified_on_new_update(tmp_path: Path) -> None:
    with database(tmp_path / "data.db") as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="線形代数")
        )
        item = repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/10",
                category="material",
                title="第1回講義資料",
                body="初版",
                course_name="線形代数",
                course_id=course.id,
            )
        )
        connection.execute(
            """INSERT INTO notifications (revision_id, item_id, kind, title, message, importance)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (item.revision_id, item.id, "updated_material", "material/C1/10", "material/C1/10", "relevant"),
        )
        connection.commit()

        repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/10",
                category="material",
                title="第1回講義資料",
                body="改訂版",
                course_name="線形代数",
                course_id=course.id,
            )
        )

        notifications = repository.get_notifications()
        assert notifications[0]["title"] == "第1回講義資料"
        assert notifications[0]["message"] == "線形代数: 第1回講義資料"
        legacy_row = next(n for n in notifications if n["title"] == "material/C1/10")
        assert legacy_row["message"] == "material/C1/10"
