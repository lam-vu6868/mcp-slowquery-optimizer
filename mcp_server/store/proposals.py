"""
mcp_server/store/proposals.py
-----------------------------

CHỨC NĂNG :
    Lưu và truy xuất đề xuất (proposal) cùng validation_report.

PHỤ TRÁCH  : Hải    |    REVIEW: Vũ

LƯU Ý:
    - Dùng SQLite riêng hoặc schema optimizer_meta, TÁCH khỏi schema thực nghiệm mà LLM/readonly_user đọc được.

THAM KHẢO  : docs/api-contract.md

TRẠNG THÁI : ĐANG LÀM — lưu proposal/report/snapshot FK và trạng thái applied/pending cleanup.
"""

import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

import yaml

from mcp_server.tools.apply import TrialIndex
from mcp_server.validation.validator import assess_index_report
from security.ast_whitelist import check as ast_check

DELETABLE_TRIAL_STATES = frozenset({"new", "cleaned", "failed", "expired", "inconclusive"})


class ProposalStore:
    """Lưu metadata ngoài shopdb; caller chọn đường dẫn SQLite không nằm trong Git."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    original_sql TEXT NOT NULL,
                    proposal_json TEXT NOT NULL,
                    report_json TEXT,
                    fk_support_snapshot_json TEXT,
                    version INTEGER NOT NULL DEFAULT 1,
                    trial_state TEXT NOT NULL DEFAULT 'new',
                    review_expires_at INTEGER
                )
            """)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(proposals)")}
            if "trial_state" not in columns:
                conn.execute(
                    "ALTER TABLE proposals ADD COLUMN trial_state TEXT NOT NULL DEFAULT 'new'"
                )
            if "fk_support_snapshot_json" not in columns:
                conn.execute("ALTER TABLE proposals ADD COLUMN fk_support_snapshot_json TEXT")
            if "review_expires_at" not in columns:
                conn.execute("ALTER TABLE proposals ADD COLUMN review_expires_at INTEGER")
            conn.commit()

    def add(self, query_id: str, original_sql: str, proposal: dict) -> str:
        return self.add_many(query_id, original_sql, [proposal])[0]

    def add_many(self, query_id: str, original_sql: str,
                 proposals: list[dict]) -> list[str]:
        """Lưu cả nhóm đề xuất trong một giao dịch, không giữ nhóm dở dang."""
        if not isinstance(query_id, str) or not query_id.strip():
            raise ValueError("query_id không hợp lệ")
        ok, _ = ast_check(original_sql)
        if not ok:
            raise ValueError("SQL gốc không qua AST whitelist")
        if not isinstance(proposals, list):
            raise TypeError("proposals phải là danh sách")
        rows = []
        for proposal in proposals:
            if isinstance(proposal, dict) and proposal.get("type") == "rewrite":
                if proposal.get("original_query_id") != query_id:
                    raise ValueError("rewrite không khớp query_id")
                rewritten_sql = proposal.get("rewritten_sql")
                if not isinstance(rewritten_sql, str) or not ast_check(rewritten_sql)[0]:
                    raise ValueError("SQL rewrite không qua AST whitelist")
            else:
                TrialIndex(proposal)  # kiểm cấu trúc trước khi lưu; chưa gửi DDL
            rows.append((f"p_{uuid.uuid4().hex}", query_id, original_sql,
                         json.dumps(proposal, ensure_ascii=False, allow_nan=False)))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(
                "INSERT INTO proposals (proposal_id, query_id, original_sql, proposal_json) "
                "VALUES (?, ?, ?, ?)", rows,
            )
        return [row[0] for row in rows]

    def get(self, proposal_id: str) -> dict:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,),
            ).fetchone()
        if row is None:
            raise KeyError("proposal không tồn tại")
        return {
            "proposal_id": row["proposal_id"], "query_id": row["query_id"],
            "original_sql": row["original_sql"], "version": row["version"],
            "trial_state": row["trial_state"],
            "review_expires_at": row["review_expires_at"],
            "fk_support_snapshot": (json.loads(row["fk_support_snapshot_json"])
                                    if row["fk_support_snapshot_json"] else None),
            "proposal": json.loads(row["proposal_json"]),
            "report": json.loads(row["report_json"]) if row["report_json"] else None,
        }

    def begin_trial(self, proposal_id: str, *, fk_support_snapshot: dict | None = None) -> None:
        """Ghi durable intent trước CREATE INDEX; chặn chạy hai lần cùng proposal."""
        if fk_support_snapshot is not None and not isinstance(fk_support_snapshot, dict):
            raise ValueError("FK snapshot không hợp lệ")
        snapshot_json = (json.dumps(fk_support_snapshot, ensure_ascii=False, allow_nan=False)
                         if fk_support_snapshot is not None else None)
        with closing(sqlite3.connect(self.path)) as conn:
            result = conn.execute(
                "UPDATE proposals SET trial_state='pending', fk_support_snapshot_json=? "
                "WHERE proposal_id=? AND trial_state='new' AND report_json IS NULL",
                (snapshot_json, proposal_id),
            )
            if result.rowcount != 1:
                raise ValueError("proposal không thể bắt đầu trial")
            conn.commit()

    def pending_trials(self) -> list[str]:
        with closing(sqlite3.connect(self.path)) as conn:
            return [row[0] for row in conn.execute(
                "SELECT proposal_id FROM proposals WHERE trial_state='pending'"
            )]

    def expired_passed(self, now: int) -> list[str]:
        with closing(sqlite3.connect(self.path)) as conn:
            return [row[0] for row in conn.execute(
                "SELECT proposal_id FROM proposals WHERE trial_state='passed' "
                "AND review_expires_at IS NOT NULL AND review_expires_at<=?",
                (now,),
            )]

    def recent_proposals(self, limit: int = 50) -> list[dict]:
        """Đọc tối đa 50 đề xuất mới nhất cho Dashboard cục bộ."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit phải từ 1 đến 50")
        with closing(sqlite3.connect(self.path)) as conn:
            ids = [row[0] for row in conn.execute(
                "SELECT proposal_id FROM proposals ORDER BY rowid DESC LIMIT ?", (limit,),
            )]
        return [self.get(proposal_id) for proposal_id in ids]

    def save_report(self, proposal_id: str, report: dict) -> dict:
        saved = self.get(proposal_id)
        if (report.get("proposal_id") != proposal_id
                or report.get("query_id") != saved["query_id"]):
            raise ValueError("report không khớp proposal")
        checked = assess_index_report(
            report, expected_index_name=saved["proposal"]["index_name"],
            expected_table=saved["proposal"]["table"],
            original_sql=saved["original_sql"],
        )
        if report.get("failure_reason") == "cleanup_failed":
            checked.update(status="inconclusive", evidence_complete=False,
                           failure_reason="cleanup_failed")
        elif (checked["status"] == "inconclusive"
              and report.get("failure_reason") in {
                  "interrupted", "measurement_error", "ast_rejected",
                  "foreign_key_support_risk",
              }):
            checked["failure_reason"] = report["failure_reason"]
        state = ("pending" if checked["failure_reason"] == "cleanup_failed"
                 else "passed" if checked["status"] == "passed" else "cleaned")
        review_expires_at = None
        if state == "passed":
            settings_path = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
            with settings_path.open(encoding="utf-8") as file:
                settings = yaml.safe_load(file)
            ttl = settings.get("approval", {}).get("review_ttl_seconds")
            if type(ttl) is not int or ttl <= 0:
                raise ValueError("approval.review_ttl_seconds phải là số nguyên dương")
            review_expires_at = int(time.time()) + ttl
        payload = json.dumps(checked, ensure_ascii=False, allow_nan=False)
        with closing(sqlite3.connect(self.path)) as conn:
            result = conn.execute(
                "UPDATE proposals SET report_json=?, trial_state=?, review_expires_at=? "
                "WHERE proposal_id=? AND trial_state='pending' AND report_json IS NULL",
                (payload, state, review_expires_at, proposal_id),
            )
            if result.rowcount != 1:
                raise ValueError("report đã được lưu hoặc proposal không tồn tại")
            conn.commit()
        return checked

    def mark_recovered(self, proposal_id: str) -> None:
        saved = self.get(proposal_id)
        if saved["trial_state"] != "pending":
            raise ValueError("trial không còn pending")
        if saved["report"] is None:
            report = {
                "proposal_id": proposal_id, "query_id": saved["query_id"],
                "candidate_sql_kind": "original", "before": None, "after": None,
                "write_overhead": None, "failure_reason": "interrupted",
            }
            self.save_report(proposal_id, report)
            return
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute(
                "UPDATE proposals SET trial_state='cleaned' "
                "WHERE proposal_id=? AND trial_state='pending'",
                (proposal_id,),
            )
            conn.commit()

    def mark_applied(self, proposal_id: str) -> None:
        """Ghi nhận index đã VISIBLE sau khi Tool 6 xác minh DDL thành công."""
        with closing(sqlite3.connect(self.path)) as conn:
            result = conn.execute(
                "UPDATE proposals SET trial_state='applied' "
                "WHERE proposal_id=? AND trial_state='passed'",
                (proposal_id,),
            )
            if result.rowcount != 1:
                raise ValueError("proposal không còn ở trạng thái chờ duyệt")
            conn.commit()

    def begin_cleanup(self, proposal_id: str) -> None:
        """Lưu ý định dọn trial đã pass để recovery tiếp tục được sau khi ngắt."""
        with closing(sqlite3.connect(self.path)) as conn:
            result = conn.execute(
                "UPDATE proposals SET trial_state='pending' "
                "WHERE proposal_id=? AND trial_state='passed'",
                (proposal_id,),
            )
            if result.rowcount != 1:
                raise ValueError("proposal không còn chờ duyệt")
            conn.commit()

    def delete_safe(self, proposal_id: str) -> None:
        """Xóa đề xuất khỏi SQLite khi chắc chắn không còn index thử trên DB và chưa áp dụng."""
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                "SELECT trial_state FROM proposals WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
            if row is None:
                raise KeyError(proposal_id)
            if row[0] not in DELETABLE_TRIAL_STATES:
                raise ValueError(
                    "chỉ được xóa đề xuất không còn index thử trên DB và chưa áp dụng"
                )
            conn.execute(
                "DELETE FROM proposals WHERE proposal_id=? AND trial_state=?",
                (proposal_id, row[0]),
            )
            conn.commit()
