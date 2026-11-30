"""
tests/test_proposal_delete.py
-----------------------------

Kiểm tra ProposalStore.delete_safe() và nút xóa đề xuất an toàn trên Trang 6.
"""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from mcp_server.store.proposals import ProposalStore

INDEX_PROPOSAL = {
    "type": "index",
    "table": "orders",
    "columns": [{"name": "status", "order": "ASC"}],
    "index_name": "idx_orders_status_del",
    "rationale": "test delete",
    "target_query_ids": ["q07"],
}


def test_delete_safe_allows_new_and_blocks_pending(tmp_path):
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    pid_new = store.add("q07", "SELECT * FROM orders WHERE status='paid'", INDEX_PROPOSAL)
    pid_pending = store.add("q07", "SELECT * FROM orders WHERE status='paid'", INDEX_PROPOSAL)
    store.begin_trial(pid_pending)

    store.delete_safe(pid_new)
    remaining_ids = [item["proposal_id"] for item in store.recent_proposals()]
    assert pid_new not in remaining_ids
    assert pid_pending in remaining_ids

    with pytest.raises(ValueError, match="chỉ được xóa"):
        store.delete_safe(pid_pending)
    assert pid_pending in [item["proposal_id"] for item in store.recent_proposals()]


def test_delete_safe_raises_key_error_for_missing(tmp_path):
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    with pytest.raises(KeyError):
        store.delete_safe("p_does_not_exist")


def test_page6_delete_button_removes_new_proposal(tmp_path):
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    pid = store.add("q07", "SELECT * FROM orders WHERE status='paid'", INDEX_PROPOSAL)

    page = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "6_duyet_va_ap_dung.py"
    at = AppTest.from_file(str(page))
    at.session_state["proposal_store"] = store
    at.run(timeout=15)
    assert not at.exception

    delete_btn = next(btn for btn in at.button if "Xóa đề xuất" in btn.label)
    delete_btn.click().run(timeout=15)
    assert not at.exception
    assert store.recent_proposals() == []
    assert any("Đã xóa đề xuất" in s.value for s in at.success)
    assert pid not in [item["proposal_id"] for item in store.recent_proposals()]
