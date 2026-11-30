"""
tests/test_quick_apply_from_trial.py
------------------------------------

Kiểm tra quick_apply_from_trial() trong dashboard/backend.py:
đo Write Lab + dung lượng + cấp Approval Token 1 lần + bật VISIBLE + ghi Audit log,
và chặn kết quả lệch hash / rewrite / tự rollback khi lỗi.
"""

import sqlite3
from contextlib import closing, contextmanager

import pytest

from dashboard.backend import quick_apply_from_trial
from mcp_server.store.proposals import ProposalStore

INDEX_PROPOSAL = {
    "type": "index",
    "table": "orders",
    "columns": [{"name": "status", "order": "ASC"}],
    "index_name": "idx_orders_status_quick",
    "rationale": "test quick apply",
    "target_query_ids": ["q07"],
}


def _passed_trial() -> dict:
    return {
        "status": "passed",
        "mode": "fast",
        "before": {"p95_ms": 2000.0, "result_hash": "sha256:aaa", "row_count": 5},
        "after": {"p95_ms": 800.0, "result_hash": "sha256:aaa", "row_count": 5},
        "index_usage": {"idx_orders_status_quick": True},
    }


def test_quick_apply_measures_write_tradeoff_applies_and_audits(monkeypatch, tmp_path):
    monkeypatch.setattr("dashboard.backend.Config.APPROVAL_SECRET", "quick-test-secret")
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    pid = store.add("q07", "SELECT * FROM orders WHERE status='paid'", INDEX_PROPOSAL)
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    (csv_dir / "orders.csv").write_text("order_id,status\n", encoding="utf-8")

    executed_ddl: list[str] = []
    events: list[str] = []

    class FakeTrial:
        def __init__(self, proposal, *, proposal_id):
            self.visible_ddl = "ALTER TABLE `orders` ALTER INDEX `idx_orders_status_quick` VISIBLE"

        def create(self):
            events.append("created")

        def size_delta(self):
            return {"index_size_bytes": 50 * 1048576, "index_size_source": "innodb_index_stats_pages"}

        def drop(self):
            events.append("dropped")

    @contextmanager
    def fake_admin_conn():
        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def execute(self, sql):
                executed_ddl.append(sql)

        class Conn:
            def cursor(self):
                return Cur()

        yield Conn()

    audit_path = tmp_path / "audit.sqlite3"
    result = quick_apply_from_trial(
        store, pid,
        trial_result=_passed_trial(),
        write_csv_dir=csv_dir,
        token_path=tmp_path / "tokens.sqlite3",
        audit_path=audit_path,
        trial_factory=FakeTrial,
        write_measurer=lambda _prop, *, csv_dir: {
            "sample_rows": 100000, "preload_rows": 100000,
            "before_rows_per_second": 60000.0, "after_rows_per_second": 50000.0,
            "insert_throughput_change_pct": -16.67,
        },
        admin_conn=fake_admin_conn,
        identity_reader=lambda: {"host": "127.0.0.1", "port": 3309, "schema": "shopdb", "server_uuid": "u-1"},
        marker_checker=lambda: None,
    )

    assert events == ["created"]
    assert any("ALTER INDEX `idx_orders_status_quick` VISIBLE" in s for s in executed_ddl)
    assert result["write_overhead"]["insert_throughput_change_pct"] == -16.67
    assert result["write_overhead"]["index_size_bytes"] == 50 * 1048576

    with closing(sqlite3.connect(audit_path)) as conn:
        rows = conn.execute("SELECT result FROM audit_log ORDER BY audit_id").fetchall()
    assert rows == [("attempted",), ("applied",)]


def test_quick_apply_rejects_mismatched_hash_and_rolls_back_on_error(monkeypatch, tmp_path):
    monkeypatch.setattr("dashboard.backend.Config.APPROVAL_SECRET", "quick-test-secret")
    store = ProposalStore(tmp_path / "proposals.sqlite3")
    pid = store.add("q07", "SELECT * FROM orders WHERE status='paid'", INDEX_PROPOSAL)
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    (csv_dir / "orders.csv").write_text("order_id,status\n", encoding="utf-8")

    bad_trial = _passed_trial()
    bad_trial["after"]["result_hash"] = "sha256:DIFFERENT"
    with pytest.raises(ValueError, match="hash không khớp"):
        quick_apply_from_trial(
            store, pid, trial_result=bad_trial, write_csv_dir=csv_dir,
            marker_checker=lambda: None,
        )

    dropped = []

    class BoomTrial:
        def __init__(self, proposal, *, proposal_id):
            self.visible_ddl = "ALTER TABLE `orders` ALTER INDEX `idx_orders_status_quick` VISIBLE"

        def create(self):
            pass

        def size_delta(self):
            raise RuntimeError("boom size")

        def drop(self):
            dropped.append(True)

    with pytest.raises(RuntimeError, match="boom size"):
        quick_apply_from_trial(
            store, pid, trial_result=_passed_trial(), write_csv_dir=csv_dir,
            token_path=tmp_path / "tokens.sqlite3", audit_path=tmp_path / "audit.sqlite3",
            trial_factory=BoomTrial,
            write_measurer=lambda _p, *, csv_dir: {"sample_rows": 100000},
            identity_reader=lambda: {"host": "127.0.0.1", "port": 3309, "schema": "shopdb", "server_uuid": "u-1"},
            marker_checker=lambda: None,
        )
    assert dropped == [True]
