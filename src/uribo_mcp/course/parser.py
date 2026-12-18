"""BEEF+ course/detail HTML parsers.

The LMS has changed class names between releases, so this module primarily
uses URLs and data attributes (the stable parts of its rendered HTML) and only
uses CSS classes as fallbacks.  It has no browser, credential, or database
dependency by design.
"""
from __future__ import annotations

import hashlib
import mimetypes
import re
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from .models import Attachment, CourseContent, CoursePage
from .quill import quill_text

_ID_KEYS = ("materialId", "reportId", "assignmentId", "surveyId", "examinationId", "testId", "attendanceId", "infoId", "contentId", "id")
_CATEGORY_BY_KEY = {
    "materialId": "material", "reportId": "assignment", "assignmentId": "assignment",
    "surveyId": "survey", "examinationId": "test", "testId": "test",
    "attendanceId": "attendance", "infoId": "announcement",
}
_CATEGORY_BY_MODULE = {
    "material": "material",
    "information": "announcement",
    "announcement": "announcement",
    "report": "assignment",
    "assignment": "assignment",
    "test": "test",
    "examination": "test",
    "question": "survey",
    "survey": "survey",
    "attendance": "attendance",
}
_CATEGORY_WORDS = (("アンケート", "survey"), ("出席", "attendance"), ("テスト", "test"), ("試験", "test"), ("課題", "assignment"), ("レポート", "assignment"), ("お知らせ", "announcement"), ("教材", "material"), ("資料", "material"))
# BEEF+ marks what a row is with its class.  Titles are written by people, so a
# file named "第3回課題.pdf" or an announcement about 出席 says nothing about the
# row's kind; the class is checked before any word in the row.
_CATEGORY_BY_ROW_CLASS = {
    "materialCss": "material",
    "sortInformationBlock": "announcement",
    "sortExamBlock": "test",
    "sortSurveyBlock": "survey",
    "sortReportBlock": "assignment",
}


def _clean(value: str | None) -> str:
    return re.sub(r"[\s\u3000]+", " ", value or "").strip()


def _stable(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]


def _text(element: Tag | None) -> str:
    return _clean(element.get_text(" ", strip=True) if element else "")


def _iso(value: str) -> str | None:
    value = value.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    match = re.search(r"(20\d{2})[/.年-](\d{1,2})[/.月-](\d{1,2})(?:日)?(?:\s+(\d{1,2}):(\d{2}))?", value)
    if not match:
        return None
    year, month, day, hour, minute = match.groups()
    try:
        date = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0))
    except ValueError:
        return None
    return date.isoformat(timespec="minutes") if hour else date.date().isoformat()


def _href_id(href: str) -> tuple[str | None, str | None, str | None]:
    query = parse_qs(urlparse(href).query)
    idnumber = (query.get("idnumber") or [None])[0]
    for key in _ID_KEYS:
        if query.get(key):
            return idnumber, query[key][0], _CATEGORY_BY_KEY.get(key)
    return idnumber, None, None


def _row_class_category(element: Tag) -> str | None:
    row = element.find_parent(class_="course-result-list")
    for candidate in (element, row):
        if candidate is None:
            continue
        for name in candidate.get("class") or []:
            if name in _CATEGORY_BY_ROW_CLASS:
                return _CATEGORY_BY_ROW_CLASS[name]
    return None


def _category(element: Tag, href: str | None = None) -> str:
    if href:
        _, _, from_url = _href_id(href)
        if from_url:
            return from_url
    from_row = _row_class_category(element)
    if from_row:
        return from_row
    module = str(element.get("data-module") or element.get("data-type") or "").casefold()
    if module in _CATEGORY_BY_MODULE:
        return _CATEGORY_BY_MODULE[module]
    raw = " ".join([" ".join(element.get("class", [])), element.get("data-module", ""), element.get("data-type", ""), _text(element)])
    raw = raw.lower()
    for word, category in _CATEGORY_WORDS:
        if word.lower() in raw:
            return category
    return "material"


