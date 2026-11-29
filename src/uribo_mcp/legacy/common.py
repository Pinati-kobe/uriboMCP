from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from typing import Any


def clean(text: str | None) -> str:
    return re.sub(r"[\s　]+", " ", text or "").strip()


def normalize_text(text: str | None) -> str:
    """Normalize Japanese full-width and whitespace variations for matching."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# Categories a student acts on; only these can be done by an LMS submission.
ACTIONABLE_CATEGORIES = frozenset({"assignment", "test", "survey"})


def is_done_effective(is_done: Any, metadata: Any = None, *, category: str | None) -> bool:
    """Done when the user marked it (``is_done``) or the LMS reports it submitted.

    ``metadata`` is the item's ``metadata_json`` text or its decoded dict.  Only
    the exact ``submitted`` value counts; ``not_submitted``/``draft``/missing do
    not.  The submission route applies to ``ACTIONABLE_CATEGORIES`` only: the
    course-page parser derives a status from the text of every kind of content,
    so an announcement or material mentioning e.g. 「完了」 must not be hidden.
    A user-set ``is_done`` counts for any category.  Read-only: sync never
    writes ``is_done``, which the user owns.
    """
    if bool(is_done):
        return True
    if category not in ACTIONABLE_CATEGORIES:
        return False
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata or "{}")
        except ValueError:
            return False
    return isinstance(metadata, dict) and metadata.get("submission_status") == "submitted"


def row_metadata(row: Any) -> Any:
    """``metadata_json`` of a DB row or dict, or ``None`` when it was not selected."""
    keys = row.keys() if hasattr(row, "keys") else ()
    return row["metadata_json"] if "metadata_json" in keys else None


def is_actionable_open(category: str | None, is_done: Any, deadline: str | None, metadata: Any = None) -> bool:
    return category in ACTIONABLE_CATEGORIES and not is_done_effective(is_done, metadata, category=category) and bool(deadline)


CATEGORY_LABELS = {
    "assignment": "課題", "test": "テスト", "survey": "アンケート", "event": "行事",
    "announcement": "お知らせ", "material": "教材", "news": "ニュース",
}
