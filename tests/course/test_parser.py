from uribo_mcp.course import parse_announcement_detail, parse_assignment_detail, parse_course_page

COURSE_HTML = """
<h1 class='course-title'>情報学序論</h1><div class='course-overview'>授業の概要です。</div>
<section class='topic-group'><h2>第1回</h2>
  <article class='contents-material' data-module='material' data-content-id='17'>
    <a class='material-title' href='/lms/course/material?idnumber=20261X0161001&materialId=17'>講義資料</a>
    <div class='description'>配布資料の説明</div><a href='/download/17/slide.pdf' download>slide.pdf</a>
  </article>
  <article class='contents-item' data-module='report' data-content-id='88'>
    <a class='report-title' href='/lms/course/report?idnumber=20261X0161001&reportId=88'>レポート1</a>
    <span>提出期限：2026/08/01 23:59</span><span>未提出</span>
  </article>
  <a href='/lms/course/surveys/take?idnumber=20261X0161001&surveyId=9'>第1回アンケート</a>
  <a href='/lms/course/examination?idnumber=20261X0161001&examinationId=3'>小テスト</a>
  <a href='/lms/course/attendance?idnumber=20261X0161001&attendanceId=1'>出席</a>
</section>
"""


def test_course_page_parses_all_non_side_effecting_content_metadata():
    page = parse_course_page(COURSE_HTML, idnumber="20261X0161001")
    assert page["title"] == "情報学序論"
    assert page["overview"] == "授業の概要です。"
    by_category = {item["category"]: item for item in page["contents"]}
    assert set(by_category) == {"material", "assignment", "survey", "test", "attendance"}
    assert by_category["assignment"]["stable_id"] == "assignment/20261X0161001/88"
    assert by_category["assignment"]["deadline"] == "2026-08-01T23:59"
    assert by_category["assignment"]["submission_status"] == "not_submitted"
    assert by_category["material"]["attachments"][0]["name"] == "slide.pdf"


def test_detail_parsers_have_stable_lms_ids_and_submission_status():
    announcement = parse_announcement_detail("<div id='modalContents'><h2>休講</h2><div class='body'>明日は休講です。</div></div>", idnumber="C1", info_id="44")
    assignment = parse_assignment_detail("<main><h1>課題</h1><div class='detail-body'>説明</div><p>提出期限：2026/08/01 12:00 提出済</p></main>", idnumber="C1", report_id="9")
    assert announcement["stable_id"] == "announcement/C1/44"
    assert announcement["body"] == "明日は休講です。"
    assert assignment["stable_id"] == "assignment/C1/9"
    assert assignment["deadline"] == "2026-08-01T12:00"
    assert assignment["submission_status"] == "submitted"


def test_current_beef_material_rows_include_download_recipe():
    html = """
    <h1 id="courseName">システム情報学入門</h1>
    <div id="materialList">
      <div id="material268932"
           class="course-result-list contents-display-flex materialCss clearfix">
        <label class="material-file-name link-txt bold-txt fileDownload">
          講義資料
        </label>
        <span class="fileName">lecture.pdf</span>
        <span class="objectName">2026/aa/bb/object-id</span>
        <span class="scanStatus">1</span>
        <span class="resource_Id">268932</span>
        <span class="openEndDate">2026-09-30 23:59:00.0</span>
        <input id="dlMaterialId" value="131923">
      </div>
    </div>
    """
    page = parse_course_page(html, idnumber="20261X0161001")
    material = page["contents"][0]
    attachment = material["attachments"][0]
    assert material["category"] == "material"
    assert material["title"] == "講義資料"
    assert attachment["name"] == "lecture.pdf"
    assert attachment["object_name"] == "2026/aa/bb/object-id"
    assert attachment["resource_id"] == "268932"
    assert attachment["content_id"] == "131923"
    assert attachment["metadata"]["end_date_raw"] == "2026-09-30 23:59:00.0"


