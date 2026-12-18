"""Read Quill editor content out of BEEF+ pages.

The lesson body is not in the page HTML: BEEF+ ships a ``QuillUtil`` script that
stores a JSON delta in a string literal and renders it in the browser.  This
module pulls that literal out with a regular expression and reads it as data;
it never runs the page's script.
"""
from __future__ import annotations

import json
import re

# Only these editors hold a page's own description.  A grader may fill other
# editors (``reportSubmissionText`` and friends) with text a student typed, so
# they are not readable here.
# ``inofrmationDetailParts`` (BEEF+'s spelling) holds an announcement's body.
ALLOWED_NAMES = (
    "reportContents",
    "courseContents",
    "onlineContents",
    "inofrmationDetailParts",
)

_JS_STRING = r'"((?:\\.|[^"\\])*)"'
_SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.S | re.I)
# Escapes a JavaScript string may hold that JSON does not know: backslash-quote, -xHH, -v and -0.
# A backslash followed by any other character is matched as a pair, so an escaped backslash
# never hides the character after it.
_JS_ONLY_ESCAPE = re.compile(r"\\(?:(')|x([0-9A-Fa-f]{2})|(v)|(0)(?![0-9])|.)", re.S)


def _json_escapes(literal: str) -> str:
    """Rewrite the escapes of a JavaScript string literal that are not valid JSON."""

    def fix(match: re.Match[str]) -> str:
        quote, hex_pair, vtab, nul = match.groups()
        if quote:
            return "'"
        if hex_pair:
            return "\\u00" + hex_pair
        if vtab:
            return "\\u000b"
        if nul:
            return "\\u0000"
        return match.group(0)

    return _JS_ONLY_ESCAPE.sub(fix, literal)


def quill_text(html: str, name: str) -> str | None:
    """Return the plain text of the Quill editor ``name`` in ``html``.

    Returns ``None`` when the editor is absent, its name is not allowed, or its
    payload cannot be read.  ``{"formula": "x"}`` inserts become ``$x$``; other
    object inserts (images, embeds) are dropped.
    """
    if name not in ALLOWED_NAMES:
        return None
    pattern = re.compile(r"_QuillUtil\." + re.escape(name) + r"\.setJsonData\(\s*" + _JS_STRING, re.S)
    # Only script code sets an editor's content; the same words in visible text (a title, a comment) are not it.
    call = next((found for block in _SCRIPT.findall(html) if (found := pattern.search(block))), None)
    if not call:
        return None
    try:
        # The argument is a JavaScript string literal: decoding it as a JSON
        # string undoes \uXXXX, \" and \n the same way the browser would (once the escapes JSON lacks are rewritten).
        payload = json.loads('"' + _json_escapes(call.group(1)) + '"')
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ops = data.get("ops")
    if not isinstance(ops, list):
        return None
    parts: list[str] = []
    for op in ops:
        insert = op.get("insert") if isinstance(op, dict) else None
        if isinstance(insert, str):
            parts.append(insert)
        elif isinstance(insert, dict) and isinstance(insert.get("formula"), str):
            parts.append("$" + insert["formula"] + "$")
    return "".join(parts).strip()
