"""
tests/test_page6_validation_log.py
----------------------------------

Kiểm tra hiển thị lý do tiếng Việt (failure_reason) và Nhật ký Validation chi tiết
trên Trang 6 (dashboard/pages/6_duyet_va_ap_dung.py).
"""

import time
from pathlib import Path

from streamlit.testing.v1 import AppTest

from mcp_server.store.proposals import ProposalStore

INDEX_PROPOSAL = {
    "type": "index",
    "table": "order_items",
    "columns": [
        {"name": "product_id", "order": "ASC"},
        {"name": "quantity", "order": "ASC"},
    ],
    "index_name": "idx_order_items_prod_qty",
    "rationale": "covering index q01",
    "target_query_ids": ["q01"],
}


def test_page6_shows_fk_explanation_and_validation_log(tmp_path):
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    pid = store.add("q01", "SELECT * FROM order_items WHERE product_id=1", INDEX_PROPOSAL)
    store.begin_trial(pid)
    store.save_report(pid, {
        "proposal_id": pid,
        "query_id": "q01",
        "status": "inconclusive",
        "failure_reason": "foreign_key_support_risk",
        "evidence_complete": False,
        "candidate_sql_kind": "original",
        "result_equivalent": None,
        "db_identity": {"host": "127.0.0.1", "port": 3309, "schema": "shopdb", "server_uuid": "u-1"},
    })

    page = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "6_duyet_va_ap_dung.py"
    at = AppTest.from_file(str(page))
    at.session_state["proposal_store"] = store
    at.run(timeout=15)

    assert not at.exception
    warnings = "\n".join(w.value for w in at.warning)
    assert "foreign_key_support_risk" in warnings
    assert "Khóa ngoại" in warnings
    subheaders = [el.value for el in at.subheader]
    assert any("Nhật ký Validation chi tiết" in s for s in subheaders)


def test_page6_shows_validation_log_and_approve_buttons_when_passed():
    saved = {
        "proposal_id": "p_passed_log",
        "query_id": "q07",
        "original_sql": "SELECT * FROM orders WHERE status='paid'",
        "trial_state": "passed",
        "review_expires_at": int(time.time()) + 3600,
        "proposal": {
            "type": "index",
            "table": "orders",
            "columns": [{"name": "status", "order": "ASC"}],
            "index_name": "idx_orders_status_log",
            "rationale": "q07",
            "target_query_ids": ["q07"],
        },
        "report": {
            "proposal_id": "p_passed_log",
            "query_id": "q07",
            "status": "passed",
            "failure_reason": None,
            "evidence_complete": True,
            "candidate_sql_kind": "original",
            "result_equivalent": True,
            "db_identity": {"host": "127.0.0.1", "port": 3309, "schema": "shopdb", "server_uuid": "u-1"},
            "before": {
                "p50_ms": 1000.0, "p95_ms": 1200.0, "query_cost": 50000.0,
                "rows_examined": 1500000, "measured_runs": 20, "timeouts": 0,
                "result_hash": "sha256:abc",
            },
            "after": {
                "p50_ms": 400.0, "p95_ms": 500.0, "query_cost": 10000.0,
                "rows_examined": 200000, "measured_runs": 20, "timeouts": 0,
                "result_hash": "sha256:abc",
            },
            "write_overhead": {
                "index_size_bytes": 73 * 1048576,
                "index_size_source": "innodb_index_stats_pages",
                "sample_rows": 100000, "preload_rows": 100000,
                "before_rows_per_second": 45000.0, "after_rows_per_second": 35000.0,
                "insert_throughput_change_pct": -22.22,
            },
        },
    }
    store = type("Store", (), {"recent_proposals": lambda self: [saved]})()

    page = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "6_duyet_va_ap_dung.py"
    at = AppTest.from_file(str(page))
    at.session_state["proposal_store"] = store
    at.run(timeout=15)

    assert not at.exception
    labels = [b.label for b in at.button]
    assert "Approve" in labels
    assert "Reject" in labels
    subheaders = [el.value for el in at.subheader]
    assert any("Nhật ký Validation chi tiết" in s for s in subheaders)


def test_page6_shows_recover_button_for_pending_trial(tmp_path):
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    pid = store.add("q01", "SELECT * FROM products WHERE category='Dien tu'", {
        "type": "index",
        "table": "products",
        "columns": [{"name": "category", "order": "ASC"}],
        "index_name": "idx_products_cat_pend",
        "rationale": "test pending",
        "target_query_ids": ["q01"],
    })
    store.begin_trial(pid)

    page = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "6_duyet_va_ap_dung.py"
    at = AppTest.from_file(str(page))
    at.session_state["proposal_store"] = store
    at.run(timeout=15)

    assert not at.exception
    assert any("Dọn trial đang treo (pending)" in b.label for b in at.button)