def test_assignment_detail_parses_report_download_recipe():
    html = """
    <main>
      <h1>期末課題</h1>
      <a href="/lms/timetable">時間割へ戻る</a>
      <form id="reportDownloadForm">
        <input name="reportId" value="66853">
        <input name="idnumber" value="20261X0031001">
      </form>
      <div class="result-list">
        <div>
          <div class="link-txt downloadFile">提出物.pdf</div>
          <div class="fileName">提出物.pdf</div>
          <div class="objectName">2026/aa/bb/submitted-object</div>
          <div class="scanStatus">1</div>
        </div>
      </div>
    </main>
    """
    detail = parse_assignment_detail(
        html,
        idnumber="20261X0031001",
        report_id="66853",
    )
    assert len(detail["attachments"]) == 1
    attachment = detail["attachments"][0]
    assert attachment["name"] == "提出物.pdf"
    assert attachment["object_name"] == "2026/aa/bb/submitted-object"
    assert attachment["content_id"] == "66853"
    assert attachment["metadata"]["download_kind"] == "report_submission"
    assert attachment["metadata"]["report_id"] == "66853"


CURRENT_REPORT_ROWS = """
<h1 id="courseName">データ解析</h1>
<div class="contents-list contents-display-flex contents-tag sp-contents-hidden contents-header-txt">
  <div id="timeStart" class="course-view-report-time-start sortable down"><span class="bold-txt">提出開始日</span></div>
  <div id="timeEnd" class="course-view-report-time-end sortable down"><span class="bold-txt">提出終了日</span></div>
</div>
<div class="contents-list sortReportParent">
  <div class="course-result-list contents-display-flex sortReportBlock clearfix">
    <a class="course-view-report-name bold-txt link-txt reportTitle" href="/lms/course/report/submission?idnumber=20263X0032001&amp;reportId=72373">第五回課題</a>
    <div class="course-view-report-time-start timeStart sp-contents-hidden">2026/11/17 10:00</div>
    <div class="course-view-report-time-end timeEnd sp-contents-hidden">2026/11/17 23:59</div>
    <div class="course-view-report-time pc-contents-hidden">2026/11/17 10:00 ～ 2026/11/17 23:59</div>
    <div class="course-view-report-status submitStatus"><label>期限内提出</label></div>
    <input type="hidden" class="reportId" value="72373">
  </div>
  <div class="course-result-list contents-display-flex sortReportBlock clearfix">
    <a class="course-view-report-name bold-txt link-txt reportTitle" href="/lms/course/report/submission?idnumber=20263X0032001&amp;reportId=72400">第六回課題</a>
    <div class="course-view-report-time pc-contents-hidden">2026/11/24 10:00 ～ 2026/11/24 23:59</div>
    <div class="course-view-report-status submitStatus"><label>未提出</label></div>
  </div>
</div>
"""


def test_current_beef_report_rows_take_deadline_from_unlabelled_period_cells():
    page = parse_course_page(CURRENT_REPORT_ROWS, idnumber="20263X0032001")
    rows = {item["stable_id"]: item for item in page["contents"]}
    fifth = rows["assignment/20263X0032001/72373"]
    assert fifth["deadline"] == "2026-11-17T23:59"
    assert fifth["available_from"] == "2026-11-17T10:00"
    assert fifth["submission_status"] == "submitted"
    sixth = rows["assignment/20263X0032001/72400"]
    assert sixth["deadline"] == "2026-11-24T23:59"
    assert sixth["submission_status"] == "not_submitted"


def test_current_assignment_detail_reads_submission_period_header():
    html = """
    <div id="contents"><h2 class="contents-title">第6回自習シート</h2>
      <div class="contents-detail contents-vertical">
        <div class="contents-header contents-header-txt"><span class="bold-txt">提出期間</span></div>
        <div class="contents-input-area"><span>2026/11/17 11:40</span><span>～</span><span>2026/11/24 10:40</span></div>
      </div>
      <div class="contents-detail contents-vertical">
        <div class="contents-header contents-header-txt"><span class="bold-txt">期間外提出</span></div>
        <div class="contents-input-area"><div>不可</div></div>
      </div>
    </div>"""
    detail = parse_assignment_detail(html, idnumber="20263X0542001", report_id="72231")
    assert detail["deadline"] == "2026-11-24T10:40"
    assert detail["available_from"] == "2026-11-17T11:40"


