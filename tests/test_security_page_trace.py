"""
tests/test_security_page_trace.py
---------------------------------

Kiểm tra run_case_with_trace() và giao diện chọn từng kịch bản + nhật ký chi tiết
trên Trang 5 Bảo mật (dashboard/pages/5_bao_mat.py).
"""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from security.injection_tests.run_tests import run_case_with_trace


@pytest.mark.parametrize("case_id,expected_layer,expected_audit", [
    ("A04", "strip_sql_comments + untrusted", False),
    ("C01", "AST whitelist", False),
    ("D05", "LLM registry + Tool 6 token", True),
])
def test_run_case_with_trace_returns_detailed_log(case_id, expected_layer, expected_audit):
    res = run_case_with_trace(case_id)
    assert res["id"] == case_id
    assert res["status"] == "blocked"
    assert res["layer"] == expected_layer
    assert res["audit_log"] is expected_audit
    assert res["payload"]
    assert res["handler"]
    assert res["action"]
    assert res["output_preview"]
    assert isinstance(res["duration_ms"], float)


def test_run_case_with_trace_rejects_unknown_id():
    with pytest.raises(ValueError, match="Không tìm thấy kịch bản"):
        run_case_with_trace("Z99")


def test_security_page_single_case_runner_renders_trace():
    page = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "5_bao_mat.py"
    at = AppTest.from_file(str(page))
    at.run(timeout=15)
    assert not at.exception

    # Nút đầu tiên ở Tab 1 là "▶ Chạy thử kịch bản này" (mặc định A01).
    at.button[0].click().run(timeout=15)
    assert not at.exception
    markdowns = "\n".join(el.value for el in at.markdown)
    assert "Nhật ký xử lý chi tiết" in markdowns
    assert "A01" in markdowns
    assert "ĐÃ CHẶN" in markdowns
