"""Persistence and query layer shared by sync jobs and MCP tools."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import unicodedata
from collections import defaultdict, deque
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from uribo_mcp.errors import ContentNotFound, ExportPathError
from uribo_mcp.legacy.common import is_done_effective
from uribo_mcp.models import AttachmentRecord, CourseRecord, ItemRecord, UpsertResult
from uribo_mcp.terms import effective_term

TRACKED_ITEM_FIELDS = (
    "category",
    "title",
    "body",
    "url",
    "course_name",
    "course_id",
    "published_at",
    "deadline",
    "remote_updated_at",
    "metadata_json",
    "available",
)

NOTIFICATION_CATEGORIES = {"material", "announcement", "assignment", "test", "survey"}

FIELD_SETS = ("summary", "full")
ITEM_SUMMARY_FIELDS = (
    "id",
    "source",
    "category",
    "title",
    "url",
    "course_name",
    "course_id",
    "published_at",
    "deadline",
    "is_done",
    "available",
    "updated_at",
    "attachment_count",
)
COURSE_SUMMARY_FIELDS = (
    "id",
    "source",
    "idnumber",
    "course_code",
    "course_name",
    "academic_year",
    "term",
    "schedule_text",
    "available",
)
DEFAULT_SNIPPET_CHARS = 300

# The syllabus a course is joined to: same year and timetable code; a fetched page first.
_BEST_SYLLABUS_ROWID = """SELECT s2.rowid FROM syllabi s2
       WHERE s2.academic_year = {alias}.academic_year AND s2.course_code = {alias}.course_code
       ORDER BY (s2.http_status = 200) DESC, s2.shozoku_code LIMIT 1"""
_SYLLABUS_JOIN_COLUMNS = ("syl_url", "syl_status", "syl_updated", "syl_fields", "syl_shozoku")


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def normalize_search(text: str | None) -> str:
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", value).strip()


def _loads_object(text: str | None) -> dict[str, Any]:
    """A JSON object column, or ``{}`` when it is empty or not an object."""
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _check_fields(fields: str) -> str:
    if fields not in FIELD_SETS:
        raise ValueError(f"fields must be one of {FIELD_SETS}, got {fields!r}")
    return fields


def _first_match_offset(text: str, tokens: Sequence[str]) -> int:
    """Locate a whole-string NFKC match using decomposition origin spans.

    NFD(NFKC(text)) and NFKD(text) contain the same decomposed characters.
    Canonical reordering never swaps identical characters, so their FIFO origin
    queues map composition/reordering without implementing a Unicode normalizer.
    A composed character owns the enclosing span of all its original contributors.
    Casefold expansion and collapsed whitespace retain those spans.
    """
    haystack = normalize_search(text)
    found = [position for token in tokens if (position := haystack.find(token)) >= 0]
    if not found:
        return 0
    first = min(found)
    # A normalized string's prefixes are normalized too: no composition or
    # reordering can move contributors across the prefix boundary. Keep the
    # inexpensive monotone prefix lookup only in this provably safe case.
    if unicodedata.is_normalized("NFKC", text):
        low, high = 1, len(text)
        while low < high:
            middle = (low + high) // 2
            if len(normalize_search(text[:middle])) > first:
                high = middle
            else:
                low = middle + 1
        return low - 1
    origins: dict[str, deque[int]] = defaultdict(deque)
    for index, char in enumerate(text):
        for decomposed in unicodedata.normalize("NFKD", char):
            origins[decomposed].append(index)
    folded: list[tuple[str, tuple[int, int]]] = []
    for char in unicodedata.normalize("NFKC", text):
        contributors = [origins[d].popleft() for d in unicodedata.normalize("NFD", char)]
        span = (min(contributors), max(contributors) + 1)
        folded.extend((part, span) for part in char.casefold())
    mapped: list[tuple[str, tuple[int, int]]] = []
    for char, span in folded:
        if char.isspace():
            if mapped and mapped[-1][0] == " ":
                previous = mapped[-1][1]
                mapped[-1] = (" ", (min(previous[0], span[0]), max(previous[1], span[1])))
            elif mapped:
                mapped.append((" ", span))
        else:
            mapped.append((char, span))
    if mapped and mapped[-1][0] == " ":
        mapped.pop()
    assert "".join(char for char, _ in mapped) == haystack
    return mapped[first][1][0]


def make_snippet(text: str, tokens: Sequence[str], *, snippet_chars: int) -> str:
    """Window of ``snippet_chars`` characters centred on the first matched token."""
    if len(text) <= snippet_chars:
        return text
    centre = _first_match_offset(text, tokens)
    start = max(0, centre - snippet_chars // 2)
    end = min(len(text), start + snippet_chars)
    start = max(0, end - snippet_chars)
    window = text[start:end]
    if start > 0:
        window = "…" + window
    if end < len(text):
        window = window + "…"
    return window


def _clean_title_ws(value: str | None) -> str:
    """Collapse whitespace identically to ``course.parser._text`` (no NFKC/casefold)."""
    return re.sub(r"[\s\u3000]+", " ", value or "").strip()


def _notification_kind(category: str, created: bool, changed: Sequence[str]) -> str | None:
    if category not in NOTIFICATION_CATEGORIES:
        return None
    if created:
        return f"new_{category}"
    if "deadline" in changed:
        return "deadline_changed"
    if "available" in changed:
        return "availability_changed"
    return f"updated_{category}"


class Repository:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------------ writes

    def upsert_course(self, course: CourseRecord | dict[str, Any]) -> UpsertResult:
        data = course.to_dict() if isinstance(course, CourseRecord) else dict(course)
        now = utc_now()
        metadata = data.get("metadata") or {}
        payload = {
            "source": data["source"],
            "idnumber": data["idnumber"],
            "course_code": data.get("course_code"),
            "course_name": data["course_name"],
            "academic_year": data.get("academic_year"),
            "term": data.get("term"),
            "instructors_json": canonical_json(data.get("instructors") or []),
            "schedule_text": data.get("schedule_text"),
            "summary": data.get("summary"),
            "source_url": data.get("source_url"),
            "metadata_json": canonical_json(metadata),
            "available": 1,
        }
        payload["content_hash"] = content_hash(payload)
        existing = self.conn.execute(
            "SELECT * FROM courses WHERE source=? AND idnumber=?",
            (payload["source"], payload["idnumber"]),
        ).fetchone()
        if existing is None:
            columns = (*payload.keys(), "first_seen_at", "last_seen_at", "created_at", "updated_at")
            values = (*payload.values(), now, now, now, now)
            sql = (
                f"INSERT INTO courses ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})"
            )
            cur = self.conn.execute(sql, values)
            self.conn.commit()
            return UpsertResult(id=int(cur.lastrowid), created=True)

        changed = tuple(
            key for key, value in payload.items() if key not in {"source", "idnumber"}
            and existing[key] != value
        )
        if not changed:
            return UpsertResult(id=int(existing["id"]), created=False)
        assignments = ", ".join(f"{key}=?" for key in payload if key not in {"source", "idnumber"})
        update_values = [
            payload[key] for key in payload if key not in {"source", "idnumber"}
        ]
        self.conn.execute(
            f"UPDATE courses SET {assignments}, last_seen_at=?, updated_at=? WHERE id=?",
            (*update_values, now, now if changed else existing["updated_at"], existing["id"]),
        )
        self.conn.commit()
        return UpsertResult(id=int(existing["id"]), created=False, changed_fields=changed)

    def ensure_course(
        self,
        source: str,
        idnumber: str,
        course_name: str,
        source_url: str | None = None,
    ) -> int:
        """Make sure a course row exists and is available; return its id.

        Inserts the row when it is missing, sets ``available`` back to 1 when it
        was 0, and writes nothing else.  Callers that only know a course by its
        name (the timetable) use this so they cannot blank the term, summary or
        instructors that the course page filled in.
        """
        row = self.conn.execute(
            "SELECT id, available FROM courses WHERE source=? AND idnumber=?",
            (source, idnumber),
        ).fetchone()
        if row is None:
            return self.upsert_course(
                CourseRecord(
                    source=source,
                    idnumber=idnumber,
                    course_name=course_name,
                    source_url=source_url,
                )
            ).id
        if not row["available"]:
            now = utc_now()
            self.conn.execute(
                "UPDATE courses SET available=1, last_seen_at=?, updated_at=? WHERE id=?",
                (now, now, row["id"]),
            )
            self.conn.commit()
        return int(row["id"])

    def get_course_row(self, source: str, idnumber: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM courses WHERE source=? AND idnumber=?", (source, idnumber)
        ).fetchone()

    def upsert_item(self, item: ItemRecord | dict[str, Any]) -> UpsertResult:
        data = item.to_dict() if isinstance(item, ItemRecord) else dict(item)
        now = utc_now()
        payload = {
            "source": data["source"],
            "source_id": data["source_id"],
            "category": data["category"],
            "title": data["title"],
            "body": data.get("body"),
            "url": data.get("url"),
            "course_name": data.get("course_name"),
            "course_id": data.get("course_id"),
            "published_at": data.get("published_at"),
            "deadline": data.get("deadline"),
            "remote_updated_at": data.get("remote_updated_at"),
            "metadata_json": canonical_json(data.get("metadata") or {}),
            "available": 1,
        }
        payload["content_hash"] = content_hash(
            {key: payload[key] for key in TRACKED_ITEM_FIELDS}
        )
        existing = self.conn.execute(
            "SELECT * FROM items WHERE source=? AND source_id=?",
            (payload["source"], payload["source_id"]),
        ).fetchone()
        if existing is None:
            columns = (*payload.keys(), "first_seen_at", "last_seen_at", "created_at", "updated_at")
            values = (*payload.values(), now, now, now, now)
            sql = (
                f"INSERT INTO items ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})"
            )
            cur = self.conn.execute(sql, values)
            item_id = int(cur.lastrowid)
            revision_id = self._record_revision(
                item_id,
                payload["source"],
                payload["source_id"],
                "created",
                tuple(TRACKED_ITEM_FIELDS),
                None,
                payload,
                category=payload["category"],
            )
            self.conn.commit()
            return UpsertResult(id=item_id, created=True, revision_id=revision_id)

        changed = tuple(
            key for key in TRACKED_ITEM_FIELDS if existing[key] != payload[key]
        )
        if not changed:
            return UpsertResult(id=int(existing["id"]), created=False)
        assignments = ", ".join(
            f"{key}=?" for key in payload if key not in {"source", "source_id"}
        )
        update_values = [
            payload[key] for key in payload if key not in {"source", "source_id"}
        ]
        self.conn.execute(
            f"UPDATE items SET {assignments}, last_seen_at=?, updated_at=? WHERE id=?",
            (*update_values, now, now if changed else existing["updated_at"], existing["id"]),
        )
        revision_id = None
        if changed:
            legacy_title = data.get("legacy_title")
            suppress_notification = (
                changed == ("title",)
                and legacy_title is not None
                and _clean_title_ws(existing["title"])
                == _clean_title_ws(str(legacy_title))
            )
            revision_id = self._record_revision(
                int(existing["id"]),
                payload["source"],
                payload["source_id"],
                "updated",
                changed,
                {key: existing[key] for key in changed},
                {key: payload[key] for key in changed},
                category=payload["category"],
                notify=not suppress_notification,
                display={
                    "title": payload["title"],
                    "course_name": payload["course_name"],
                },
            )
        self.conn.commit()
        return UpsertResult(
            id=int(existing["id"]),
            created=False,
            changed_fields=changed,
            revision_id=revision_id,
        )

    def mark_courses_missing(
        self, *, source: str, seen_idnumbers: Iterable[str]
    ) -> list[int]:
        seen = set(seen_idnumbers)
        rows = self.conn.execute(
            "SELECT id,idnumber FROM courses WHERE source=? AND available=1",
            (source,),
        ).fetchall()
        missing = [int(row["id"]) for row in rows if row["idnumber"] not in seen]
        if missing:
            now = utc_now()
            self.conn.execute(
                f"UPDATE courses SET available=0,updated_at=? "
                f"WHERE id IN ({','.join('?' for _ in missing)})",
                (now, *missing),
            )
            self.conn.commit()
        return missing

    def mark_items_missing(
        self,
        *,
        source: str,
        seen_source_ids: Iterable[str],
        course_id: int | None = None,
        categories: Sequence[str] | None = None,
        source_id_prefixes: Sequence[str] | None = None,
    ) -> int:
        """Mark unseen rows unavailable only after a successful complete snapshot.

        ``source_id_prefixes`` narrows the snapshot to rows whose ``source_id``
        starts with one of the prefixes (plain string match, no LIKE wildcards),
        so one remote container cannot hide rows owned by another container that
        shares the same local ``course_id``.
        """
        seen = set(seen_source_ids)
        prefixes = tuple(source_id_prefixes or ())
        where = ["source=?", "available=1"]
        params: list[Any] = [source]
        if course_id is not None:
            where.append("course_id=?")
            params.append(course_id)
        if categories:
            where.append(f"category IN ({','.join('?' for _ in categories)})")
            params.extend(categories)
        rows = self.conn.execute(
            f"SELECT * FROM items WHERE {' AND '.join(where)}", params
        ).fetchall()
        changed = 0
        now = utc_now()
        for row in rows:
            if row["source_id"] in seen:
                continue
            if prefixes and not str(row["source_id"]).startswith(prefixes):
                continue
            self.conn.execute(
                "UPDATE items SET available=0, updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            self._record_revision(
                int(row["id"]),
                row["source"],
                row["source_id"],
                "unavailable",
                ("available",),
                {"available": 1},
                {"available": 0},
                category=row["category"],
                display={
                    "title": row["title"],
                    "course_name": row["course_name"],
                },
            )
            changed += 1
        self.conn.commit()
        return changed

    def upsert_attachment(
        self, attachment: AttachmentRecord | dict[str, Any]
    ) -> UpsertResult:
        data = (
            attachment.to_dict()
            if isinstance(attachment, AttachmentRecord)
            else dict(attachment)
        )
        if data.get("course_id") is None:
            raise ValueError("attachment.course_id is required for a stable identity")
        now = utc_now()
        payload = {
            "item_id": data.get("item_id"),
            "course_id": data["course_id"],
            "stable_key": data["stable_key"],
            "content_id": data.get("content_id"),
            "resource_id": data.get("resource_id"),
            "display_name": data.get("display_name"),
            "file_name": data["file_name"],
            "mime_type": data.get("mime_type"),
            "source_url": data.get("source_url"),
            "object_name": data.get("object_name"),
            "scan_status": data.get("scan_status"),
            "open_end_at": data.get("open_end_at"),
            "metadata_json": canonical_json(data.get("metadata") or {}),
            "available": 1,
        }
        existing = self.conn.execute(
            "SELECT * FROM attachments WHERE course_id=? AND stable_key=?",
            (payload["course_id"], payload["stable_key"]),
        ).fetchone()
        if existing is None:
            columns = (*payload.keys(), "last_seen_at", "created_at", "updated_at")
            values = (*payload.values(), now, now, now)
            cur = self.conn.execute(
                f"INSERT INTO attachments ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                values,
            )
            self.conn.commit()
            return UpsertResult(id=int(cur.lastrowid), created=True)

        changed = tuple(key for key, value in payload.items() if existing[key] != value)
        if not changed:
            return UpsertResult(id=int(existing["id"]), created=False)
        assignments = ", ".join(
            f"{key}=?" for key in payload if key not in {"course_id", "stable_key"}
        )
        values = [
            payload[key] for key in payload if key not in {"course_id", "stable_key"}
        ]
        self.conn.execute(
            f"UPDATE attachments SET {assignments}, last_seen_at=?, updated_at=? WHERE id=?",
            (*values, now, now if changed else existing["updated_at"], existing["id"]),
        )
        self.conn.commit()
        return UpsertResult(
            id=int(existing["id"]), created=False, changed_fields=changed
        )

    def mark_attachments_missing(
        self,
        *,
        item_id: int,
        seen_stable_keys: Iterable[str],
        course_id: int | None = None,
    ) -> int:
        """Hide unseen attachments of an item.

        With ``course_id`` given, rows of the item stored under another course
        (left behind when the item moved between courses) are hidden as well,
        so the same file is not searchable twice.
        """
        seen = set(seen_stable_keys)
        rows = self.conn.execute(
            "SELECT id,stable_key,course_id FROM attachments WHERE item_id=? AND available=1",
            (item_id,),
        ).fetchall()
        changed = 0
        now = utc_now()
        for row in rows:
            moved = course_id is not None and row["course_id"] != course_id
            if row["stable_key"] in seen and not moved:
                continue
            self.conn.execute(
                "UPDATE attachments SET available=0,updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            changed += 1
        self.conn.commit()
        return changed

    def replace_document_text(
        self,
        attachment_id: int,
        pages: Sequence[dict[str, Any]],
        chunks: Sequence[dict[str, Any]],
        *,
        status: str,
        method: str | None,
        sha256: str | None = None,
        size_bytes: int | None = None,
        local_path: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = utc_now()
        with self.conn:
            self.conn.execute(
                "DELETE FROM document_pages WHERE attachment_id=?", (attachment_id,)
            )
            self.conn.execute(
                "DELETE FROM document_chunks WHERE attachment_id=?", (attachment_id,)
            )
            self.conn.executemany(
                """INSERT INTO document_pages
                   (attachment_id, page_number, text, extraction_method, char_count)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (
                        attachment_id,
                        int(page["page_number"]),
                        str(page.get("text") or ""),
                        str(page.get("extraction_method") or method or "unknown"),
                        len(str(page.get("text") or "")),
                    )
                    for page in pages
                ],
            )
            self.conn.executemany(
                """INSERT INTO document_chunks
                   (attachment_id, chunk_index, page_start, page_end, text, search_text)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (
                        attachment_id,
                        int(chunk["chunk_index"]),
                        int(chunk["page_start"]),
                        int(chunk["page_end"]),
                        str(chunk.get("text") or ""),
                        normalize_search(str(chunk.get("text") or "")),
                    )
                    for chunk in chunks
                ],
            )
            self.conn.execute(
                """UPDATE attachments
                   SET extract_status=?, extract_method=?, extracted_at=?,
                       sha256=COALESCE(?, sha256), size_bytes=COALESCE(?, size_bytes),
                       local_path=COALESCE(?, local_path), error_message=?, updated_at=?
                   WHERE id=?""",
                (
                    status,
                    method,
                    now,
                    sha256,
                    size_bytes,
                    local_path,
                    error_message,
                    now,
                    attachment_id,
                ),
            )

    def _record_revision(
        self,
        item_id: int,
        source: str,
        source_id: str,
        change_type: str,
        changed_fields: Sequence[str],
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        *,
        category: str,
        notify: bool = True,
        display: dict[str, Any] | None = None,
    ) -> int:
        cur = self.conn.execute(
            """INSERT INTO item_revisions
               (item_id, source, source_id, change_type, changed_fields_json,
                before_json, after_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                item_id,
                source,
                source_id,
                change_type,
                canonical_json(list(changed_fields)),
                canonical_json(before) if before is not None else None,
                canonical_json(after) if after is not None else None,
            ),
        )
        revision_id = int(cur.lastrowid)
        kind = (
            _notification_kind(category, change_type == "created", changed_fields)
            if notify
            else None
        )
        if kind:
            primary = after or before or {}
            fallback = display or {}
            title = primary.get("title") or fallback.get("title") or source_id
            course_name = primary.get("course_name") or fallback.get("course_name")
            message = f"{course_name}: {title}" if course_name else str(title)
            importance = "action_required" if category in {"assignment", "test"} else "relevant"
            self.conn.execute(
                """INSERT INTO notifications
                   (revision_id, item_id, kind, title, message, importance)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (revision_id, item_id, kind, str(title), message, importance),
            )
        return revision_id

    # ------------------------------------------------------------------- reads

    def list_courses(
        self, *, available_only: bool = True, fields: str = "full"
    ) -> list[dict[str, Any]]:
        """Courses, with the public syllabus joined at read time (design D11).

        ``courses`` is never written for this: BEEF+ upserts would overwrite it.  The
        join key is ``(academic_year, course_code)``; when several faculties hold a
        row for it, one that was fetched (200) comes first.  With ``fields="full"``
        the term is the course's effective term (design D6) and ``term_estimated``,
        ``shozoku_code`` and ``syllabus`` are added; ``summary`` keeps its columns.
        """
        fields = _check_fields(fields)
        sql = f"""SELECT c.*, s.url AS syl_url, s.http_status AS syl_status,
                         s.last_updated AS syl_updated, s.fields_json AS syl_fields,
                         COALESCE(s.shozoku_code, (
                             SELECT r.shozoku_code FROM registered_courses r
                             WHERE r.academic_year = c.academic_year
                               AND r.course_code = c.course_code
                             ORDER BY r.shozoku_code LIMIT 1)) AS syl_shozoku
                  FROM courses c
                  LEFT JOIN syllabi s ON s.rowid = ({_BEST_SYLLABUS_ROWID.format(alias="c")})"""
        if available_only:
            sql += " WHERE c.available=1"
        sql += " ORDER BY c.academic_year DESC, c.term, c.course_name"
        courses = []
        for row in self.conn.execute(sql):
            out = self._public_course(row, fields=fields)
            if fields == "full":  # a summary row only holds its own columns
                out.update(self._syllabus_columns(out))
            courses.append(out)
        return courses

    @staticmethod
    def _syllabus_columns(course: dict[str, Any]) -> dict[str, Any]:
        """Replace the joined ``syl_*`` columns of a full course by the public keys."""
        raw = {key: course.pop(key, None) for key in _SYLLABUS_JOIN_COLUMNS}
        syllabus_fields = _loads_object(raw["syl_fields"]).get("fields")
        syllabus_term = syllabus_fields.get("開講区分") if isinstance(syllabus_fields, dict) else None
        effective = effective_term({**course, "syllabus_term": syllabus_term})
        return {
            "academic_year": effective.academic_year,
            "term": effective.term,
            "term_estimated": effective.term_estimated,
            "shozoku_code": raw["syl_shozoku"],
            "syllabus": (
                {
                    "url": raw["syl_url"],
                    "http_status": raw["syl_status"],
                    "last_updated": raw["syl_updated"],
                }
                if raw["syl_status"] is not None
                else None
            ),
        }

    def get_syllabus(self, query: str | int) -> dict[str, Any]:
        """The public syllabus of a course given by name, id or timetable code.

        The course is found as ``find_course`` does; a course known only from the
        registered-course list (no BEEF+ row yet) is found by timetable code or name.
        ``syllabus`` is ``None`` while no page was recorded for the course.
        """
        course = self.find_course(query)
        year: int | None = None
        code: str | None = None
        if course is not None:
            year, code = course.get("academic_year"), course.get("course_code")
        else:
            registered = self._registered_course(str(query))
            if registered is None:
                return {"found": False, "query": query}
            course = registered
            year, code = registered["academic_year"], registered["course_code"]
        row = (
            self.conn.execute(
                """SELECT * FROM syllabi WHERE academic_year=? AND course_code=?
                   ORDER BY (http_status=200) DESC, shozoku_code LIMIT 1""",
                (int(year), code),
            ).fetchone()
            if year is not None and code
            else None
        )
        if row is None:
            return {"found": True, "course": course, "syllabus": None}
        stored = _loads_object(row["fields_json"])
        fields = stored.get("fields")
        instructors = stored.get("instructors")
        return {
            "found": True,
            "course": course,
            "syllabus": {
                "url": row["url"],
                "http_status": row["http_status"],
                "fetched_at": row["fetched_at"],
                "last_updated": row["last_updated"],
                "fields": fields if isinstance(fields, dict) else {},
                "instructors": instructors if isinstance(instructors, list) else [],
            },
        }

    def _registered_course(self, query: str) -> dict[str, Any] | None:
        """A ``registered_courses`` row by timetable code, else by (part of) the name."""
        needle = normalize_search(query)
        if not needle:
            return None
        rows = self.conn.execute(
            "SELECT * FROM registered_courses ORDER BY academic_year DESC, course_code"
        ).fetchall()
        for match in (
            lambda row: normalize_search(row["course_code"]) == needle,
            lambda row: needle in normalize_search(row["course_name"]),
        ):
            for row in rows:
                if match(row):
                    return {
                        "academic_year": row["academic_year"],
                        "shozoku_code": row["shozoku_code"],
                        "course_code": row["course_code"],
                        "course_name": row["course_name"],
                        "schedule_text": row["schedule_text"],
                        "term": row["term_label"],
                        "source": "uribo",
                    }
        return None

    def find_course(self, query: str | int) -> dict[str, Any] | None:
        if isinstance(query, int) or str(query).isdigit():
            row = self.conn.execute("SELECT * FROM courses WHERE id=?", (int(query),)).fetchone()
            return self._public_course(row) if row else None
        exact = self.conn.execute(
            "SELECT * FROM courses WHERE idnumber=? OR course_name=? "
            "ORDER BY available DESC, (source='moodle') ASC, id LIMIT 1",
            (str(query), str(query)),
        ).fetchone()
        if exact:
            return self._linked_course(exact)
        needle = normalize_search(str(query))
        for row in self.conn.execute(
            "SELECT * FROM courses ORDER BY available DESC, (source='moodle') ASC, "
            "academic_year DESC, id"
        ):
            if needle in normalize_search(f"{row['course_code'] or ''} {row['course_name']}"):
                return self._linked_course(row)
        return None

    def _linked_course(self, row: sqlite3.Row) -> dict[str, Any]:
        """A Moodle anchor row linked to BEEF+ resolves to the row holding its items."""
        course = self._public_course(row)
        linked = (course.get("metadata") or {}).get("linked_beef_course_id")
        if row["source"] == "moodle" and linked:
            target = self.conn.execute(
                "SELECT * FROM courses WHERE id=? AND available=1", (int(linked),)
            ).fetchone()
            if target:
                return self._public_course(target)
        return course

    def list_course_content(
        self,
        course_id: int,
        *,
        kinds: Sequence[str] | None = None,
        available_only: bool = True,
        limit: int = 100,
        fields: str = "full",
    ) -> list[dict[str, Any]]:
        fields = _check_fields(fields)
        where = ["i.course_id=?"]
        params: list[Any] = [course_id]
        if available_only:
            where.append("i.available=1")
        if kinds:
            where.append(f"i.category IN ({','.join('?' for _ in kinds)})")
            params.extend(kinds)
        params.append(limit)
        rows = self.conn.execute(
            f"""SELECT i.*, COUNT(a.id) AS attachment_count
                FROM items i
                LEFT JOIN attachments a ON a.item_id=i.id AND a.available=1
                WHERE {' AND '.join(where)}
                GROUP BY i.id
                ORDER BY COALESCE(i.deadline, i.published_at, i.updated_at) DESC
                LIMIT ?""",
            params,
        ).fetchall()
        return [self._public_item(row, include_body=False, fields=fields) for row in rows]

    def get_item(self, item_id: int, *, include_body: bool = True) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return None
        result = self._public_item(row, include_body=include_body)
        result["attachments"] = [
            self._public_attachment(a)
            for a in self.conn.execute(
                "SELECT * FROM attachments WHERE item_id=? ORDER BY id", (item_id,)
            )
        ]
        return result

    def search_course_content(
        self,
        query: str,
        *,
        course_id: int | None = None,
        kinds: Sequence[str] | None = None,
        limit: int = 20,
        include_text: bool = True,
        snippet_chars: int = DEFAULT_SNIPPET_CHARS,
    ) -> list[dict[str, Any]]:
        """Ranked item/document hits; see :meth:`search_course_content_detail`."""
        return self.search_course_content_detail(
            query,
            course_id=course_id,
            kinds=kinds,
            limit=limit,
            include_text=include_text,
            snippet_chars=snippet_chars,
        )["results"]

    def search_course_content_detail(
        self,
        query: str,
        *,
        course_id: int | None = None,
        kinds: Sequence[str] | None = None,
        limit: int = 20,
        include_text: bool = True,
        snippet_chars: int = DEFAULT_SNIPPET_CHARS,
    ) -> dict[str, Any]:
        """Search items and document chunks, AND-first with ANY fallback.

        Every row containing *all* tokens wins (``match_mode="all"``, identical to
        the historical behaviour). Only when no row contains all tokens and the
        query has two or more tokens, rows matching *any* token are returned
        (``match_mode="any"``), ranked by number of matched tokens, then score,
        then recency. This deliberately differs from historical strict AND.
        ``tokens_unmatched`` covers the searched scope before limiting results,
        not proof that material does not exist elsewhere.

        Document results always carry ``snippet`` (a ``snippet_chars`` window
        around the first matched token, "…" marks a cut) and ``text_chars``;
        the full ``text`` is included only with ``include_text=True``.
        """
        needle = normalize_search(query)
        tokens = [token for token in needle.split(" ") if token]
        unique_tokens = list(dict.fromkeys(tokens))
        if not tokens:
            return {
                "results": [],
                "match_mode": "all",
                "tokens": [],
                "tokens_unmatched": [],
            }
        where = ["i.available=1"]
        params: list[Any] = []
        if course_id is not None:
            where.append("i.course_id=?")
            params.append(course_id)
        if kinds:
            where.append(f"i.category IN ({','.join('?' for _ in kinds)})")
            params.extend(kinds)
        candidates: list[dict[str, Any]] = []
        for row in self.conn.execute(
            f"SELECT i.* FROM items i WHERE {' AND '.join(where)} "
            "ORDER BY i.updated_at DESC",
            params,
        ):
            haystack = normalize_search(
                " ".join(
                    filter(None, (row["title"], row["body"], row["course_name"]))
                )
            )
            matched = [token for token in unique_tokens if token in haystack]
            if matched:
                candidates.append(
                    {
                        "result_type": "item",
                        "item": self._public_item(row, include_body=True),
                        "score": sum(haystack.count(token) for token in tokens),
                        "tokens_matched": matched,
                    }
                )

        # search_text is normalize_search()'d at write time and the query at read
        # time, so SQL instr() substring matching is exactly the Python `in` test.
        # Candidates are pre-filtered with OR in SQL; the AND/ANY decision and the
        # score stay in Python on the (small) candidate set.
        doc_where = ["a.available=1"]
        doc_params: list[Any] = []
        # Bound SQL expression depth and parameters; retain every token in the
        # Python scan for oversized queries, with the same ranking and scope.
        sql_token_limit = min(
            200,
            max(0, self.conn.getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH) - 10),
            max(0, self.conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - len(params)),
        )
        if len(unique_tokens) <= sql_token_limit:
            doc_where.append(
                "(" + " OR ".join("instr(dc.search_text, ?)>0" for _ in unique_tokens) + ")"
            )
            doc_params.extend(unique_tokens)
        if course_id is not None:
            doc_where.append("a.course_id=?")
            doc_params.append(course_id)
        if kinds:
            doc_where.append(f"i.category IN ({','.join('?' for _ in kinds)})")
            doc_params.extend(kinds)
        rows = self.conn.execute(
            f"""SELECT dc.*, a.file_name, a.item_id, a.course_id,
                       c.course_name, i.category
                FROM document_chunks dc
                JOIN attachments a ON a.id=dc.attachment_id
                JOIN items i ON i.id=a.item_id
                LEFT JOIN courses c ON c.id=a.course_id
                WHERE {' AND '.join(doc_where)}
                ORDER BY dc.id DESC""",
            doc_params,
        )
        for row in rows:
            search_text = row["search_text"]
            matched = [token for token in unique_tokens if token in search_text]
            if not matched:
                continue
            candidates.append(
                {
                    "result_type": "document",
                    "attachment_id": row["attachment_id"],
                    "file_name": row["file_name"],
                    "course_id": row["course_id"],
                    "course_name": row["course_name"],
                    "category": row["category"],
                    "page_start": row["page_start"],
                    "page_end": row["page_end"],
                    "text": row["text"],
                    "score": sum(search_text.count(token) for token in tokens),
                    "tokens_matched": matched,
                }
            )

        full = [c for c in candidates if len(c["tokens_matched"]) == len(unique_tokens)]
        if full or len(unique_tokens) < 2:
            # Historical semantics: all tokens required, ordered by score, stable.
            results = full
            match_mode = "all"
            results.sort(key=lambda item: item["score"], reverse=True)
        else:
            results = candidates
            match_mode = "any"
            results.sort(
                key=lambda item: (len(item["tokens_matched"]), item["score"]), reverse=True
            )
        seen_tokens = {token for c in candidates for token in c["tokens_matched"]}
        results = results[:limit]
        for result in results:
            if result["result_type"] != "document":
                continue
            text = result["text"]
            result["snippet"] = make_snippet(
                text, result["tokens_matched"], snippet_chars=max(1, int(snippet_chars))
            )
            result["text_chars"] = len(text)
            if not include_text:
                del result["text"]
        return {
            "results": results,
            "match_mode": match_mode,
            "tokens": unique_tokens,
            "tokens_unmatched": [token for token in unique_tokens if token not in seen_tokens],
        }

    def read_document(
        self,
        attachment_id: int,
        *,
        page_from: int | None = None,
        page_to: int | None = None,
        max_chars: int = 16000,
    ) -> dict[str, Any]:
        attachment = self.conn.execute(
            """SELECT a.*, c.course_name
               FROM attachments a LEFT JOIN courses c ON c.id=a.course_id
               WHERE a.id=?""",
            (attachment_id,),
        ).fetchone()
        if not attachment:
            raise ContentNotFound(f"Attachment {attachment_id} was not found")
        where = ["attachment_id=?"]
        params: list[Any] = [attachment_id]
        if page_from is not None:
            where.append("page_number>=?")
            params.append(page_from)
        if page_to is not None:
            where.append("page_number<=?")
            params.append(page_to)
        pages = []
        used = 0
        truncated = False
        for row in self.conn.execute(
            f"SELECT * FROM document_pages WHERE {' AND '.join(where)} ORDER BY page_number",
            params,
        ):
            remaining = max_chars - used
            if remaining <= 0:
                truncated = True
                break
            text = row["text"]
            if len(text) > remaining:
                text = text[:remaining]
                truncated = True
            pages.append(
                {
                    "page_number": row["page_number"],
                    "text": text,
                    "extraction_method": row["extraction_method"],
                }
            )
            used += len(text)
            if truncated:
                break
        return {
            "attachment": self._public_attachment(attachment),
            "course_name": attachment["course_name"],
            "pages": pages,
            "truncated": truncated,
            "returned_chars": used,
        }

    def get_changes(
        self,
        *,
        since: str | None = None,
        course_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if since:
            where.append("r.detected_at>=?")
            params.append(since)
        if course_id is not None:
            where.append("i.course_id=?")
            params.append(course_id)
        sql = (
            "SELECT r.*, i.title, i.category, i.course_name, i.url "
            "FROM item_revisions r LEFT JOIN items i ON i.id=r.item_id"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY r.detected_at DESC, r.id DESC LIMIT ?"
        params.append(limit)
        return [
            {
                **dict(row),
                "changed_fields": json.loads(row["changed_fields_json"] or "[]"),
                "before": json.loads(row["before_json"]) if row["before_json"] else None,
                "after": json.loads(row["after_json"]) if row["after_json"] else None,
            }
            for row in self.conn.execute(sql, params)
        ]

    def get_notifications(
        self, *, acknowledged: bool | None = False, limit: int = 100
    ) -> list[dict[str, Any]]:
        where = ""
        params: list[Any] = []
        if acknowledged is not None:
            where = "WHERE n.is_acknowledged=?"
            params.append(int(acknowledged))
        params.append(limit)
        return [
            dict(row)
            for row in self.conn.execute(
                f"""SELECT n.*, i.category, i.course_name, i.deadline, i.url
                    FROM notifications n LEFT JOIN items i ON i.id=n.item_id
                    {where}
                    ORDER BY n.created_at DESC, n.id DESC LIMIT ?""",
                params,
            )
        ]

    def acknowledge_notifications(self, notification_ids: Sequence[int]) -> int:
        ids = sorted({int(value) for value in notification_ids})
        if not ids:
            return 0
        cur = self.conn.execute(
            f"UPDATE notifications SET is_acknowledged=1 "
            f"WHERE id IN ({','.join('?' for _ in ids)}) AND is_acknowledged=0",
            ids,
        )
        self.conn.commit()
        return cur.rowcount

    def build_study_context(
        self,
        query: str,
        *,
        course_id: int,
        limit: int = 12,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        search = self.search_course_content_detail(
            query, course_id=course_id, limit=max(limit * 2, limit), include_text=True
        )
        results = search["results"]
        evidence = []
        used = 0
        for result in results:
            if len(evidence) >= limit or used >= max_chars:
                break
            if result["result_type"] == "document":
                text = result["text"]
                citation = {
                    "attachment_id": result["attachment_id"],
                    "file_name": result["file_name"],
                    "page_start": result["page_start"],
                    "page_end": result["page_end"],
                }
                kind = "document"
            else:
                item = result["item"]
                text = item.get("body") or item["title"]
                citation = {
                    "item_id": item["id"],
                    "title": item["title"],
                    "url": item.get("url"),
                }
                kind = item["category"]
            remaining = max_chars - used
            if len(text) > remaining:
                text = text[:remaining]
            evidence.append(
                {
                    "kind": kind,
                    "text": text,
                    "citation": citation,
                    "tokens_matched": result["tokens_matched"],
                }
            )
            used += len(text)
        course = self.conn.execute("SELECT * FROM courses WHERE id=?", (course_id,)).fetchone()
        note = "Evidence pack only; the MCP client should summarize while retaining citations."
        if search["match_mode"] == "any":
            note += (
                " match_mode=any: no passage contains every query token; evidence is"
                " ranked by the number of tokens matched (see tokens_matched)."
            )
        return {
            "query": query,
            "course": self._public_course(course) if course else None,
            "evidence": evidence,
            "returned_chars": used,
            "truncated": len(results) > len(evidence),
            "match_mode": search["match_mode"],
            "tokens": search["tokens"],
            "tokens_unmatched": search["tokens_unmatched"],
            "note": note,
        }

    def export_materials(
        self,
        *,
        course_id: int,
        export_root: Path,
        item_ids: Sequence[int] | None = None,
    ) -> dict[str, Any]:
        export_root = export_root.resolve()
        export_root.mkdir(parents=True, exist_ok=True)
        course = self.conn.execute("SELECT * FROM courses WHERE id=?", (course_id,)).fetchone()
        if not course:
            raise ContentNotFound(f"Course {course_id} was not found")
        where = [
            "a.course_id=?",
            "a.available=1",
            "a.local_path IS NOT NULL",
            "i.category='material'",
        ]
        params: list[Any] = [course_id]
        if item_ids:
            clean_ids = sorted({int(value) for value in item_ids})
            where.append(f"a.item_id IN ({','.join('?' for _ in clean_ids)})")
            params.extend(clean_ids)
        rows = self.conn.execute(
            f"""SELECT a.*, i.title AS item_title
                FROM attachments a JOIN items i ON i.id=a.item_id
                WHERE {' AND '.join(where)} ORDER BY i.published_at, a.id""",
            params,
        ).fetchall()
        course_dir = export_root / self._safe_name(course["course_name"])
        course_dir.mkdir(parents=True, exist_ok=True)
        exported = []
        for row in rows:
            source = Path(row["local_path"]).resolve()
            if not source.is_file():
                continue
            group = course_dir / self._safe_name(row["item_title"])
            group.mkdir(parents=True, exist_ok=True)
            target = (group / self._safe_name(row["file_name"])).resolve()
            if export_root not in target.parents:
                raise ExportPathError(f"Export target escaped root: {target}")
            if target.exists() and self._sha256_file(target) != row["sha256"]:
                target = target.with_name(
                    f"{target.stem}-{(row['sha256'] or 'different')[:8]}{target.suffix}"
                )
            if not target.exists():
                shutil.copy2(source, target)
            self.conn.execute(
                "INSERT INTO exports(attachment_id, destination, sha256) VALUES (?, ?, ?)",
                (row["id"], str(target), row["sha256"]),
            )
            exported.append({"attachment_id": row["id"], "path": str(target)})
        self.conn.commit()
        return {"course_id": course_id, "export_root": str(course_dir), "files": exported}

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _safe_name(value: str) -> str:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
        return cleaned[:120] or "untitled"

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _public_course(row: sqlite3.Row, *, fields: str = "full") -> dict[str, Any]:
        out = dict(row)
        if fields == "summary":
            return {key: out[key] for key in COURSE_SUMMARY_FIELDS if key in out} | {
                "available": bool(out["available"])
            }
        out["instructors"] = json.loads(out.pop("instructors_json") or "[]")
        out["metadata"] = json.loads(out.pop("metadata_json") or "{}")
        out["available"] = bool(out["available"])
        return out

    @staticmethod
    def _public_item(
        row: sqlite3.Row, *, include_body: bool, fields: str = "full"
    ) -> dict[str, Any]:
        out = dict(row)
        if fields == "summary":
            summary = {key: out[key] for key in ITEM_SUMMARY_FIELDS if key in out}
            summary["is_done"] = is_done_effective(
                out["is_done"], out.get("metadata_json"), category=out.get("category")
            )
            summary["available"] = bool(out["available"])
            if include_body:
                summary["body"] = out.get("body")
            return summary
        metadata = json.loads(out.pop("metadata_json") or "{}")
        manifest = metadata.get("attachment_manifest") if isinstance(metadata, dict) else None
        if isinstance(manifest, list):
            # Download recipes are intentionally internal (see _public_attachment).
            metadata["attachment_manifest"] = [
                {key: value for key, value in entry.items() if key != "object_name"}
                if isinstance(entry, dict)
                else entry
                for entry in manifest
            ]
        out["metadata"] = metadata
        out["is_read"] = bool(out["is_read"])
        out["is_done"] = is_done_effective(out["is_done"], metadata, category=out.get("category"))
        out["available"] = bool(out["available"])
        if not include_body:
            out.pop("body", None)
        return out

    @staticmethod
    def _public_attachment(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["metadata"] = json.loads(out.pop("metadata_json") or "{}")
        out["available"] = bool(out["available"])
        # Download recipes are intentionally internal.
        out.pop("object_name", None)
        return out