def _content_id(element: Tag, href: str | None, category: str, idnumber: str) -> str:
    if href:
        _, value, _ = _href_id(href)
        if value:
            return value
    for key in ("data-content-id", "data-id", "data-module-id", "id"):
        value = (element.get(key) or "").strip()
        if value:
            return value
    return "derived-" + _stable(idnumber, category, _text(element), href or "")


def _named_value(container: Tag, *names: str) -> str | None:
    lowered = {name.lower() for name in names}
    for element in container.select("input, [data-object-name], [data-resource-id]"):
        name = str(element.get("name") or element.get("id") or "").lower()
        if name in lowered:
            value = str(element.get("value") or "").strip()
            if value:
                return value
        for attribute in ("data-object-name", "data-resource-id", "data-content-id"):
            if attribute.replace("data-", "").replace("-", "") in {
                value.replace("-", "").lower() for value in lowered
            }:
                value = str(element.get(attribute) or "").strip()
                if value:
                    return value
    return None


def _attachments(container: Tag, base_url: str, idnumber: str) -> tuple[Attachment, ...]:
    attachments: list[Attachment] = []
    seen: set[str] = set()
    candidates = container.select(
        "a[href], a[onclick], button[onclick], button[value], "
        ".fileDownload, .downloadFile"
    )
    # Elements that qualify by the rules below come first, in page order. Only
    # then may a stored object alone make a file of what is left, so a row
    # that already yielded its download link keeps that link's name and URL.
    triggers = {"fileDownload", "downloadFile"}
    by_stored_object = sorted(
        candidates, key=lambda tag: not triggers & set(tag.get("class") or [])
    )
    ordered = [(tag, False) for tag in candidates]
    ordered += [(tag, True) for tag in by_stored_object]
    for anchor, object_suffices in ordered:
        classes = set(anchor.get("class") or [])
        is_report_download = "downloadFile" in classes
        is_known_trigger = is_report_download or "fileDownload" in classes
        raw_href = str(anchor.get("href") or anchor.get("value") or "").strip()
        onclick = str(anchor.get("onclick") or "")
        direct_target = " ".join((raw_href, onclick, _text(anchor)))
        direct_file = bool(
            anchor.has_attr("download")
            or re.search(
                r"\.(pdf|docx?|pptx?|xlsx?|csv|txt|jpe?g|png|gif|webp)"
                r"(?:$|[?#\s'\"])",
                direct_target,
                re.I,
            )
            or any(
                token in direct_target.lower()
                for token in (
                    "download",
                    "filedown",
                    "setfiledown",
                    "make/tempfile",
                )
            )
        )
        course_result = anchor.find_parent(class_="course-result-list")
        if not is_known_trigger and course_result is None and not direct_file:
            continue
        field_container = (
            course_result
            or anchor.parent
            or container
        )
        quoted = re.findall(r"""['"]([^'"]+)['"]""", onclick)
        href = urljoin(base_url, raw_href) if raw_href and not raw_href.startswith("javascript:") else None
        name = (
            _text(field_container.select_one(".fileName"))
            or _text(anchor)
            or anchor.get("download")
            or _named_value(
                field_container, "fileName", "displayName", "resourceName"
            )
            or "attachment"
        )
        # Course/content links are not attachments; download links and file-like names are.
        target_text = " ".join(filter(None, (href, onclick, name)))
        is_file = bool(
            anchor.has_attr("download")
            or re.search(
                r"\.(pdf|docx?|pptx?|xlsx?|csv|txt|jpe?g|png|gif|webp)(?:$|[?#\s'\"])",
                target_text,
                re.I,
            )
        )
        is_file = is_file or any(
            token in target_text.lower()
            for token in ("download", "filedown", "setfiledown", "make/tempfile")
        )
        # BEEF+ names the stored object next to every file it serves. A row
        # that carries one is a file whatever its extension (program sources,
        # notebooks, archives), which the extension list above cannot cover.
        stored_object = (
            anchor.get("data-object-name")
            or _text(field_container.select_one(".objectName"))
            or _named_value(field_container, "objectName", "object-name")
        )
        if not is_file and not (object_suffices and stored_object):
            continue
        resource_id = (
            anchor.get("data-resource-id")
            or _text(field_container.select_one(".resource_Id"))
            or _named_value(field_container, "resourceId", "resource-id")
        )
        content_id = (
            anchor.get("data-content-id")
            or _named_value(
                field_container, "dlMaterialId", "contentId", "materialId"
            )
        )
        report_id = _named_value(container, "reportId")
        if is_report_download and report_id:
            content_id = report_id
        object_name = stored_object
        if not object_name:
            object_name = next(
                (
                    value
                    for value in quoted
                    if "/" in value or re.search(r"\.[A-Za-z0-9]{2,6}$", value)
                ),
                None,
            )
        identity = str(resource_id or object_name or href or name)
        stable_id = "file/" + _stable(idnumber, str(content_id or ""), identity)
        if stable_id in seen:
            continue
        seen.add(stable_id)
        size_match = re.search(
            r"([\d,]+)\s*(?:bytes?|b)\b", _text(anchor.parent), re.I
        )
        open_end = (
            _text(field_container.select_one(".openEndDate"))
            or _named_value(
                field_container, "openEndDate", "openEndAt", "openEnd"
            )
        )
        scan_status = (
            _text(field_container.select_one(".scanStatus"))
            or _named_value(field_container, "scanStatus", "virusScanStatus")
        )
        mime_type = mimetypes.guess_type(name)[0]
        metadata = {"onclick": onclick} if onclick else {}
        if open_end:
            metadata["end_date_raw"] = open_end
        if is_report_download:
            metadata["download_kind"] = "report_submission"
            if report_id:
                metadata["report_id"] = report_id
        attachments.append(
            Attachment(
                stable_id,
                name,
                href,
                size_bytes=(
                    int(size_match.group(1).replace(",", "")) if size_match else None
                ),
                content_id=str(content_id) if content_id else None,
                resource_id=str(resource_id) if resource_id else None,
                object_name=str(object_name) if object_name else None,
                scan_status=scan_status,
                open_end_at=_iso(open_end or ""),
                mime_type=mime_type,
                metadata=metadata,
            )
        )
    return tuple(attachments)


