"""
tests/test_llm_trace_log.py
---------------------------

Kiểm tra cơ chế ghi và hiển thị Nhật ký luồng xử lý chi tiết (Execution Trace)
trong mcp_server/llm/agent.py, dashboard/journey.py và Trang 2 Dashboard.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from dashboard.journey import get_journey, record_llm_trace, select_query
from mcp_server.llm import agent


def _tool_def(name: str):
    return SimpleNamespace(name=name, description=f"desc {name}", input_schema={"type": "object"})


class _FakeMCP:
    async def list_tools(self):
        return SimpleNamespace(tools=[
            _tool_def("get_slow_queries"),
            _tool_def("get_schema"),
            _tool_def("get_table_stats"),
            _tool_def("explain_query"),
            _tool_def("benchmark_query"),
            _tool_def("apply_optimization"),  # phải bị lọc bỏ khỏi danh sách gửi AI
        ])

    async def call_tool(self, name: str, arguments: dict):
        payload = {
            "ok": True,
            "data": {
                "tables": [{
                    "name": "orders",
                    "columns": [
                        {"name": "order_id"},
                        {"name": "status"},
                        {"name": "order_date"},
                    ],
                    "indexes": [],
                }],
            },
            "error": None,
            "meta": {"tool": name, "duration_ms": 14, "truncated": False},
        }
        return SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(type="text", text=json.dumps(payload))],
        )


class _FakeLLM:
    def __init__(self):
        self._turn = 0
        self.messages = self

    async def create(self, **_kwargs):
        self._turn += 1
        if self._turn == 1:
            return SimpleNamespace(
                stop_reason="tool_use",
                content=[SimpleNamespace(
                    type="tool_use", id="tu_1",
                    name="get_schema", input={"tables": ["orders"]},
                )],
            )
        final_json = json.dumps({
            "query_id": "q07",
            "diagnosis": "Thiếu composite index trên orders",
            "proposals": [{
                "type": "index",
                "table": "orders",
                "columns": [
                    {"name": "status", "order": "ASC"},
                    {"name": "order_date", "order": "ASC"},
                ],
                "index_name": "idx_orders_status_date",
                "rationale": "status lọc bằng, order_date lọc khoảng",
                "target_query_ids": ["q07"],
            }],
            "confidence": "high",
        })
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=final_json)],
        )


@pytest.mark.asyncio
async def test_analyze_query_records_detailed_trace_without_leaking_to_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(agent, "DEFAULT_RUN_DIR", tmp_path)
    trace: list[dict] = []
    sql_with_comment = "SELECT * FROM orders /* comment doc hai */ WHERE status = 'paid'"

    result = await agent.analyze_query(
        "q07", sql_with_comment,
        llm_client=_FakeLLM(), mcp_client=_FakeMCP(),
        llm_settings={
            "model": "test-model", "temperature": 0.0,
            "max_tokens": 500, "max_tool_calls_per_query": 4, "json_retry": 1,
        },
        trace=trace,
    )

    assert result["query_id"] == "q07"
    steps = [item["step"] for item in trace]
    assert steps == ["sanitize_and_prompt", "mcp_tools_ready", "tool_call", "llm_parse"]

    assert trace[0]["had_comments"] is True
    assert "comment doc hai" not in trace[0]["cleaned_sql_preview"]

    assert trace[1]["tool6_hidden"] is True
    assert "apply_optimization" not in trace[1]["allowed_tools"]
    assert len(trace[1]["allowed_tools"]) == 5

    assert trace[2]["turn"] == 1
    assert trace[2]["tool_name"] == "get_schema"
    assert trace[2]["arguments"] == {"tables": ["orders"]}
    assert trace[2]["ok"] is True
    assert trace[2]["duration_ms"] == 14.0
    assert "orders" in trace[2]["result_summary"]

    assert trace[3]["status"] == "parsed"
    assert trace[3]["confidence"] == "high"
    assert trace[3]["proposal_count"] == 1

    # File run log trên đĩa vẫn chỉ lưu hash, không lưu raw SQL hay arguments.
    disk_files = list(tmp_path.glob("*.json"))
    assert len(disk_files) == 1
    disk_text = disk_files[0].read_text(encoding="utf-8")
    assert "comment doc hai" not in disk_text
    assert '"arguments"' not in disk_text


def test_journey_stores_and_exposes_llm_trace():
    state: dict = {}
    select_query(state, "q01", "SELECT 1", "catalog")
    record_llm_trace(state, [{"step": "ast_whitelist", "passed": True}])
    journey = get_journey(state)
    assert journey is not None
    assert journey["llm_trace"] == [{"step": "ast_whitelist", "passed": True}]


def test_tab2_renders_trace_section_from_session_state(monkeypatch, tmp_path):
    from mcp_server.store.proposals import ProposalStore

    store = ProposalStore(tmp_path / "proposals.sqlite3")
    monkeypatch.setattr("dashboard.backend.DEFAULT_STORE_PATH", tmp_path / "proposals.sqlite3")

    page = Path(__file__).resolve().parents[1] / "dashboard" / "pages" / "2_llm_de_xuat.py"
    at = AppTest.from_file(str(page))
    at.session_state["proposal_store"] = store
    select_query(at.session_state, "q01", "SELECT 1", "catalog")
    record_llm_trace(at.session_state, [
        {"step": "ast_whitelist", "passed": True, "reason": "SELECT hợp lệ"},
        {
            "step": "tool_call", "turn": 1, "tool_name": "get_schema",
            "arguments": {"tables": ["orders"]}, "ok": True,
            "duration_ms": 12.0, "result_summary": "Đọc schema 1 bảng: orders",
            "result_preview": '{"ok": true}',
        },
        {
            "step": "llm_parse", "status": "parsed", "retry_count": 0,
            "diagnosis": "Thiếu index", "confidence": "high", "proposal_count": 1,
        },
    ])
    at.run(timeout=15)

    assert not at.exception
    subheaders = [el.value for el in at.subheader]
    assert any("Nhật ký luồng xử lý chi tiết" in text for text in subheaders)
