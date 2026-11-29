"""An LMS-side submission counts as done in every open/done view (#15)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.legacy import classifier, common, gcal, webdata
from uribo_mcp.moodle.parser import normalize_submission_status
from uribo_mcp.repository import Repository
from uribo_mcp.server import tool_get_deadlines, tool_get_today

DEADLINE = "2026-08-03T23:59:00"
NOW = datetime(2026, 8, 3, 9, 0)
COURSE = "架空演習A"

# The same rows are open (True) or done (False) in every view.
CASES = [
    # (label, source, is_done, submission_status, expected_open)
    ("beef-submitted", "beef", 0, "submitted", False),
    ("beef-not-submitted", "beef", 0, "not_submitted", True),
    ("beef-no-status", "beef", 0, None, True),
    ("beef-draft", "beef", 0, "draft", True),
    ("beef-user-done-not-submitted", "beef", 1, "not_submitted", False),
    ("beef-user-done-no-status", "beef", 1, None, False),
    (
        "moodle-submitted",
        "moodle",
        0,
        normalize_submission_status("提出済み - 評価のため"),
        False,
    ),
    (
        "moodle-not-submitted",
        "moodle",
        0,
        normalize_submission_status("未提出"),
        True,
    ),
    (
        "moodle-draft",
        "moodle",
        0,
        normalize_submission_status("下書き (未提出)"),
        True,
    ),
]


def _metadata(status: str | None) -> str:
    return json.dumps({"submission_status": status} if status else {})


def _seed(db_path: Path) -> dict[str, int]:
    ids = {}
    with database(db_path) as conn:
        course_id = conn.execute(
            "INSERT INTO courses(source,idnumber,course_name) VALUES ('beef','X100',?)",
            (COURSE,),
        ).lastrowid
        for label, source, done, status, _ in CASES:
            ids[label] = conn.execute(
                """INSERT INTO items
                   (source,source_id,category,title,course_name,course_id,
                    deadline,importance,is_done,metadata_json)
                   VALUES (?,?,'assignment',?,?,?,?,'action_required',?,?)""",
                (source, f"assignment/{label}", label, COURSE, course_id,
                 DEADLINE, done, _metadata(status)),
            ).lastrowid
        conn.commit()
    return ids


@pytest.fixture
def settings(tmp_path: Path):
    settings = load_settings(root=tmp_path)
    _seed(settings.paths.db_path)
    return settings


def _expected_open() -> set[str]:
    return {label for label, *_, is_open in CASES if is_open}


def test_moodle_parser_values_used_by_the_cases() -> None:
    assert normalize_submission_status("提出済み - 評価のため") == "submitted"
    assert normalize_submission_status("未提出") == "not_submitted"
    assert normalize_submission_status("下書き (未提出)") == "draft"


@pytest.mark.parametrize(("label", "source", "done", "status", "is_open"), CASES)
def test_helper_combines_user_flag_and_submission(label, source, done, status, is_open) -> None:
    assert common.is_done_effective(done, _metadata(status), category="assignment") is (not is_open)
    assert common.is_done_effective(done, json.loads(_metadata(status)), category="assignment") is (not is_open)
    assert common.is_actionable_open("assignment", done, DEADLINE, _metadata(status)) is is_open


def test_get_deadlines_default_hides_submitted(settings) -> None:
    result = tool_get_deadlines(settings, date_from="2026-08-03", date_to="2026-08-03")
    titles = {item["title"] for item in result["deadlines"]}
    assert titles == _expected_open()
    assert all(item["is_done"] is False for item in result["deadlines"])


def test_get_deadlines_include_done_reports_effective_flag(settings) -> None:
    result = tool_get_deadlines(
        settings, date_from="2026-08-03", date_to="2026-08-03", include_done=True
    )
    flags = {item["title"]: item["is_done"] for item in result["deadlines"]}
    assert flags == {label: not is_open for label, *_, is_open in CASES}


def test_get_today_actions_hide_submitted(settings) -> None:
    today = tool_get_today(settings, now=NOW)
    assert {item["title"] for item in today["actions"]} == _expected_open()
    assert {item["title"] for item in today["due_today"]} == _expected_open()


def test_get_course_open_actionable_hides_submitted(settings) -> None:
    with database(settings.paths.db_path, readonly=True) as conn:
        related = webdata.get_course_related(conn, [COURSE])
    assert {item["title"] for item in related["open_actionable"]} == _expected_open()


def test_classifier_does_not_mark_submitted_action_required(settings) -> None:
    with database(settings.paths.db_path) as conn:
        classifier.apply(conn, keywords=[])
        importance = dict(conn.execute("SELECT title, importance FROM items"))
    assert {t for t, value in importance.items() if value == "action_required"} == _expected_open()
    assert classifier.classify(
        "assignment", 0, DEADLINE, "x", None, [], [], _metadata("submitted")
    ) == "info"
    assert classifier.classify(
        "assignment", 0, DEADLINE, "x", None, [], [], _metadata("not_submitted")
    ) == "action_required"


def test_repository_views_report_effective_flag(settings) -> None:
    with database(settings.paths.db_path, readonly=True) as conn:
        repository = Repository(conn)
        course_id = conn.execute("SELECT id FROM courses").fetchone()[0]
        for fields in ("summary", "full"):
            items = repository.list_course_content(course_id, fields=fields)
            flags = {item["title"]: item["is_done"] for item in items}
            assert flags == {label: not is_open for label, *_, is_open in CASES}
        item_id = conn.execute(
            "SELECT id FROM items WHERE title='beef-submitted'"
        ).fetchone()[0]
        item = repository.get_item(item_id)
    assert item["is_done"] is True
    assert item["metadata"]["submission_status"] == "submitted"


def test_calendar_projection_skips_submitted() -> None:
    items = [
        {"source": source, "source_id": label, "category": "assignment",
         "title": label, "url": None, "deadline": DEADLINE, "published_at": None,
         "is_done": done, "metadata_json": _metadata(status)}
        for label, source, done, status, _ in CASES
    ]
    desired = gcal.build_desired_events(items, NOW)
    assert {event["key"].split(":", 1)[1] for event in desired} == _expected_open()


def test_status_back_to_not_submitted_reopens_without_migration(settings) -> None:
    with database(settings.paths.db_path) as conn:
        conn.execute(
            "UPDATE items SET metadata_json=? WHERE title='beef-submitted'",
            (_metadata("not_submitted"),),
        )
        conn.commit()
        is_done = conn.execute(
            "SELECT is_done FROM items WHERE title='beef-submitted'"
        ).fetchone()[0]
    assert is_done == 0
    result = tool_get_deadlines(settings, date_from="2026-08-03", date_to="2026-08-03")
    assert "beef-submitted" in {item["title"] for item in result["deadlines"]}


def test_reads_never_write_is_done(settings) -> None:
    before = _snapshot(settings.paths.db_path)
    tool_get_deadlines(settings, date_from="2026-08-03", date_to="2026-08-03")
    tool_get_today(settings, now=NOW)
    assert _snapshot(settings.paths.db_path) == before


def _snapshot(db_path: Path) -> list[tuple]:
    with database(db_path, readonly=True) as conn:
        return list(conn.execute("SELECT id, is_done FROM items ORDER BY id"))


# --- Guards on the submission route (review follow-up, #15) -----------------


@pytest.mark.parametrize("category", ["announcement", "material", "event", "news"])
def test_submission_route_ignores_non_actionable_categories(category) -> None:
    submitted = _metadata("submitted")
    assert common.is_done_effective(0, submitted, category=category) is False
    # A user-set flag still counts for any category.
    assert common.is_done_effective(1, submitted, category=category) is True
    assert common.is_done_effective(1, _metadata(None), category=category) is True


@pytest.mark.parametrize("category", sorted(common.ACTIONABLE_CATEGORIES))
def test_submission_route_applies_to_actionable_categories(category) -> None:
    assert common.is_done_effective(0, _metadata("submitted"), category=category) is True
    assert common.is_done_effective(0, _metadata("not_submitted"), category=category) is False


def test_get_deadlines_keeps_non_actionable_item_with_submitted_status(settings) -> None:
    with database(settings.paths.db_path) as conn:
        for category in ("announcement", "material"):
            conn.execute(
                """INSERT INTO items
                   (source,source_id,category,title,course_name,deadline,is_done,metadata_json)
                   VALUES ('beef',?,?,?,?,?,0,?)""",
                (f"{category}/x", category, f"{category}-submitted-word", COURSE,
                 DEADLINE, _metadata("submitted")),
            )
        conn.commit()
    for include_done in (False, True):
        result = tool_get_deadlines(
            settings, date_from="2026-08-03", date_to="2026-08-03", include_done=include_done
        )
        flags = {item["title"]: item["is_done"] for item in result["deadlines"]}
        assert flags["announcement-submitted-word"] is False
        assert flags["material-submitted-word"] is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Not submitted", "not_submitted"),
        ("Not submitted - Not graded", "not_submitted"),
        ("NOT SUBMITTED", "not_submitted"),
        ("Submitted for grading", "submitted"),
        ("提出済み - 評価のため", "submitted"),
        ("未提出", "not_submitted"),
        ("下書き (未提出)", "draft"),
    ],
)
def test_moodle_english_not_submitted(text, expected) -> None:
    assert normalize_submission_status(text) == expected


BAD_METADATA = {
    "meta-null": None,
    "meta-empty": "",
    "meta-invalid": "{not json",
    "meta-list": json.dumps(["submitted"]),
}


def _allow_null_metadata(conn) -> None:
    """Rebuild items without its NOT NULL constraint so a NULL can be stored.

    The current schema forbids NULL in metadata_json; the copy stands in for a
    damaged or hand-edited database.  CREATE TABLE ... AS drops constraints.
    """
    conn.execute("CREATE TABLE items_loose AS SELECT * FROM items")
    conn.execute("DROP TABLE items")
    conn.execute("ALTER TABLE items_loose RENAME TO items")


def test_get_deadlines_tolerates_bad_metadata(settings) -> None:
    with database(settings.paths.db_path) as conn:
        _allow_null_metadata(conn)
        for label, raw in BAD_METADATA.items():
            conn.execute(
                """INSERT INTO items
                   (id,source,source_id,category,title,course_name,deadline,
                    importance,is_read,is_done,metadata_json)
                   VALUES ((SELECT MAX(id)+1 FROM items),'beef',?,'assignment',?,?,?,
                           'action_required',0,0,?)""",
                (f"assignment/{label}", label, COURSE, DEADLINE, raw),
            )
        conn.commit()
        stored = dict(
            conn.execute(
                "SELECT title, metadata_json FROM items WHERE title LIKE 'meta-%'"
            )
        )
    assert stored == BAD_METADATA
    for include_done in (False, True):
        result = tool_get_deadlines(
            settings, date_from="2026-08-03", date_to="2026-08-03", include_done=include_done
        )
        flags = {item["title"]: item["is_done"] for item in result["deadlines"]}
        assert {label: flags.get(label) for label in BAD_METADATA} == dict.fromkeys(
            BAD_METADATA, False
        )