def _date_fields(text: str) -> tuple[str | None, str | None, str | None]:
    published = deadline = until = None
    for label, value in re.findall(r"([^：:\n]{1,16})[：:]\s*([^\n]+)", text):
        date = _iso(value)
        if not date:
            continue
        if any(word in label for word in ("期限", "締切", "提出")):
            deadline = date
        elif any(word in label for word in ("公開終了", "終了", "利用期限")):
            until = date
        elif any(word in label for word in ("公開", "掲載", "作成")):
            published = date
    return published, deadline, until


_PERIOD = re.compile(
    r"(20\d{2}/\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)(?::\d{2})?\s*[～〜~]\s*"
    r"(20\d{2}/\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)"
)
_PERIOD_CATEGORIES = frozenset({"assignment", "test", "survey"})
_PERIOD_LABELS = ("提出期間", "受験期間", "回答期間", "実施期間", "公開期間")


def _period(element: Tag) -> tuple[str | None, str | None]:
    """Return (start, end) of a BEEF+ submission/answer period.

    Course pages put the dates in unlabelled ``timeStart``/``timeEnd`` cells
    (the labels live in a separate header row); detail pages show
    ``提出期間`` as a header followed by ``start ～ end`` spans.
    """
    start_el = element.select_one(".timeStart, [class*='time-start']:not(.sortable)")
    end_el = element.select_one(".timeEnd, [class*='time-end']:not(.sortable)")
    start, end = _iso(_text(start_el)), _iso(_text(end_el))
    if end:
        return start, end
    for header in element.select(".contents-header, .contents-header-txt"):
        if not any(label in _text(header) for label in _PERIOD_LABELS):
            continue
        area = header.find_next_sibling()
        match = _PERIOD.search(_text(area)) if area else None
        if match:
            return _iso(match.group(1)), _iso(match.group(2))
    match = _PERIOD.search(_text(element))
    if match:
        return _iso(match.group(1)), _iso(match.group(2))
    return None, None


def _status(text: str) -> str | None:
    if any(word in text for word in ("未提出", "未回答", "未受験")):
        return "not_submitted"
    if any(word in text for word in ("提出済", "回答済", "受験済", "完了", "期限内提出", "期限後提出", "期間外提出済")):
        return "submitted"
    if "下書き" in text:
        return "draft"
    return None