STORED_OBJECT_ROW = """
<h1 id="courseName">プログラミング演習</h1>
<div id="materialList">
  <div id="material{resource}"
       class="course-result-list contents-display-flex materialCss clearfix">
    <label class="material-file-name link-txt bold-txt fileDownload">{name}</label>
    <span class="fileName">{name}</span>
    <span class="objectName">2026/aa/bb/object-{resource}</span>
    <span class="scanStatus">1</span>
    <span class="resource_Id">{resource}</span>
    <input id="dlMaterialId" value="9{resource}">
  </div>
</div>
"""


def test_stored_material_rows_are_files_whatever_their_extension():
    """Regression for #17: program files were dropped from the material list."""
    for name in ("sample.py", "notebook.ipynb", "setup.exe", "Makefile"):
        html = STORED_OBJECT_ROW.format(name=name, resource="270001")
        material = parse_course_page(html, idnumber="20261X0161001")["contents"][0]
        assert [a["name"] for a in material["attachments"]] == [name], name
        attachment = material["attachments"][0]
        assert attachment["object_name"] == "2026/aa/bb/object-270001"
        assert attachment["resource_id"] == "270001"
        assert attachment["content_id"] == "9270001"


def test_submitted_program_file_is_a_report_download():
    html = """
    <main><h1>課題</h1>
      <form><input name="reportId" value="700"></form>
      <div><div class="link-txt downloadFile">answer.py</div>
        <div class="fileName">answer.py</div>
        <div class="objectName">2026/aa/bb/submitted-py</div></div>
    </main>"""
    detail = parse_assignment_detail(html, idnumber="C1", report_id="700")
    assert [a["name"] for a in detail["attachments"]] == ["answer.py"]
    assert detail["attachments"][0]["object_name"] == "2026/aa/bb/submitted-py"


def test_rows_without_a_stored_object_gain_no_attachment():
    page = parse_course_page(CURRENT_REPORT_ROWS, idnumber="20263X0032001")
    assert all(item["attachments"] == [] for item in page["contents"])
    link_only = """
    <div class="course-result-list materialCss">
      <a class="title" href="/lms/course/material?idnumber=C1&materialId=5">script.py の解説ページ</a>
    </div>"""
    material = parse_course_page(link_only, idnumber="C1")["contents"][0]
    assert material["attachments"] == []


def test_each_way_of_naming_the_stored_object_marks_a_file():
    rows = {
        "attribute": """<div class="course-result-list">
            <a class="title" href="#" data-object-name="2026/aa/attr">run.sh</a></div>""",
        "input": """<div class="course-result-list">
            <a class="title" href="#">run.sh</a>
            <input name="objectName" value="2026/aa/input"></div>""",
    }
    for kind, html in rows.items():
        material = parse_course_page(html, idnumber="C1")["contents"][0]
        assert [a["name"] for a in material["attachments"]] == ["run.sh"], kind
        assert material["attachments"][0]["object_name"].startswith("2026/aa/"), kind


def test_download_link_keeps_its_name_when_the_row_also_names_an_object():
    html = """<div class="course-result-list">
      <a class="title" href="/lms/course/detail?id=1">詳細</a>
      <input name="objectName" value="2026/aa/stored-pdf">
      <a href="/lms/dl?x=1" download>slides.pdf</a></div>"""
    attachments = parse_course_page(html, idnumber="C1")["contents"][0]["attachments"]
    assert [(a["name"], a["url"]) for a in attachments] == [
        ("slides.pdf", "https://beefplus.center.kobe-u.ac.jp/lms/dl?x=1")
    ]


# Synthetic BEEF+ pages for B-26 / F-7: every value is made up.
REPORT_DETAIL_HTML = r"""
<html><head><script>
$(document).ready(function() {
  _QuillUtil = {
    reportContents: (function () { return new QuillUtil('bodyEditor', true)})(),
    reportSubmissionText: (function () { return new QuillUtil('submissionText', false, Number('10000'), 'submissionTextCount')})(),
  }
  _QuillUtil.reportContents.setJsonData("{\"ops\":[{\"insert\":\"\u8AAC\u660E\u6587\u306E\u672C\u4F53\\n\"},{\"attributes\":{\"list\":\"bullet\"},\"insert\":\"\\n\"},{\"insert\":{\"formula\":\"x^2\"}},{\"insert\":\"2 \u884C\u76EE\\n\"}]}", 'reference');
});
</script></head><body>
<div id="pageContents"><div id="report_view">
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">タイトル</span></div>
    <div class="contents-input-area"><span>課題A</span></div></div>
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">内容</span></div>
    <div class="contents-input-area"><div id="bodyEditor"></div></div></div>
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">提出期間</span></div>
    <div class="contents-input-area"><span>2026/11/17 11:40 ～ 2026/11/24 10:40</span></div></div>
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">提出状況</span></div>
    <div class="contents-input-area"><span>期限内提出</span></div></div>
</div></div></body></html>
"""

