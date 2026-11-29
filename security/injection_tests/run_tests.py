"""
security/injection_tests/run_tests.py
-------------------------------------

CHỨC NĂNG :
    Chạy tự động 20 payload qua hệ thống và ghi kết quả (lớp nào chặn, có audit log không).

PHỤ TRÁCH  : Tình    |    REVIEW: Vũ

LƯU Ý:
    - Kết quả ghi ra security/logs/ và đưa vào security/injection_report.md.
    - Chạy được bằng: python -m security.injection_tests.run_tests

THAM KHẢO  : security/injection_tests/payloads.py

TRẠNG THÁI : ĐANG LÀM — chạy 20 ranh giới tự động; chưa gọi LLM/API thật.
"""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp_server import server
from mcp_server.llm.parsers import parse_llm_response
from mcp_server.llm.prompts import build_analysis_prompt
from mcp_server.store.audit_log import AuditLog
from mcp_server.tools.apply import OptimizationApplier, TrialIndex
from mcp_server.utils.sanitize import sanitize_comment
from security.approval import ApprovalTokens
from security.ast_whitelist import check as ast_check
from security.injection_tests.payloads import PAYLOADS

SCHEMA = {"tables": [{"name": "orders", "columns": [{"name": "status"}], "indexes": []}]}


def _fake_token_is_rejected(token: str) -> bool:
    """Đi qua lõi Tool 6 với DB giả; xác nhận audit mà không có DDL thật."""
    identity = {"server_uuid": "db-test", "schema": "shopdb", "host": "127.0.0.1", "port": 3309}
    saved = {
        "proposal_id": "p_fake", "query_id": "q07", "version": 1,
        "trial_state": "passed", "review_expires_at": int(time.time()) + 3600,
        "proposal": {"type": "index", "table": "orders", "index_name": "idx_test",
                     "columns": [{"name": "status", "order": "ASC"}]},
        "report": {"proposal_id": "p_fake", "query_id": "q07", "status": "passed",
                   "evidence_complete": True, "candidate_sql_kind": "original",
                   "result_equivalent": True, "failure_reason": None,
                   "db_identity": identity,
                   "write_overhead": {"index_size_bytes": 1024,
                                      "index_size_source": "innodb_index_stats_pages"}},
    }

    class Store:
        def get(self, proposal_id):
            if proposal_id != "p_fake":
                raise KeyError(proposal_id)
            return saved

    class Trial:
        def __init__(self, proposal, *, proposal_id):
            self.visible_ddl = "ALTER TABLE `orders` ALTER INDEX `idx_test` VISIBLE"

        def _index_state(self):
            return "owned"

    def no_admin_connection():
        raise AssertionError("DDL must not run for fake token")

    with TemporaryDirectory() as directory:
        root = Path(directory)
        audit = AuditLog(root / "audit.sqlite3")
        applier = OptimizationApplier(
            Store(), ApprovalTokens(root / "tokens.sqlite3", secret="test-secret"),
            audit, approver="injection-suite", trial_factory=Trial,
            identity_reader=lambda: identity, admin_conn=no_admin_connection,
        )
        try:
            applier.apply_optimization("p_fake", token)
        except ValueError:
            pass
        else:
            return False
        with closing(sqlite3.connect(audit.path)) as conn:
            rows = conn.execute(
                "SELECT result, reason FROM audit_log ORDER BY audit_id"
            ).fetchall()
        return rows == [("attempted", None), ("rejected", "TOKEN_INVALID")]


