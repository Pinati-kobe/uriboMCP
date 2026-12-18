"""Pure-ish ingestion services connecting parsers, storage, and read-only clients."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlparse

from uribo_mcp.config import Settings
from uribo_mcp.course.client import BeefReadOnlyClient, DownloadedFile
from uribo_mcp.course.parser import (
    parse_announcement_detail,
    parse_assignment_detail,
    parse_course_page,
)
from uribo_mcp.documents.extractor import (
    DocumentLimits,
    DocumentResult,
    extract_document,
    reads_without_ocr,
)
from uribo_mcp.documents.ocr import TesseractCliBackend
from uribo_mcp.models import AttachmentRecord, CourseRecord, ItemRecord
from uribo_mcp.repository import Repository, canonical_json, content_hash

LOGGER = logging.getLogger(__name__)
DETAIL_CATEGORIES = {"announcement", "assignment"}
# Course-page fields that change whenever a detail page would show something new
# (status, period, attachments). Rows whose fingerprint is unchanged keep the
# detail data already stored and are not reopened.
_FINGERPRINT_FIELDS = (
    "category",
    "title",
    "url",
    "body",
    "published_at",
    "deadline",
    "available_from",
    "available_until",
    "submission_status",
    "group_title",
)
_FINGERPRINT_KEY = "detail_fingerprints:{source}:{idnumber}"


def summary_fingerprint(content: dict[str, Any], extra: Any = None) -> str:
    """Hash of what a course-page row shows about an item (no detail data)."""
    return content_hash(
        {
            **{name: content.get(name) for name in _FINGERPRINT_FIELDS},
            "attachments": sorted(
                str(attachment.get("stable_id"))
                for attachment in content.get("attachments") or []
            ),
            "extra": extra,
        }
    )
METADATA_ONLY_CATEGORIES = {"test", "survey", "attendance"}
AttachmentSyncOutcome = Literal["downloaded", "reused", "failed"]
DetailStatus = Literal["not_requested", "ok", "failed"]


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def ingest_items(
    repository: Repository,
    items: Iterable[dict[str, Any]],
    *,
    course_lookup: dict[str, int] | None = None,
) -> dict[str, Any]:
    """UPSERT canonical legacy scraper rows and return deterministic counters."""
    course_lookup = course_lookup or {}
    created = updated = unchanged = 0
    seen: list[str] = []
    for item in items:
        data = dict(item)
        idnumber = _idnumber_from_item(data)
        if idnumber and not data.get("course_id"):
            data["course_id"] = course_lookup.get(idnumber)
        result = repository.upsert_item(ItemRecord(**_item_fields(data)))
        seen.append(data["source_id"])
        if result.created:
            created += 1
        elif result.changed_fields:
            updated += 1
        else:
            unchanged += 1
    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "seen_source_ids": seen,
    }


def _item_fields(value: dict[str, Any]) -> dict[str, Any]:
    names = {
        "source",
        "source_id",
        "category",
        "title",
        "body",
        "url",
        "course_name",
        "course_id",
        "published_at",
        "deadline",
        "remote_updated_at",
        "metadata",
    }
    return {name: value.get(name) for name in names if name in value}


def _idnumber_from_item(item: dict[str, Any]) -> str | None:
    metadata = item.get("metadata") or {}
    if metadata.get("idnumber"):
        return str(metadata["idnumber"])
    parts = str(item.get("source_id") or "").split("/")
    if len(parts) >= 3 and parts[1] not in {"info", "unknown"}:
        return parts[1]
    query = parse_qs(urlparse(str(item.get("url") or "")).query)
    return (query.get("idnumber") or [None])[0]


class AttachmentDownloader(Protocol):
    def download_attachment(
        self,
        attachment: dict[str, Any],
        *,
        destination_dir: Path,
        max_bytes: int = ...,
    ) -> DownloadedFile: ...


class AttachmentIngestor:
    """Download, cache and extract attachments for any read-only LMS client."""

    def __init__(
        self,
        *,
        settings: Settings,
        repository: Repository,
        downloader: AttachmentDownloader,
        pause: Callable[[], None],
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.downloader = downloader
        self.pause = pause

    def sync_item_attachments(
        self,
        *,
        item_id: int,
        course_id: int,
        idnumber: str,
        attachments: list[dict[str, Any]],
    ) -> dict[str, int]:
        counts = {"downloaded": 0, "reused": 0, "failed": 0, "unavailable": 0}
        seen = []
        for attachment in attachments:
            seen.append(str(attachment["stable_id"]))
            try:
                outcome = self._sync_attachment(
                    attachment,
                    item_id=item_id,
                    course_id=course_id,
                    idnumber=idnumber,
                )
                counts[outcome] += 1
                if outcome == "downloaded":
                    self.pause()
            except Exception as exc:  # Continue other course material.
                LOGGER.warning(
                    "attachment sync failed for %s: %s",
                    attachment.get("name"),
                    exc,
                )
                counts["failed"] += 1
                self.pause()
        counts["unavailable"] = self.repository.mark_attachments_missing(
            item_id=item_id,
            seen_stable_keys=seen,
            course_id=course_id,
        )
        return counts

    def _sync_attachment(
        self,
        attachment: dict[str, Any],
        *,
        item_id: int,
        course_id: int,
        idnumber: str,
    ) -> AttachmentSyncOutcome:
        scan_status = str(attachment.get("scan_status") or "").casefold()
        if scan_status in {"infected", "unsafe", "ng", "blocked", "error"}:
            LOGGER.warning("blocked unsafe attachment: %s", attachment.get("name"))
            return "failed"
        metadata = {**(attachment.get("metadata") or {}), "idnumber": idnumber}
        record = AttachmentRecord(
            stable_key=str(attachment["stable_id"]),
            file_name=str(attachment["name"]),
            display_name=str(attachment["name"]),
            item_id=item_id,
            course_id=course_id,
            content_id=attachment.get("content_id"),
            resource_id=attachment.get("resource_id"),
            mime_type=attachment.get("mime_type"),
            source_url=attachment.get("url"),
            object_name=attachment.get("object_name"),
            scan_status=attachment.get("scan_status"),
            open_end_at=attachment.get("open_end_at"),
            metadata=metadata,
        )
        saved = self.repository.upsert_attachment(record)
        row = self.repository.conn.execute(
            "SELECT * FROM attachments WHERE id=?", (saved.id,)
        ).fetchone()
        cached_path = self._cached_attachment_path(
            row,
            changed_fields=saved.changed_fields,
        )
        if cached_path is not None:
            if row["extract_status"] == "unsupported" and reads_without_ocr(
                cached_path
            ):
                self._reread_cached(saved.id, cached_path)
            return "reused"
        previous_sha = row["sha256"] if row else None
        target_dir = (
            self.settings.paths.cache_dir
            / "attachments"
            / str(course_id)
            / str(saved.id)
        )
        try:
            downloaded = self.downloader.download_attachment(
                {**attachment, "metadata": metadata},
                destination_dir=target_dir,
                max_bytes=self.settings.documents.max_file_bytes,
            )
            result = self._extract(downloaded.path)
            if (
                previous_sha
                and previous_sha == result.sha256
                and row
                and row["extract_status"] == "ok"
            ):
                return "downloaded"
            self._store_text(
                saved.id,
                result,
                path=downloaded.path,
                size_bytes=downloaded.size_bytes,
            )
            return (
                "downloaded"
                if result.status in {"ok", "unsupported", "password_required"}
                else "failed"
            )
        except Exception as exc:
            self.repository.replace_document_text(
                saved.id,
                [],
                [],
                status="error",
                method=None,
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

    def _extract(self, path: Path) -> DocumentResult:
        limits = DocumentLimits(
            max_bytes=self.settings.documents.max_file_bytes,
            max_pages=self.settings.documents.max_pdf_pages,
            chunk_chars=self.settings.documents.chunk_chars,
            chunk_overlap_chars=self.settings.documents.chunk_overlap_chars,
            ocr_min_native_chars=self.settings.documents.ocr_min_chars_per_page,
        )
        ocr = (
            TesseractCliBackend(
                self.settings.documents.tesseract_command,
                default_language=self.settings.documents.ocr_languages,
            )
            if self.settings.features.ocr
            else None
        )
        return extract_document(
            path,
            limits=limits,
            ocr_backend=ocr,
            office_documents=self.settings.features.office_documents,
        )

    def _store_text(
        self,
        attachment_id: int,
        result: DocumentResult,
        *,
        path: Path,
        size_bytes: int,
    ) -> None:
        pages = [
            {
                "page_number": page.number,
                "text": page.text,
                "extraction_method": page.source,
            }
            for page in result.pages
        ]
        chunks = [
            {
                "chunk_index": chunk.index,
                "page_start": chunk.page_start,
                "page_end": chunk.page_end,
                "text": chunk.text,
            }
            for chunk in result.chunks
        ]
        methods = sorted({page.source for page in result.pages})
        self.repository.replace_document_text(
            attachment_id,
            pages,
            chunks,
            status=result.status,
            method="+".join(methods) or None,
            sha256=result.sha256,
            size_bytes=size_bytes,
            local_path=str(path),
            error_message=result.error,
        )

    def _reread_cached(self, attachment_id: int, path: Path) -> None:
        """Read a cached file that an older version could not, without a download.

        Anything short of readable text leaves the stored row as it is, so a
        file that still cannot be read is not rewritten on every sync.
        """
        try:
            result = self._extract(path)
            if result.status != "ok":
                return
            self._store_text(
                attachment_id, result, path=path, size_bytes=path.stat().st_size
            )
        except Exception as exc:
            LOGGER.warning("re-reading cached attachment %s failed: %s", path.name, exc)

    @staticmethod
    def _cached_attachment_path(
        row: Any,
        *,
        changed_fields: tuple[str, ...],
    ) -> Path | None:
        if row is None or not row["local_path"] or not row["sha256"]:
            return None
        changed = set(changed_fields)
        if "object_name" in changed:
            return None
        if not row["object_name"] and changed.intersection(
            {"resource_id", "content_id", "source_url", "file_name"}
        ):
            return None
        path = Path(str(row["local_path"]))
        try:
            if not path.is_file():
                return None
            expected_size = row["size_bytes"]
            if expected_size is not None and path.stat().st_size != int(expected_size):
                return None
        except OSError:
            return None
        return path


class CourseIngestor:
    """Synchronize course pages without invoking test/survey/attendance actions."""

    def __init__(
        self,
        *,
        settings: Settings,
        repository: Repository,
        client: BeefReadOnlyClient,
        pause: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.client = client
        self.pause = pause or (
            lambda: time.sleep(self.settings.sync.request_interval_seconds)
        )
        self.attachments = AttachmentIngestor(
            settings=settings,
            repository=repository,
            downloader=client,
            pause=self.pause,
        )

    def sync_course(
        self,
        *,
        idnumber: str,
        known_name: str | None = None,
        source: str = "beef",
        known_deadlines: dict[str, str] | None = None,
        skip_unchanged_details: bool = False,
    ) -> dict[str, Any]:
        """Sync one course page.

        ``known_deadlines`` maps ``stable_id`` to a deadline taken from another
        page (BEEF+'s task list); it fills content whose own deadline is empty.

        With ``skip_unchanged_details`` an assignment/announcement whose
        course-page row is unchanged since its detail page was last read is
        left as stored instead of reopening the detail page.
        """
        html = self.client.fetch_course(idnumber)
        page = parse_course_page(html, idnumber=idnumber, base_url=self.client.base_url)
        record = self._course_record(
            page,
            source=source,
            idnumber=idnumber,
            known_name=known_name,
        )
        course_name = record.course_name
        course_result = self.repository.upsert_course(record)
        course_id = course_result.id
        counts = {
            "course_id": course_id,
            "items_created": 0,
            "items_updated": 0,
            "attachments_downloaded": 0,
            "attachments_reused": 0,
            "attachments_failed": 0,
        }
        counts["details_fetched"] = 0
        counts["details_skipped"] = 0
        seen: list[str] = []
        fingerprint_key = _FINGERPRINT_KEY.format(source=source, idnumber=idnumber)
        stored_fingerprints = self._load_fingerprints(fingerprint_key)
        fingerprints: dict[str, str] = {}
        for content in page["contents"]:
            category = str(content["category"])
            stable_id = str(content["stable_id"])
            detail_status: DetailStatus = "not_requested"
            # Safety invariant: metadata-only activities are never opened.
            if category in DETAIL_CATEGORIES:
                fingerprint = summary_fingerprint(
                    content, (known_deadlines or {}).get(stable_id)
                )
                if (
                    skip_unchanged_details
                    and stored_fingerprints.get(stable_id) == fingerprint
                    and self._is_available(source, stable_id)
                ):
                    fingerprints[stable_id] = fingerprint
                    seen.append(stable_id)
                    counts["details_skipped"] += 1
                    continue
                detail_status, content = self._fetch_detail(content, idnumber=idnumber)
                # Rows without a request (e.g. a PDF listed under an assignment
                # heading, or an announcement with a derived ID) send no
                # request, so they need no polite pause.
                if detail_status != "not_requested":
                    counts["details_fetched"] += 1
                    self.pause()
                if detail_status == "ok":
                    fingerprints[stable_id] = fingerprint
            elif category in METADATA_ONLY_CATEGORIES:
                content = {
                    **content,
                    "body": None,
                    "metadata": {
                        **(content.get("metadata") or {}),
                        "read_policy": "metadata_only",
                    },
                }
            stored_row = (
                self._stored_item_row(source, stable_id)
                if detail_status == "failed"
                else None
            )
            item = self._build_item_record(
                content,
                source=source,
                category=category,
                course_name=course_name,
                course_id=course_id,
                idnumber=idnumber,
                known_deadlines=known_deadlines,
                stored_row=stored_row,
            )
            item_result = self.repository.upsert_item(item)
            seen.append(item.source_id)
            if item_result.created:
                counts["items_created"] += 1
            elif item_result.changed_fields:
                counts["items_updated"] += 1
            if category not in METADATA_ONLY_CATEGORIES and detail_status != "failed":
                attachment_counts = self.sync_item_attachments(
                    item_id=item_result.id,
                    course_id=course_id,
                    idnumber=idnumber,
                    attachments=list(content.get("attachments") or []),
                )
                counts["attachments_downloaded"] += attachment_counts["downloaded"]
                counts["attachments_reused"] += attachment_counts["reused"]
                counts["attachments_failed"] += attachment_counts["failed"]
        self._save_fingerprints(fingerprint_key, fingerprints)
        counts["items_unavailable"] = self.repository.mark_items_missing(
            source=source,
            seen_source_ids=seen,
            course_id=course_id,
            categories=[
                "material",
                "announcement",
                "assignment",
                "test",
                "survey",
                "attendance",
            ],
        )
        return counts

    def _course_record(
        self,
        page: dict[str, Any],
        *,
        source: str,
        idnumber: str,
        known_name: str | None,
    ) -> CourseRecord:
        """Build the full course row a page describes.

        A value the page does not show (no title bar, an empty field) keeps what
        the row already holds, so one unreadable page does not blank the term or
        summary stored by an earlier sync.

        The name is the timetable's (``known_name``) when there is one: it is
        copied into every item's ``course_name``, a tracked field, so changing
        its origin would write a revision for every item.  The page's own name
        is for courses the timetable does not list.
        """
        header = page.get("header") or {}
        stored = self.repository.get_course_row(source, idnumber)

        def kept(value: Any, column: str) -> Any:
            if value is not None and value != []:
                return value
            return stored[column] if stored is not None else None

        parsed_name = str(page.get("title") or "").strip()
        if parsed_name == idnumber:
            parsed_name = ""
        stored_name = stored["course_name"] if stored is not None else None
        course_name = (
            known_name
            or parsed_name
            or (stored_name if stored_name != idnumber else None)
            or idnumber
        )
        stored_metadata: dict[str, Any] = {}
        if stored is not None:
            try:
                loaded = json.loads(stored["metadata_json"] or "{}")
            except (TypeError, ValueError):
                loaded = {}
            stored_metadata = loaded if isinstance(loaded, dict) else {}
        metadata = {
            **stored_metadata,
            **{
                key: header[key]
                for key in ("online_info", "online_updated_at")
                if header.get(key) is not None
            },
        }
        stored_instructors: list[str] = []
        if stored is not None:
            try:
                loaded_names = json.loads(stored["instructors_json"] or "[]")
            except (TypeError, ValueError):
                loaded_names = []
            stored_instructors = loaded_names if isinstance(loaded_names, list) else []
        return CourseRecord(
            source=source,
            idnumber=idnumber,
            course_name=course_name,
            course_code=kept(header.get("course_code"), "course_code"),
            academic_year=kept(header.get("academic_year"), "academic_year"),
            term=kept(header.get("term"), "term"),
            instructors=header.get("instructors") or stored_instructors,
            schedule_text=kept(header.get("schedule_text"), "schedule_text"),
            summary=kept(header.get("summary") or page.get("overview"), "summary"),
            source_url=f"{self.client.base_url}/lms/course?idnumber={idnumber}",
            metadata=metadata,
        )

    def sync_item_attachments(
        self,
        *,
        item_id: int,
        course_id: int,
        idnumber: str,
        attachments: list[dict[str, Any]],
    ) -> dict[str, int]:
        return self.attachments.sync_item_attachments(
            item_id=item_id,
            course_id=course_id,
            idnumber=idnumber,
            attachments=attachments,
        )

    def _load_fingerprints(self, key: str) -> dict[str, str]:
        row = self.repository.conn.execute(
            "SELECT value FROM user_preferences WHERE key=?", (key,)
        ).fetchone()
        try:
            value = json.loads(row[0]) if row else {}
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _save_fingerprints(self, key: str, fingerprints: dict[str, str]) -> None:
        self.repository.conn.execute(
            """INSERT INTO user_preferences(key,value,updated_at)
               VALUES(?,?,datetime('now'))
               ON CONFLICT(key) DO UPDATE SET
                 value=excluded.value, updated_at=excluded.updated_at""",
            (key, canonical_json(fingerprints)),
        )
        self.repository.conn.commit()

    def _is_available(self, source: str, stable_id: str) -> bool:
        row = self.repository.conn.execute(
            "SELECT available FROM items WHERE source=? AND source_id=?",
            (source, stable_id),
        ).fetchone()
        return bool(row and row[0])

    def _stored_item_row(self, source: str, source_id: str) -> Any:
        return self.repository.conn.execute(
            """SELECT body, published_at, deadline, metadata_json
               FROM items WHERE source=? AND source_id=?""",
            (source, source_id),
        ).fetchone()

    @staticmethod
    def _build_item_record(
        content: dict[str, Any],
        *,
        source: str,
        category: str,
        course_name: str,
        course_id: int,
        idnumber: str,
        known_deadlines: dict[str, str] | None,
        stored_row: Any,
    ) -> ItemRecord:
        if stored_row is not None:
            body = stored_row["body"]
            published_at = stored_row["published_at"]
            deadline = stored_row["deadline"]
            metadata = _json_object(stored_row["metadata_json"])
        else:
            body = content.get("body")
            published_at = content.get("published_at")
            deadline = (
                content.get("deadline")
                or (known_deadlines or {}).get(str(content["stable_id"]))
                or content.get("available_until")
            )
            metadata = {
                "idnumber": idnumber,
                "available_from": content.get("available_from"),
                "available_until": content.get("available_until"),
                "submission_status": content.get("submission_status"),
                "group_title": content.get("group_title"),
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
                    for attachment in content.get("attachments") or []
                ],
                **(content.get("metadata") or {}),
            }
        return ItemRecord(
            source=source,
            source_id=str(content["stable_id"]),
            category=category,
            title=str(content["title"]),
            body=body,
            url=content.get("url"),
            course_name=course_name,
            course_id=course_id,
            published_at=published_at,
            deadline=deadline,
            metadata=metadata,
            legacy_title=(
                content.get("legacy_title") if category == "material" else None
            ),
        )

    def _fetch_detail(
        self, content: dict[str, Any], *, idnumber: str
    ) -> tuple[DetailStatus, dict[str, Any]]:
        category = content["category"]
        url = str(content.get("url") or "")
        source_id = str(content["stable_id"]).rsplit("/", 1)[-1]
        if category == "assignment" and not url:
            return "not_requested", content
        if category == "announcement" and source_id.startswith("derived-"):
            # The parser could not find an informationId; posting the derived
            # one would only ask BEEF+ for a record that does not exist.
            return "not_requested", content
        if category not in ("assignment", "announcement"):
            return "not_requested", content
        try:
            if category == "assignment":
                query = parse_qs(urlparse(url).query)
                detail = parse_assignment_detail(
                    self.client.fetch_assignment_detail(url),
                    idnumber=idnumber,
                    report_id=(query.get("reportId") or [None])[0],
                    base_url=self.client.base_url,
                )
            else:
                detail = parse_announcement_detail(
                    self.client.fetch_announcement_detail(
                        information_id=source_id,
                        idnumber=idnumber,
                        rishunen=(content.get("metadata") or {}).get("rishunen"),
                    ),
                    idnumber=idnumber,
                    info_id=source_id,
                    base_url=self.client.base_url,
                )
        except Exception as exc:
            LOGGER.warning("detail fetch failed for %s: %s", content.get("stable_id"), exc)
            return "failed", content
        return "ok", self._merge_content(content, detail)

    @staticmethod
    def _merge_content(
        summary: dict[str, Any], detail: dict[str, Any]
    ) -> dict[str, Any]:
        result = dict(summary)
        for name in (
            "body",
            "published_at",
            "deadline",
            "available_from",
            "available_until",
            "submission_status",
        ):
            if detail.get(name) is not None:
                result[name] = detail[name]
        combined = {
            attachment["stable_id"]: attachment
            for attachment in (
                list(summary.get("attachments") or [])
                + list(detail.get("attachments") or [])
            )
        }
        result["attachments"] = list(combined.values())
        return result


__all__ = ["AttachmentDownloader", "AttachmentIngestor", "CourseIngestor", "ingest_items"]