def _survey_status(element: Tag) -> str | None:
    """Read a survey row only from the links in its control menu.

    The title link is a ``take`` link in some rows and does not say whether the
    survey was answered; the menu shows ``takeresult`` once it has been.
    """
    menu = element.select_one(".control-menu") or element.select_one(".control-list-txt")
    if menu is None:
        return None
    links = [str(anchor.get("href") or "") for anchor in menu.select("a[href]")]
    if any("takeresult" in href for href in links):
        return "submitted"
    if any("/surveys/take?" in href for href in links):
        return "not_submitted"
    return None


def _exam_status(element: Tag) -> str | None:
    """Read a test row from its answer-state cell only.

    An empty cell means BEEF+ shows no state; it is not a claim that the test
    was not taken.
    """
    answer = element.select_one(".exAnswerStatus")
    if answer is None:
        return None
    answer_text = _text(answer)
    if not answer_text:
        return None
    if "解答済" in answer_text:
        return "submitted"
    return _status(answer_text)


def _row_status(element: Tag, category: str, raw_text: str) -> str | None:
    """Read the state from the cell that shows it for this kind of row.

    Reading the whole row would pick up words in titles (a material called
    "テスト" is not a test).
    """
    classes = set(element.get("class") or [])
    if "sortExamBlock" in classes or category == "test":
        return _exam_status(element)
    if "sortSurveyBlock" in classes or category == "survey":
        return _survey_status(element)
    return _status(raw_text)


_TITLE_SELECTORS = (
    ".title, .contents-title, .material-title, .report-title, "
    ".fileDownload, .course-view-material-file-name, "
    ".material-file-name, h1, h2, h3, h4, a"
)
_MATERIAL_TITLE_CLASSES = frozenset({"material-file-name", "fileDownload"})


def _legacy_title(element: Tag) -> str:
    """Return the title produced by the pre-fix selector (outer element text)."""
    candidate = element.select_one(_TITLE_SELECTORS)
    return _text(candidate) or _text(element).split(" ")[0]


def _title(element: Tag) -> str:
    candidate = element.select_one(_TITLE_SELECTORS)
    if candidate is not None and not _MATERIAL_TITLE_CLASSES.intersection(
        candidate.get("class") or ()
    ):
        inner = candidate.select_one(".material-file-name, .fileDownload")
        if inner is not None and _text(inner):
            candidate = inner
    return _text(candidate) or _text(element).split(" ")[0]


def _content_candidates(soup: BeautifulSoup) -> list[Tag]:
    selectors = (
        "[data-module]",
        "[data-content-id]",
        ".material, .contents-material, .course-content, .contents-item, "
        ".result_list_line, .course-result-list",
    )
    candidates: list[Tag] = []
    seen: set[int] = set()
    for selector in selectors:
        for element in soup.select(selector):
            if id(element) not in seen:
                seen.add(id(element))
                candidates.append(element)
    # Link-only layouts are common after a responsive theme upgrade.
    for link in soup.select("a[href]"):
        _, content_id, category = _href_id(link["href"])
        if content_id and category and id(link) not in seen:
            seen.add(id(link))
            candidates.append(link)
    return candidates


_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_YEAR_TERM = re.compile(r"^(20\d{2})\s+(\S.*)$")
_INSTRUCTOR_SEPARATORS = re.compile(r"[,，、]")


def _schedule_text(value: str) -> str | None:
    """Turn ``後期/木曜日/３時限`` (term/day/period) into ``木曜日 3 限``."""
    parts = [_clean(part) for part in value.translate(_FULLWIDTH_DIGITS).split("/")]
    if len(parts) < 3:
        return None
    day = next((part for part in parts[1:] if re.fullmatch(r"[月火水木金土日]曜日?", part)), None)
    period = next((m.group(1) for part in parts[1:] if (m := re.fullmatch(r"(\d+)\s*(?:時限|限)", part))), None)
    if not day or not period:
        return None
    return f"{day if day.endswith('曜日') else day + '曜日'} {period} 限"