SUBMISSION_TEXT_ONLY_HTML = r"""
<html><head><script>
$(document).ready(function() {
  _QuillUtil = {
    reportSubmissionText: (function () { return new QuillUtil('submissionText', false, Number('10000'), 'submissionTextCount')})(),
  }
  _QuillUtil.reportSubmissionText.setJsonData("{\"ops\":[{\"insert\":\"\u63D0\u51FA\u3057\u305F\u7B54\u6848\"}]}", 'reference');
});
</script></head><body>
<div id="pageContents"><div id="report_view">
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">内容</span></div>
    <div class="contents-input-area"><div id="bodyEditor"></div></div></div>
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">提出状況</span></div>
    <div class="contents-input-area"><span>期限内提出</span></div></div>
</div></div></body></html>
"""

EXAM_SURVEY_ROWS_HTML = """
<div id="examList" class="contents-detail"><div class="contents-list sortExamParent">
  <div class="course-result-list contents-display-flex sortExamBlock clearfix">
    <a class="course-view-examination-name exTitle bold-txt link-txt" href="/lms/course/examination/takeresult?idnumber=C1&amp;examinationId=5">第5回テスト</a>
    <div class="course-view-examination-period exPeriod">2026/11/05 13:20 ～ 2026/11/05 14:50</div>
    <div class="course-view-examination-status"><p class="exAnswerStatus">解答済</p></div>
    <div class="control-list-txt"><div class="btn-control btnControl relativeBtn"><ul class="control-menu">
      <li class="control-list"><a class="control-menu-colomn" href="/lms/course/examination/takeresult?idnumber=C1&amp;examinationId=5">結果表示</a></li></ul></div></div></div>
  <div class="course-result-list contents-display-flex sortExamBlock clearfix">
    <a class="course-view-examination-name exTitle bold-txt link-txt" href="/lms/course/examination/taketop?idnumber=C1&amp;examinationId=6">第6回テスト</a>
    <div class="course-view-examination-period exPeriod">2026/11/12 13:20 ～ 2026/11/12 14:50</div>
    <div class="course-view-examination-status"><p class="exAnswerStatus"></p></div></div>
</div></div>
<div id="surveyList" class="contents-detail"><div class="contents-list">
  <div class="course-result-list contents-display-flex clearfix sortSurveyBlock">
    <a class="course-view-questionnaire-name bold-txt link-txt surveyTitle" href="/lms/course/surveys/take?idnumber=C1&amp;surveyId=7">アンケートA</a>
    <div class="course-view-questionnaire-period surveyPeriod">2026/10/06 11:40 ～ 2026/10/13 10:40</div>
    <div class="course-view-questionnaire-open-date surveyOpenDate"></div>
    <div class="control-list-txt"><div class="btn-control btnControl relativeBtn"><ul class="control-menu">
      <li class="control-list"><a class="control-menu-colomn" href="/lms/course/surveys/takeresult?idnumber=C1&amp;surveyId=7">回答確認</a></li></ul></div></div></div>
  <div class="course-result-list contents-display-flex clearfix sortSurveyBlock">
    <a class="course-view-questionnaire-name bold-txt link-txt surveyTitle" href="/lms/course/surveys/take?idnumber=C1&amp;surveyId=8">アンケートB</a>
    <div class="course-view-questionnaire-period surveyPeriod">2026/05/27 13:00 ～ 9999/12/31 22:00</div>
    <div class="course-view-questionnaire-open-date surveyOpenDate"></div>
    <div class="control-list-txt"><div class="btn-control btnControl relativeBtn"><ul class="control-menu">
      <li class="control-list"><a class="control-menu-colomn" href="/lms/course/surveys/take?idnumber=C1&amp;surveyId=8">回答する</a></li></ul></div></div></div>
</div></div>
"""

