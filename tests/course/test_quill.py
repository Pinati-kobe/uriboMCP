"""Tests for reading Quill editor payloads (B-26)."""
from uribo_mcp.course.quill import ALLOWED_NAMES, quill_text

# Synthetic page: the same shape BEEF+ ships, all values made up.
REPORT_PAGE = r"""
<script>
$(document).ready(function() {
  _QuillUtil = {
    reportContents: (function () { return new QuillUtil('bodyEditor', true)})(),
    reportSubmissionText: (function () { return new QuillUtil('submissionText', false, Number('10000'), 'submissionTextCount')})(),
  }
  _QuillUtil.reportContents.setJsonData("{\"ops\":[{\"insert\":\"\u8AAC\u660E\u6587\u306E\u672C\u4F53\\n\"},{\"attributes\":{\"list\":\"bullet\"},\"insert\":\"\\n\"},{\"insert\":{\"formula\":\"x^2\"}},{\"insert\":\"2 \u884C\u76EE\\n\"}]}", 'reference');
  _QuillUtil.reportSubmissionText.setJsonData("{\"ops\":[{\"insert\":\"\\u63D0\\u51FA\\u672C\\u6587\"}]}", 'reference');
});
</script>
"""


def in_script(js: str) -> str:
    """The editor call as the page ships it: inside a script element."""
    return f"<script>{js}</script>"


def test_report_contents_joins_ops_and_renders_a_formula():
    assert quill_text(REPORT_PAGE, "reportContents") == "説明文の本体\n\n$x^2$2 行目"


def test_unicode_escapes_in_the_js_string_are_decoded():
    html = r"""_QuillUtil.onlineContents.setJsonData("{\"ops\":[{\"insert\":\"\u6388\u696D\\n\"}]}")"""
    assert quill_text(in_script(html), "onlineContents") == "授業"


def test_escaped_double_quotes_survive_both_layers():
    html = r'_QuillUtil.courseContents.setJsonData("{\"ops\":[{\"insert\":\"\u5F7C\u306F\\\"\u305D\u3046\\\"\u3068\u8A00\u3063\u305F\\n\"}]}")'
    assert quill_text(in_script(html), "courseContents") == '彼は"そう"と言った'


def test_only_the_allowed_editor_names_are_read():
    assert set(ALLOWED_NAMES) == {
        "reportContents",
        "courseContents",
        "onlineContents",
        "inofrmationDetailParts",
    }
    for name in ("reportSubmissionText", "submissionText", "evilContents", ""):
        assert quill_text(REPORT_PAGE, name) is None, name
    # The submission text is in the page but never comes back through another name.
    assert "提出本文" not in (quill_text(REPORT_PAGE, "reportContents") or "")
    only_submission = REPORT_PAGE.replace("reportContents", "answerScript")
    assert quill_text(only_submission, "reportContents") is None


def test_object_inserts_other_than_formulas_are_dropped():
    html = r'_QuillUtil.reportContents.setJsonData("{\"ops\":[{\"insert\":\"\u524D\"},{\"insert\":{\"image\":\"data:image/png;base64,AAAA\"}},{\"insert\":\"\u5F8C\"}]}")'
    assert quill_text(in_script(html), "reportContents") == "前後"


def test_unreadable_payloads_return_none():
    assert quill_text("", "reportContents") is None
    assert quill_text(in_script("_QuillUtil.reportContents.setJsonData("), "reportContents") is None
    broken = r"""_QuillUtil.reportContents.setJsonData("not json");"""
    assert quill_text(in_script(broken), "reportContents") is None
    not_ops = r"""_QuillUtil.reportContents.setJsonData("{\"ops\":\"text\"}");"""
    assert quill_text(in_script(not_ops), "reportContents") is None


def test_a_backslash_quote_inside_the_js_string_does_not_hide_the_text():
    """JavaScript allows a backslash before a single quote in a string; JSON does not."""
    # "~" stands for a backslash: the page holds  setJsonData("{~"ops~":[{~"insert~":~"it~'s ok~"}]}")
    js = "_QuillUtil.reportContents.setJsonData(\"{~\"ops~\":[{~\"insert~\":~\"it~'s ok~\"}]}\")".replace("~", chr(92))
    assert chr(92) + "'" in js
    assert quill_text(in_script(js), "reportContents") == "it's ok"


def test_the_editor_call_is_read_only_from_script_elements():
    spoof = r'''_QuillUtil.reportContents.setJsonData("{\"ops\":[{\"insert\":\"SPOOFED\"}]}")'''
    real = r'''_QuillUtil.reportContents.setJsonData("{\"ops\":[{\"insert\":\"REAL\"}]}")'''
    page = f"<h1>{spoof}</h1><p>{spoof}</p><script>{real}</script>"
    assert quill_text(page, "reportContents") == "REAL"
    assert quill_text(f"<h1>{spoof}</h1><script>var x = 1;</script>", "reportContents") is None
    assert quill_text(f"<h1>{spoof}</h1>", "reportContents") is None


def test_announcement_detail_editor_is_read():
    js = r'_QuillUtil.inofrmationDetailParts.setJsonData("{\"ops\":[{\"insert\":\"11月5日の講義は休講にします。\\n資料: https://example.com/a\"},{\"insert\":\"\\n\"}]}");'
    assert (
        quill_text(in_script(js), "inofrmationDetailParts")
        == "11月5日の講義は休講にします。\n資料: https://example.com/a"
    )