def _course_header(soup: BeautifulSoup, html: str) -> dict | None:
    """Read the title bar of a BEEF+ course page (``.course-header``).

    The bar shows ``年度 学期``, the timetable code and the course name in three
    spans, then labelled fields (担当, 開講学期) and, as Quill scripts, the
    course summary and the lesson information.  Returns ``None`` when the page
    shows none of them, so a caller can tell "not read" from "empty".  A value
    the page does not show is ``None`` (instructors: an empty list).
    """
    root = soup.select_one(".course-header") or soup
    spans = [_text(span) for span in root.select(".course-title-txt a.course-info-txt > span")]
    labelled: dict[str, Tag] = {}
    for line in root.select(".course-view-title-txt"):
        cells = line.find_all("span", recursive=False)
        if len(cells) >= 2:
            labelled.setdefault(_text(cells[0]), cells[1])
    summary = quill_text(html, "courseContents")
    online_info = quill_text(html, "onlineContents")
    online_updated = _text(soup.select_one(".online-update-txt"))
    if not (spans or labelled or summary or online_info):
        return None

    academic_year: int | None = None
    term: str | None = None
    if spans and (match := _YEAR_TERM.match(spans[0].translate(_FULLWIDTH_DIGITS))):
        academic_year, term = int(match.group(1)), match.group(2).strip()
    offered = _text(labelled.get("開講学期"))
    if term is None and offered:
        term = _clean(offered.split("/")[0]) or None
    instructors = [
        name
        for raw in _INSTRUCTOR_SEPARATORS.split(_text(labelled.get("担当")))
        if (name := _clean(raw))
    ]
    online_updated_at = None
    if online_updated:
        online_updated_at = _iso(online_updated) or re.sub(r"^更新日時[:：]\s*", "", online_updated) or None
    return {
        "title": (spans[2] if len(spans) > 2 else "") or None,
        "course_code": (spans[1] if len(spans) > 1 else "") or None,
        "academic_year": academic_year,
        "term": term,
        "instructors": instructors,
        "schedule_text": _schedule_text(offered) if offered else None,
        "summary": summary or None,
        "online_info": online_info or None,
        "online_updated_at": online_updated_at,
    }


def parse_course_page(html: str, *, idnumber: str | None = None, base_url: str = "https://beefplus.center.kobe-u.ac.jp") -> dict:
    """Parse a course page without side effects.

    Returns ``CoursePage.to_dict()``. Content ``stable_id`` values use LMS IDs
    whenever present and a deterministic SHA-256 fallback otherwise.
    """
    soup = BeautifulSoup(html, "html.parser")
    page_id = idnumber or (soup.select_one("input[name=idnumber]") or {}).get("value") or "unknown"
    header = _course_header(soup, html)
    heading = soup.select_one("#courseName, .course-name, .course-title, h1")
    title = (header or {}).get("title") or _text(heading) or page_id
    overview_el = soup.select_one("#courseOverview, .course-overview, .course-description, .course-summary")
    overview = _text(overview_el) or (header or {}).get("summary") or None
    contents: list[CourseContent] = []
    legacy_titles: list[str | None] = []
    seen: set[str] = set()
    for element in _content_candidates(soup):
        link = element if element.name == "a" and element.has_attr("href") else element.select_one("a[href]")
        href = urljoin(base_url, link["href"]) if link else None
        category = _category(element, href)
        content_id = _content_id(element, href, category, page_id)
        stable_id = f"{category}/{page_id}/{content_id}"
        if stable_id in seen:
            continue
        content_title = _title(element)
        if not content_title:
            continue
        seen.add(stable_id)
        legacy_title = (
            legacy
            if category == "material" and (legacy := _legacy_title(element)) != content_title
            else None
        )
        raw_text = _text(element)
        published, deadline, until = _date_fields(raw_text)
        available_from = None
        if category in _PERIOD_CATEGORIES:
            available_from, period_end = _period(element)
            deadline = deadline or period_end
        group = element.find_parent(class_=re.compile(r"group|section|topic", re.I))
        group_title = _text(group.select_one("h1,h2,h3,h4,.title,.group-title")) if group else None
        attachments = _attachments(element, base_url, page_id)
        body_el = element.select_one(".description, .contents-description, .summary, .detail")
        query = parse_qs(urlparse(href).query) if href else {}
        metadata = {
            key: values[0]
            for key, values in query.items()
            if values
            and key
            in {
                "idnumber",
                "informationId",
                "infoId",
                "rishunen",
                "materialId",
                "reportId",
                "testId",
                "surveyId",
                "attendanceId",
            }
        }
        hidden_rishunen = _named_value(element, "rishunen")
        if hidden_rishunen:
            metadata["rishunen"] = hidden_rishunen
        contents.append(CourseContent(
            stable_id=stable_id, category=category, title=content_title, url=href,
            body=_text(body_el) or None, published_at=published, deadline=deadline,
            available_from=available_from, available_until=until, submission_status=_row_status(element, category, raw_text), group_title=group_title or None,
            attachments=attachments, metadata=metadata,
        ))
        legacy_titles.append(legacy_title)
    result = CoursePage(str(page_id), title, overview, tuple(contents), header).to_dict()
    for item_dict, legacy_title in zip(result["contents"], legacy_titles, strict=True):
        item_dict["legacy_title"] = legacy_title
    return result