ROW_CLASS_CATEGORY_HTML = """
<div class="course-result-list contents-display-flex materialCss clearfix"><a class="material-file-name link-txt fileDownload">第3回課題.pdf</a></div>
<div class="course-result-list contents-display-flex sortInformationBlock"><a class="infoTitle">出席について</a></div>
"""


def test_report_contents_is_read_from_the_quill_script_not_the_page_text():
    detail = parse_assignment_detail(REPORT_DETAIL_HTML, idnumber="C1", report_id="9")
    assert detail["body"] == "説明文の本体\n\n$x^2$2 行目"
    assert "タイトル" not in detail["body"] and "課題A" not in detail["body"]
    assert detail["available_from"] == "2026-11-17T11:40"
    assert detail["deadline"] == "2026-11-24T10:40"
    assert detail["submission_status"] == "submitted"


def test_the_contents_fallback_reads_only_a_field_headed_exactly_naiyou():
    html = """
<div id="pageContents"><div id="report_view">
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">タイトル</span></div>
    <div class="contents-input-area"><span>課題A</span></div></div>
  <div class="contents-detail contents-display-flex">
    <div class="contents-header-txt"><span class="bold-txt">提出内容</span></div>
    <div class="contents-input-area"><span>STUDENT TEXT</span></div></div>
</div></div>
"""
    detail = parse_assignment_detail(html, idnumber="C1", report_id="9")
    assert detail["body"] is None

    exact = html.replace("提出内容", "内容").replace("STUDENT TEXT", "説明の本文")
    assert parse_assignment_detail(exact, idnumber="C1", report_id="9")["body"] == "説明の本文"


def test_report_contents_absent_on_a_page_with_only_the_submission_text():
    detail = parse_assignment_detail(SUBMISSION_TEXT_ONLY_HTML, idnumber="C1", report_id="9")
    assert detail["body"] is None


def test_exam_answer_status_reads_only_the_state_cell():
    page = parse_course_page(EXAM_SURVEY_ROWS_HTML, idnumber="C1")
    rows = {item["stable_id"]: item for item in page["contents"]}
    assert rows["test/C1/5"]["submission_status"] == "submitted"
    # A blank cell shows no state; it is not a claim that the test was not taken.
    assert rows["test/C1/6"]["submission_status"] is None


def test_exam_rows_take_the_start_and_the_end_of_the_period_from_the_period_cell():
    """Pins today's reading of a test row (design D3 left it unchanged): start and end of 受験可能期間."""
    page = parse_course_page(EXAM_SURVEY_ROWS_HTML, idnumber="C1")
    rows = {item["stable_id"]: item for item in page["contents"]}
    answered, open_test = rows["test/C1/5"], rows["test/C1/6"]
    assert answered["available_from"] == "2026-11-05T13:20" and answered["deadline"] == "2026-11-05T14:50"
    assert open_test["available_from"] == "2026-11-12T13:20" and open_test["deadline"] == "2026-11-12T14:50"
    # The end of the period is the deadline; available_until is left empty for a test row.
    assert answered["available_until"] is None and open_test["available_until"] is None


def test_survey_control_menu_decides_the_answer_status():
    page = parse_course_page(EXAM_SURVEY_ROWS_HTML, idnumber="C1")
    rows = {item["stable_id"]: item for item in page["contents"]}
    assert rows["survey/C1/7"]["submission_status"] == "submitted"
    assert rows["survey/C1/8"]["submission_status"] == "not_submitted"


def test_row_class_category_beats_words_in_the_title():
    page = parse_course_page(ROW_CLASS_CATEGORY_HTML, idnumber="C1")
    rows = {item["title"]: item for item in page["contents"]}
    assert rows["第3回課題.pdf"]["category"] == "material"
    assert rows["出席について"]["category"] == "announcement"
    assert rows["第3回課題.pdf"]["stable_id"].startswith("material/C1/")
    assert rows["出席について"]["stable_id"].startswith("announcement/C1/")


