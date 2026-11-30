"""
dashboard/backend.py
--------------------

CHỨC NĂNG : Mở proposal store, khôi phục trial, gọi Validation và Tool 6 cục bộ.
PHỤ TRÁCH  : Tình    |    REVIEW: Vũ + Hải
LƯU Ý      : Store runtime nằm ngoài Git; không dùng store của lab đã xóa index.
             Người duyệt là OS account chạy Streamlit; chỉ dùng khi Dashboard nghe loopback.
THAM KHẢO  : docs/api-contract.md (Validation Layer), mcp_server/validation/rollback.py
"""

import asyncio
import getpass
import hashlib
import json
import os
import sys
from contextlib import suppress
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from mcp_server.dashboard_server import make_dashboard_mcp
from mcp_server.llm.agent import analyze_query
from mcp_server.llm.groq import create_gemini_client, create_groq_client
from mcp_server.llm.prompts import build_analysis_prompt
from mcp_server.store.audit_log import AuditLog
from mcp_server.store.proposals import ProposalStore
from mcp_server.tools.apply import OptimizationApplier, TrialIndex, check_approval
from mcp_server.tools.slow_queries import get_slow_queries
from mcp_server.utils.config import Config
from mcp_server.utils.db import current_db_identity, get_admin_conn, get_conn
from mcp_server.validation.rollback import (
    expire_waiting_trials,
    recover_interrupted_trials,
    reject_saved_index,
)
from mcp_server.validation.validator import validate_saved_index
from mcp_server.validation.write_overhead import measure_insert_overhead
from security.approval import ApprovalTokens
from security.ast_whitelist import check as ast_check

DEFAULT_STORE_PATH = Path(os.getenv("DASHBOARD_STORE_PATH") or (
    Path(__file__).resolve().parents[1] / "data" / "outputs" / "proposals.sqlite3"
))
DEFAULT_TOKEN_PATH = DEFAULT_STORE_PATH.with_name("approval_tokens.sqlite3")
DEFAULT_AUDIT_PATH = DEFAULT_STORE_PATH.with_name("audit.sqlite3")


def initialize_backend(store_path: Path = DEFAULT_STORE_PATH) -> ProposalStore:
    """Dọn trial pending trước khi trả store cho backend Dashboard."""
    store = ProposalStore(store_path)
    results = recover_interrupted_trials(store)
    failed = [proposal_id for proposal_id, result in results.items()
              if result == "recovery_failed"]
    if failed:
        raise RuntimeError("Không khôi phục được trial: " + ", ".join(failed))
    expired = expire_waiting_trials(store)
    failed = [proposal_id for proposal_id, result in expired.items()
              if result == "cleanup_failed"]
    if failed:
        raise RuntimeError("Không dọn được trial hết hạn: " + ", ".join(failed))
    return store


async def load_slow_queries(source: str, *, limit: int = 10) -> list[dict]:
    """Đọc tối đa `limit` (1–100) query từ Tool 1 và giữ nhãn dữ liệu không tin cậy."""
    if source not in ("performance_schema", "slow_log"):
        raise ValueError("nguồn slow query không hợp lệ")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit phải từ 1 đến 100")
    payload = json.loads(await get_slow_queries(limit=limit, source=source))
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = (data.get("queries") if payload.get("ok") is True
            and isinstance(data, dict) else None)
    if not isinstance(rows, list) or len(rows) > limit or any(
        not isinstance(row, dict)
        or not isinstance(row.get("query_id"), str)
        or not isinstance(row.get("sql_text"), str)
        or row.get("untrusted") is not True
        for row in rows
    ):
        raise ValueError("Tool 1 không trả danh sách slow query hợp lệ")
    return rows