def _contents_field(root: Tag) -> str | None:
    """Return the value of the ``内容`` field shown on a BEEF+ detail page."""
    for header in root.select(".contents-header-txt"):
        if _text(header) != "内容":  # exact: "提出内容" is the student's own input field
            continue
        area = header.find_next_sibling(class_="contents-input-area")
        if area is None:
            continue
        value = _text(area)
        if value:
            return value
    return None


def _parse_detail(html: str, *, category: str, idnumber: str | None, content_id: str | None, base_url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("#modalContents, #contents, .modal-body, .detail, main") or soup
    title = _text(root.select_one(".title, .contents-title, h1, h2, h3")) or "Untitled"
    text = _text(root)
    inferred_id, url_id, _ = _href_id(next((a["href"] for a in root.select("a[href]") if _href_id(a["href"])[1]), ""))
    resolved_course = idnumber or inferred_id or "unknown"
    resolved_content = content_id or url_id or "derived-" + _stable(category, resolved_course, title, text)
    published, deadline, until = _date_fields(text)
    available_from = None
    if category in _PERIOD_CATEGORIES:
        available_from, period_end = _period(root)
        deadline = deadline or period_end
    body_el = root.select_one(".body, .description, .detail-body, .contents-detail")
    body = _text(body_el) or text or None
    if category == "assignment":
        # An assignment's text is data in a Quill script, not markup (B-26).
        # The 内容 field is the only fallback; the page's own header labels are
        # not part of the body.
        body = (
            quill_text(html, "reportContents")
            or _contents_field(root)
            or _text(root.select_one(".body, .description, .detail-body"))
            or None
        )
    elif category == "announcement":
        # An announcement's text is data in a Quill script (BEEF+ spells the
        # editor name "inofrmationDetailParts").  Do not fall back to
        # .contents-detail (metadata rows like コース名) or the whole page text.
        body = (
            quill_text(html, "inofrmationDetailParts")
            or _text(root.select_one(".body, .description, .detail-body"))
            or None
        )
    content = CourseContent(
        stable_id=f"{category}/{resolved_course}/{resolved_content}", category=category,
        title=title, url=None, body=body, published_at=published,
        deadline=deadline, available_from=available_from, available_until=until,
        submission_status=_status(text),
        attachments=_attachments(root, base_url, resolved_course),
    )
    return content.to_dict()


def parse_announcement_detail(html: str, *, idnumber: str | None = None, info_id: str | None = None, base_url: str = "https://beefplus.center.kobe-u.ac.jp") -> dict:
    """Parse the HTML returned by BEEF+'s announcement detail modal."""
    return _parse_detail(html, category="announcement", idnumber=idnumber, content_id=info_id, base_url=base_url)


def parse_assignment_detail(html: str, *, idnumber: str | None = None, report_id: str | None = None, base_url: str = "https://beefplus.center.kobe-u.ac.jp") -> dict:
    """Parse an assignment detail page; it never opens a submission form."""
    return _parse_detail(html, category="assignment", idnumber=idnumber, content_id=report_id, base_url=base_url)
