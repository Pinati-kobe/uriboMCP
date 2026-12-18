"""Tests for deterministic source_id generation in beef.parse_tasks."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from uribo_mcp.legacy.beef import BASE, parse_tasks


def _run_parse_in_subprocess(html_path: Path, hash_seed: str) -> list[str]:
    script = (
        "import json, sys; from pathlib import Path; "
        "from uribo_mcp.legacy.beef import parse_tasks; "
        "html = Path(sys.argv[1]).read_text(encoding='utf-8'); "
        "print(json.dumps([item['source_id'] for item in parse_tasks(html)]))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(html_path)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONHASHSEED": hash_seed},
    )
    return json.loads(proc.stdout)


def test_task_without_id_has_same_source_id_across_processes(tmp_path: Path) -> None:
    html = """
    <div id="taskList">
      <div class="result_list_content">
        <div class="result_list_line">
          <div class="tasklist-title"><a href="/lms/task?idnumber=CS101">第1回レポート</a></div>
          <div class="tasklist-course">情報基礎</div>
          <div class="tasklist-contents">レポート</div>
          <div class="tasklist-deadline">2026/05/01 23:59</div>
        </div>
        <div class="result_list_line">
          <div class="tasklist-title">演習プリント提出</div>
          <div class="tasklist-course">計算機工学</div>
          <div class="tasklist-contents">課題</div>
        </div>
      </div>
    </div>
    """
    html_path = tmp_path / "tasks.html"
    html_path.write_text(html, encoding="utf-8")

    ids_proc1 = _run_parse_in_subprocess(html_path, "1")
    ids_proc2 = _run_parse_in_subprocess(html_path, "2")

    digest_1 = hashlib.sha256(
        f"第1回レポート\n{BASE}/lms/task?idnumber=CS101".encode("utf-8")
    ).hexdigest()[:16]
    digest_2 = hashlib.sha256(
        f"演習プリント提出\n{BASE}/lms/task".encode("utf-8")
    ).hexdigest()[:16]
    expected = [
        f"assignment/CS101/{digest_1}",
        f"assignment/unknown/{digest_2}",
    ]

    assert ids_proc1 == ids_proc2 == expected


def test_task_with_id_preserves_source_id() -> None:
    html = """
    <div id="taskList">
      <div class="result_list_content">
        <div class="result_list_line">
          <div class="tasklist-title">
            <a href="/lms/task?idnumber=CS101&amp;reportId=42">第2回レポート</a>
          </div>
          <div class="tasklist-contents">レポート</div>
        </div>
        <div class="result_list_line">
          <div class="tasklist-title">
            <a href="/lms/task?idnumber=CS102&amp;examinationId=99">中間テスト</a>
          </div>
          <div class="tasklist-contents">テスト</div>
        </div>
        <div class="result_list_line">
          <div class="tasklist-title">
            <a href="/lms/task?surveyId=7">授業アンケート</a>
          </div>
          <div class="tasklist-contents">アンケート</div>
        </div>
      </div>
    </div>
    """
    items = parse_tasks(html)

    assert [item["source_id"] for item in items] == [
        "assignment/CS101/42",
        "test/CS102/99",
        "survey/unknown/7",
    ]