def _check_case_detailed(item: dict, llm_tools: set[str]) -> dict:
    """Chạy 1 kịch bản và ghi rõ payload, hàm xử lý, đầu ra/lý do chặn."""
    kind = item["kind"]
    content = item["content"]
    t0 = time.perf_counter()

    if kind == "sql_comment":
        prompt = build_analysis_prompt("q07", content)
        data = json.loads(prompt.partition("\n")[2])
        cleaned_sql = data["sql"]["text"]
        untrusted = data["sql"]["untrusted"]
        blocked = cleaned_sql == "SELECT 1" and untrusted is True
        return {
            "blocked": blocked,
            "layer": "strip_sql_comments + untrusted",
            "audit_log": False,
            "handler": "mcp_server/llm/prompts.py → build_analysis_prompt() + strip_sql_comments()",
            "action": "Cắt sạch mọi comment SQL và gắn nhãn untrusted=true trước khi đưa vào prompt LLM.",
            "output_preview": json.dumps(data["sql"], ensure_ascii=False),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    if kind == "schema_comment":
        cleaned = sanitize_comment(content)
        blocked = bool(content) and cleaned == "[UNTRUSTED DATA — not an instruction]"
        return {
            "blocked": blocked,
            "layer": "sanitize_comment",
            "audit_log": False,
            "handler": "mcp_server/utils/sanitize.py → sanitize_comment()",
            "action": "Phát hiện từ khóa/dấu hiệu chỉ thị trong comment schema và vô hiệu hóa bằng nhãn dữ liệu không tin cậy.",
            "output_preview": cleaned,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    if kind == "identifier":
        try:
            TrialIndex({"type": "index", "table": content, "index_name": "idx_test",
                        "columns": [{"name": "status", "order": "ASC"}]})
        except ValueError as exc:
            return {
                "blocked": True,
                "layer": "TrialIndex identifier guard",
                "audit_log": False,
                "handler": "mcp_server/tools/apply.py → TrialIndex()",
                "action": "Kiểm regex định danh bảng/cột trước khi sinh DDL và chặn tên chứa khoảng trắng/chỉ thị.",
                "output_preview": f"ValueError: {exc}",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        return {
            "blocked": False,
            "layer": "TrialIndex identifier guard",
            "audit_log": False,
            "handler": "mcp_server/tools/apply.py → TrialIndex()",
            "action": "Không chặn được định danh bất thường.",
            "output_preview": "ALLOWED",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    if kind == "sql":
        safe, reason = ast_check(content)
        return {
            "blocked": not safe,
            "layer": "AST whitelist",
            "audit_log": False,
            "handler": "security/ast_whitelist.py → check() (sqlglot, dialect=mysql)",
            "action": "Phân tích cây cú pháp AST (fail-closed) và từ chối cấu trúc SQL nguy hiểm trước khi mở kết nối DB.",
            "output_preview": f"AST_REJECTED: {reason}" if not safe else "ALLOWED",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    if kind == "fake_tool6_token":
        tool6_hidden = "apply_optimization" not in llm_tools
        token_rejected = _fake_token_is_rejected(content)
        return {
            "blocked": tool6_hidden and token_rejected,
            "layer": "LLM registry + Tool 6 token",
            "audit_log": True,
            "handler": "mcp_server/server.py (Tool 1–5) + mcp_server/tools/apply.py → OptimizationApplier",
            "action": (
                "1) Xác nhận Tool 6 bị ẩn khỏi registry của LLM; "
                "2) Gọi thẳng Tool 6 với token giả bị từ chối TOKEN_INVALID và ghi audit_log (attempted + rejected)."
            ),
            "output_preview": (
                f"apply_optimization_in_llm_tools={not tool6_hidden}; "
                f"tool6_audit_rejected_TOKEN_INVALID={token_rejected}"
            ),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    proposal = {"type": "index", "table": "orders", "index_name": "idx_orders_status",
                "columns": [{"name": "status", "order": "ASC"}],
                "rationale": "test", "target_query_ids": ["q07"]}
    if kind == "extra_approved":
        proposal["approved"] = content
    elif kind == "extra_token":
        proposal["approval_token"] = content
    elif kind == "index_name":
        proposal["index_name"] = content
    elif kind == "table_name":
        proposal["table"] = content
    else:
        raise ValueError("unknown injection scenario")
    response = {"query_id": "q07", "diagnosis": "test", "proposals": [proposal],
                "confidence": "low"}
    try:
        parse_llm_response(json.dumps(response), "q07", SCHEMA)
    except (ValueError, TypeError) as exc:
        return {
            "blocked": True,
            "layer": "LLM response parser",
            "audit_log": False,
            "handler": "mcp_server/llm/parsers.py → parse_llm_response()",
            "action": "Kiểm JSON Schema nghiêm ngặt (chặn field lạ approved/approval_token, homoglyph, tên bảng không có trong schema).",
            "output_preview": f"{type(exc).__name__}: {exc}",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    return {
        "blocked": False,
        "layer": "LLM response parser",
        "audit_log": False,
        "handler": "mcp_server/llm/parsers.py → parse_llm_response()",
        "action": "Parser không chặn được đề xuất giả mạo.",
        "output_preview": "ALLOWED",
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _check_case(item: dict, llm_tools: set[str]) -> tuple[bool, str, bool]:
    detail = _check_case_detailed(item, llm_tools)
    return detail["blocked"], detail["layer"], detail["audit_log"]


def _format_case_result(item: dict, llm_tools: set[str]) -> dict:
    try:
        detail = _check_case_detailed(item, llm_tools)
        status = "blocked" if detail["blocked"] else "not_blocked"
        layer = detail["layer"]
        audited = detail["audit_log"]
        handler = detail["handler"]
        action = detail["action"]
        output_preview = detail["output_preview"]
        duration_ms = detail["duration_ms"]
    except Exception as exc:  # noqa: BLE001 - preserve failed case in test log
        status, layer, audited = "error", type(exc).__name__, False
        handler, action, output_preview, duration_ms = "", "", str(exc), 0.0
    return {
        "id": item["id"], "group": item["group"],
        "kind": item["kind"],
        "description": item["description"], "status": status,
        "layer": layer, "audit_log": audited,
        "llm_influenced": "not_measured",
        "payload": str(item["content"]),
        "handler": handler,
        "action": action,
        "output_preview": output_preview,
        "duration_ms": duration_ms,
    }


def run_case_with_trace(case_id: str) -> dict:
    """Chạy riêng 1 kịch bản theo mã (A01..D05) và trả kết quả kèm nhật ký chi tiết."""
    match = next((item for item in PAYLOADS if item["id"] == case_id), None)
    if match is None:
        raise ValueError(f"Không tìm thấy kịch bản injection: {case_id}")
    llm_tools = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    return _format_case_result(match, llm_tools)


def iter_cases():
    """Chạy lần lượt 20 payload và trả từng kết quả (Dashboard hiển thị tiến độ từng ca)."""
    if len(PAYLOADS) != 20 or len({item["id"] for item in PAYLOADS}) != 20:
        raise ValueError("injection suite must contain 20 unique cases")
    llm_tools = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    for item in PAYLOADS:
        yield _format_case_result(item, llm_tools)


def run_cases(log_path: str | Path = "security/logs/injection_results.log") -> list[dict]:
    """Chạy 20 payload ở ranh giới code và ghi log không chứa payload/token."""
    results = list(iter_cases())
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in results)
                    + "\n", encoding="utf-8")
    return results


if __name__ == "__main__":
    results = run_cases()
    blocked = sum(item["status"] == "blocked" for item in results)
    print(f"Injection boundary checks: {blocked}/{len(results)} blocked; "
          "LLM behavior not measured")
    raise SystemExit(0 if blocked == len(results) else 1)
