"""
@file run_report_display_test.py
@brief The run report renders in View Insights (it showed nothing).

Two causes, both fixed:
  1. On Windows the report was written in text mode, so every \\n became
     \\r\\n. Its Content-Security-Policy allows the page's one script by its
     SHA-256, computed from the \\n text, so the browser blocked the script
     and the page (built by that script) stayed blank, even opened by itself.
  2. View Insights showed it in an srcdoc frame, which inherits the window's
     script-src 'self', so the script was blocked there too. View Insights
     now loads the saved file in the sandboxed frame; the report detects the
     frame and styles itself (theme, no Back button).
"""

import base64
import hashlib
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from backend import run_report, run_report_html  # noqa: E402
from utils.output_redaction import save_text  # noqa: E402


def script_hash(page: str) -> str:
    script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    return "'sha256-" + base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii") + "'"


def test_save_text_can_keep_line_endings_exactly(tmp_path):
    save_text(tmp_path / "a.txt", "one\ntwo\n", newline="\n")
    assert (tmp_path / "a.txt").read_bytes() == b"one\ntwo\n"


def test_save_text_default_is_unchanged(tmp_path):
    save_text(tmp_path / "b.txt", "one\ntwo\n")
    import os
    expected = b"one\r\ntwo\r\n" if os.linesep == "\r\n" else b"one\ntwo\n"
    assert (tmp_path / "b.txt").read_bytes() == expected


def test_the_saved_report_still_allows_its_own_script(tmp_path, monkeypatch):
    page = run_report_html.render({"codebase": "Bank", "run": {}, "overview": {}, "folders": [], "files": [],
                                   "rules": [], "tests": {}, "mutation": None, "notes": []},
                                  {"svg": "", "puml": "", "error": ""})
    monkeypatch.setattr(run_report, "collect", lambda *a, **k: {"codebase": "Bank"}, raising=False)
    # The same call write_run_report makes for the page.
    save_text(tmp_path / "run_report.html", page, newline="\n")
    saved = (tmp_path / "run_report.html").read_bytes()

    assert b"\r\n" not in saved
    text = saved.decode("utf-8")
    policy = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', text).group(1)
    assert f"script-src {script_hash(text)};" in policy


def test_write_run_report_saves_the_page_with_exact_line_endings():
    source = (REPO / "backend" / "run_report.py").read_text(encoding="utf-8")
    assert 'save_text(path, render(data, diagram), newline="\\n")' in source


def test_the_report_knows_when_it_is_framed_and_styles_itself():
    template = run_report_html.TEMPLATE
    assert "window.parent !== window" in template
    assert 'document.documentElement.dataset.checkpointEmbedded = "true"' in template
    assert 'html[data-checkpoint-theme="dark"]' in template and 'html[data-checkpoint-theme="light"]' in template
    assert 'html[data-checkpoint-embedded="true"] #report-back' in template
    # Styles are outside the script, so the script's hash is not affected.
    script = re.search(r"<script>(.*?)</script>", template, re.S).group(1)
    assert "checkpoint-theme=" not in script


def test_the_real_bankingtest_report_is_displayable_when_present():
    path = REPO / "run_reports" / "BankingTest" / "run_report.html"
    if not path.exists():
        import pytest
        pytest.skip("no BankingTest run report in this checkout")
    saved = path.read_bytes().decode("utf-8")
    if "\r\n" in saved:
        import pytest
        pytest.skip("report written before this fix; the next run rewrites it")
    assert script_hash(saved) in saved
    data = json.loads(re.search(r'<script type="application/json" id="report-data">(.*?)</script>', saved, re.S)
                      .group(1).replace("<\\/", "</"))
    assert data["codebase"] == "BankingTest"