async def generate_proposals_from_dashboard(
    store: ProposalStore, query_id: str, sql: str, *,
    trace: list[dict] | None = None,
) -> list[str]:
    """Kiểm SQL, gọi LLM với Tool 1–5 rồi lưu đề xuất đã qua parser."""
    if not isinstance(query_id, str) or not 1 <= len(query_id.strip()) <= 128:
        raise ValueError("query_id không hợp lệ")
    ast_ok, ast_reason = (
        ast_check(sql) if isinstance(sql, str) else (False, "SQL không phải chuỗi")
    )
    if not ast_ok:
        raise ValueError("SQL không qua AST whitelist")
    if trace is not None:
        trace.append({
            "step": "ast_whitelist",
            "passed": True,
            "reason": ast_reason or "SELECT hợp lệ, không chứa lệnh/hàm nguy hiểm",
        })
    build_analysis_prompt(query_id, sql)  # kiểm giới hạn SQL trước khi gọi API

    provider = (os.getenv("LLM_PROVIDER") or "groq").strip().lower()
    llm_client = create_gemini_client() if provider == "gemini" else create_groq_client()
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mcp_server.server"],
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    try:
        async with (
            asyncio.timeout(180),
            stdio_client(params) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            await session.initialize()
            extra = {"trace": trace} if trace is not None else {}
            result = await analyze_query(
                query_id, sql, llm_client=llm_client, mcp_client=session,
                **extra,
            )
    finally:
        await llm_client.close()

    if (result.get("query_id") != query_id
            or not isinstance(result.get("proposals"), list)):
        raise ValueError("LLM không trả đề xuất hợp lệ")
    proposal_ids = store.add_many(query_id, sql, result["proposals"])
    if trace is not None:
        summary_items = []
        for pid, prop in zip(proposal_ids, result["proposals"], strict=False):
            if prop.get("type") == "index":
                cols = [c.get("name", "?") for c in prop.get("columns", [])]
                summary_items.append({
                    "proposal_id": pid,
                    "type": "index",
                    "target": f"{prop.get('table')}({', '.join(cols)})",
                    "index_name": prop.get("index_name"),
                    "rationale": prop.get("rationale", ""),
                })
            else:
                summary_items.append({
                    "proposal_id": pid,
                    "type": "rewrite",
                    "rewritten_sql": (prop.get("rewritten_sql") or "")[:400],
                    "rationale": prop.get("rationale", ""),
                })
        trace.append({
            "step": "saved_proposals",
            "count": len(proposal_ids),
            "proposals": summary_items,
        })
    return proposal_ids


async def validate_proposal(
    store: ProposalStore, proposal_id: str, *, write_csv_dir: Path,
) -> dict:
    """Dùng store đã qua recovery để lưu trạng thái trial và report."""
    return await validate_saved_index(store, proposal_id, write_csv_dir=write_csv_dir)


async def validate_from_dashboard(
    store: ProposalStore, proposal_id: str, *, write_csv_dir: Path,
) -> dict:
    """Chỉ mở đường Validation từ UI trên validation lab riêng đã kiểm marker."""
    if (Config.DB_HOST != "127.0.0.1" or Config.DB_PORT != 3309
            or Config.DB_NAME != "shopdb"):
        raise ValueError("Dashboard chỉ chạy Validation trên lab 3309")
    saved = store.get(proposal_id)
    if saved["trial_state"] != "new" or saved["proposal"].get("type") != "index":
        raise ValueError("proposal không ở trạng thái chờ Validation")
    write_csv_dir = Path(write_csv_dir)
    if not (write_csv_dir / f"{saved['proposal']['table']}.csv").is_file():
        raise ValueError("thiếu CSV của bảng đề xuất")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT marker FROM mcp_validation_lab_identity LIMIT 1")
        row = cur.fetchone()
    if not row or row.get("marker") != "mcp-validation-lab-v1":
        raise ValueError("DB không có marker validation lab hợp lệ")
    return await validate_proposal(store, proposal_id, write_csv_dir=write_csv_dir)


def reject_from_dashboard(store: ProposalStore, proposal_id: str) -> str:
    """Dọn trial đã pass qua guard DB/marker/snapshot của Validation."""
    return reject_saved_index(store, proposal_id)


def delete_proposal_from_dashboard(store: ProposalStore, proposal_id: str) -> None:
    """Xóa đề xuất cũ/dư không còn index thử trên DB khỏi danh sách SQLite."""
    store.delete_safe(proposal_id)


def approval_precheck(store: ProposalStore, proposal_id: str, *,
                      trial_factory=TrialIndex) -> str:
    """Trả DDL chuẩn nếu report đạt và trial vẫn thuộc proposal, chưa cấp token."""
    return check_approval(store, proposal_id, trial_factory=trial_factory,
                          identity_reader=current_db_identity)


def issue_approval_token(store: ProposalStore, proposal_id: str, *,
                         token_path: Path = DEFAULT_TOKEN_PATH,
                         trial_factory=TrialIndex) -> str:
    """Ký đúng DDL của proposal đã qua precheck; chỉ backend Dashboard gọi."""
    ddl = approval_precheck(store, proposal_id, trial_factory=trial_factory)
    version = store.get(proposal_id)["version"]
    return ApprovalTokens(token_path, secret=Config.APPROVAL_SECRET).issue_token(
        proposal_id, version, ddl,
    )


async def apply_from_dashboard(store: ProposalStore, proposal_id: str, *,
                               token_path: Path = DEFAULT_TOKEN_PATH,
                               audit_path: Path = DEFAULT_AUDIT_PATH) -> dict:
    """Luồng cục bộ: lấy OS account, cấp token rồi gọi registry Tool 6 riêng."""
    approver = getpass.getuser().strip()
    if not approver:
        raise ValueError("không xác định được tài khoản cục bộ")
    token = issue_approval_token(store, proposal_id, token_path=token_path)
    applier = OptimizationApplier(
        store, ApprovalTokens(token_path, secret=Config.APPROVAL_SECRET),
        AuditLog(audit_path), approver=approver,
    )
    result = await make_dashboard_mcp(applier).call_tool(
        "apply_optimization", {"proposal_id": proposal_id, "approval_token": token},
    )
    if result.is_error:
        raise RuntimeError("Tool 6 không áp dụng được đề xuất; kiểm tra audit")
    return json.loads(result.content[0].text)


def _check_validation_lab_marker() -> None:
    if (Config.DB_HOST != "127.0.0.1" or Config.DB_PORT != 3309
            or Config.DB_NAME != "shopdb"):
        raise ValueError("Chế độ duyệt nhanh chỉ chạy trên validation lab 3309")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT marker FROM mcp_validation_lab_identity LIMIT 1")
        row = cur.fetchone()
    if not row or row.get("marker") != "mcp-validation-lab-v1":
        raise ValueError("DB không có marker validation lab hợp lệ")


def quick_apply_from_trial(
    store: ProposalStore,
    proposal_id: str,
    *,
    trial_result: dict,
    write_csv_dir: str | Path,
    token_path: Path = DEFAULT_TOKEN_PATH,
    audit_path: Path = DEFAULT_AUDIT_PATH,
    trial_factory=TrialIndex,
    write_measurer=measure_insert_overhead,
    admin_conn=get_admin_conn,
    identity_reader=current_db_identity,
    marker_checker=_check_validation_lab_marker,
) -> dict:
    """Áp dụng nhanh từ kết quả đạt ở Trang 3: đo Write Lab 3308 + dung lượng + cấp token 1 lần + VISIBLE."""
    marker_checker()
    before = (trial_result or {}).get("before") or {}
    after = (trial_result or {}).get("after") or {}
    if (not isinstance(trial_result, dict) or trial_result.get("status") != "passed"
            or not before.get("result_hash")
            or before.get("result_hash") != after.get("result_hash")
            or before.get("row_count") != after.get("row_count")):
        raise ValueError("Kết quả chạy thử ở Trang 3 chưa đạt hoặc hash không khớp")

    saved = store.get(proposal_id)
    proposal = saved["proposal"]
    if proposal.get("type") != "index":
        raise ValueError("Chỉ áp dụng đề xuất index; rewrite chỉ để hiển thị")
    if saved["trial_state"] not in ("new", "cleaned"):
        raise ValueError("Đề xuất không ở trạng thái sẵn sàng áp dụng nhanh")

    write_csv_dir = Path(write_csv_dir)
    if not (write_csv_dir / f"{proposal['table']}.csv").is_file():
        raise ValueError("Thiếu file CSV của bảng đề xuất cho Write Lab 3308")

    approver = getpass.getuser().strip()
    if not approver:
        raise ValueError("Không xác định được tài khoản cục bộ")

    db_identity = identity_reader()
    write_stats = write_measurer(proposal, csv_dir=write_csv_dir)
    trial = trial_factory(proposal, proposal_id=proposal_id)
    audit = AuditLog(audit_path)
    ddl = trial.visible_ddl
    ddl_hash = hashlib.sha256(ddl.encode("utf-8")).hexdigest()

    created = False
    try:
        trial.create()
        created = True
        size_info = trial.size_delta()
        audit.append(
            proposal_id=proposal_id, ddl_sha256=None, result="attempted",
            approver=approver, source="dashboard_quick", reason=None,
        )
        tokens = ApprovalTokens(token_path, secret=Config.APPROVAL_SECRET)
        token = tokens.issue_token(proposal_id, saved["version"], ddl)
        if not tokens.verify_token(token, proposal_id, saved["version"], ddl):
            audit.append(
                proposal_id=proposal_id, ddl_sha256=ddl_hash, result="rejected",
                approver=approver, source="dashboard_quick", reason="TOKEN_INVALID",
            )
            raise ValueError("TOKEN_INVALID")
        with admin_conn() as conn, conn.cursor() as cur:
            cur.execute("SET SESSION lock_wait_timeout = 5")
            cur.execute(ddl)
        audit.append(
            proposal_id=proposal_id, ddl_sha256=ddl_hash, result="applied",
            approver=approver, source="dashboard_quick", reason=None,
        )
    except Exception:
        if created:
            with suppress(Exception):
                trial.drop()
        raise

    return {
        "proposal_id": proposal_id,
        "query_id": saved["query_id"],
        "table": proposal["table"],
        "index_name": proposal["index_name"],
        "visible_ddl": ddl,
        "ddl_sha256": ddl_hash,
        "approver": approver,
        "db_identity": db_identity,
        "read_before": before,
        "read_after": after,
        "write_overhead": {**write_stats, **size_info},
        "mode": trial_result.get("mode", "fast"),
    }