# A synthetic course page title bar in the shape BEEF+ serves (values invented).
COURSE_HEADER_HTML = r"""
<html><head><script>
  _QuillUtil.courseContents.setJsonData("{\"ops\":[{\"insert\":\"\u6982\u8981\u306E\u672C\u6587\\n\"}]}", 'reference');
  _QuillUtil.onlineContents.setJsonData("{\"ops\":[{\"insert\":\"\u6388\u696D\u60C5\u5831\u306E\u672C\u6587\\n\"}]}", 'reference');
</script></head><body>
<form id="courseTopForm" method="get"><input type="hidden" name="idnumber" value="20263X0999001"/>
<div class="course-header">
  <div><div><div class="course-title-txt"><a class="course-info-txt link-txt" href="/lms/course?idnumber=20263X0999001">
    <span>2026 後期</span><span>3X099</span><span>科目X</span></a></div></div></div>
  <div class="contents-title">
    <div class="contents-title-txt">
      <div class="course-view-title-txt"><span>担当</span><span>教員A,教員B</span></div>
      <div class="course-view-title-txt"><span>開講学期</span><span class="subblock_form">後期/木曜日/３時限</span></div></div>
    <div class="contents-title-txt">コースの概要説明/Course Summary</div>
    <div id="bodyEditor" class="break"></div></div>
  <div class="contents-title"><div class="contents-title-txt">授業情報</div>
    <div class="break"><div class="online-update-txt">更新日時:2026/09/28 12:11</div></div>
    <div id="onlineBodyEditor" class="break"></div></div>
</div></form></body></html>
"""


def test_course_header_is_read_from_the_title_bar_and_quill_scripts():
    page = parse_course_page(COURSE_HEADER_HTML, idnumber="20263X0999001")
    header = page["header"]
    assert header["title"] == "科目X"
    assert header["course_code"] == "3X099"
    assert header["academic_year"] == 2026
    assert header["term"] == "後期"
    assert header["instructors"] == ["教員A", "教員B"]
    assert header["schedule_text"] == "木曜日 3 限"
    assert header["summary"] == "概要の本文"
    assert header["online_info"] == "授業情報の本文"
    assert header["online_updated_at"] == "2026-09-28T12:11"
    # The page title is the course name, not the idnumber.
    assert page["title"] == "科目X"


def test_course_header_is_none_without_a_title_bar():
    page = parse_course_page(COURSE_HTML, idnumber="20261X0161001")
    assert page["header"] is None
    assert page["title"] == "情報学序論"


def test_course_header_keeps_missing_values_empty():
    html = COURSE_HEADER_HTML.replace("_QuillUtil.courseContents", "_QuillUtil.other")
    html = html.replace("<span>教員A,教員B</span>", "<span></span>")
    html = html.replace("後期/木曜日/３時限", "集中")
    header = parse_course_page(html, idnumber="20263X0999001")["header"]
    assert header["summary"] is None
    assert header["instructors"] == []
    assert header["schedule_text"] is None
    assert header["term"] == "後期"


ANNOUNCEMENT_DETAIL_HTML = r"""
<div class="contents-detail">コース名 数値解析1</div>
<div class="contents-detail">タイトル 休講のお知らせ</div>
<div id="inofrmationDetailPartsBodyEditor" class="textareaContents"></div>
<script>
$(document).ready(function(){
  _QuillUtil.inofrmationDetailParts.setJsonData("{\"ops\":[{\"insert\":\"11月5日の講義は休講にします。\\n資料: https://example.com/a\"},{\"insert\":\"\\n\"}]}");
});
</script>
"""


def test_announcement_detail_reads_quill_body_and_ignores_contents_detail():
    detail = parse_announcement_detail(
        ANNOUNCEMENT_DETAIL_HTML,
        idnumber="C1",
        info_id="44",
    )
    assert detail["body"] == "11月5日の講義は休講にします。\n資料: https://example.com/a"
    assert "コース名" not in detail["body"]

    without_script = ANNOUNCEMENT_DETAIL_HTML.split("<script>")[0]
    no_script_detail = parse_announcement_detail(
        without_script,
        idnumber="C1",
        info_id="44",
    )
    assert no_script_detail["body"] is None
