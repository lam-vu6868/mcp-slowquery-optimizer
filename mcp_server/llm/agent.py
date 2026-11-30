"""
mcp_server/llm/agent.py
-----------------------

CHỨC NĂNG :
    Agent loop: gọi LLM qua client, cho phép Tool 1-5, nhận đề xuất cuối dạng JSON.

PHỤ TRÁCH  : Vũ    |    REVIEW: Tường

LƯU Ý:
    - CHỈ nạp danh sách Tool 1-5 cho LLM (không có apply_optimization).
    - Ghim model version, temperature thấp (0-0.2) để Consistency Rate có ý nghĩa; lấy từ config/settings.yaml.
    - Ghi metadata và hash của prompt/tool/kết quả vào data/outputs/runs/; không ghi SQL hoặc bí mật.
    - Có giới hạn số lượt tool call và ngân sách token mỗi query.

CẦN LÀM:
    [x] Vòng lặp tool-use (đã kiểm bằng client giả và thử q07 qua Groq/MCP/MySQL).
    [x] Retry khi JSON sai schema (tối đa 2 lần; đã kiểm bằng client giả).
    [x] Ghi metadata/hash lần chạy (đã kiểm bằng client giả).
    [x] Adapter Groq đã có; q07 có bốn lượt kiểm tra lại thành công qua API + MCP/MySQL.

THAM KHẢO  : docs/api-contract.md (mục 2.3), config/settings.yaml

TRẠNG THÁI : ĐANG LÀM — q07 có các lượt parse thành công; chưa đo 30 query.
"""

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from mcp_server.llm.parsers import parse_llm_response
from mcp_server.llm.prompts import PROMPT_VERSION, SYSTEM_PROMPT, build_analysis_prompt
from mcp_server.utils.config import load_llm_settings
from mcp_server.utils.sanitize import strip_sql_comments

ALLOWED_TOOL_NAMES = frozenset({
    "get_slow_queries", "get_schema", "get_table_stats",
    "explain_query", "benchmark_query",
})
SCHEMA_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEFAULT_RUN_DIR = Path(__file__).resolve().parents[2] / "data" / "outputs" / "runs"


def _sha256(text: str) -> str:
    """Tạo dấu vân tay 64 ký tự hex; không lưu nội dung đầu vào."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    """Ghi thời gian run theo ISO 8601 UTC của contract."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _write_run_record(record: dict) -> None:
    """Ghi JSON qua file tạm rồi đổi tên để tránh bản ghi dở dang."""
    DEFAULT_RUN_DIR.mkdir(parents=True, exist_ok=True)
    temporary = DEFAULT_RUN_DIR / f".{record['run_id']}.tmp"
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(DEFAULT_RUN_DIR / f"{record['run_id']}.json")


TRACE_PREVIEW_LIMIT = 2500


def _append_trace(trace: list[dict] | None, step: str, **fields) -> None:
    if trace is not None:
        trace.append({"ts": _utc_now(), "step": step, **fields})


def _summarize_tool_result(
    tool_name: str, content: str,
) -> tuple[str, bool | None, float | None]:
    """Tạo tóm tắt tiếng Việt ngắn gọn từ JSON trả về của MCP tool."""
    try:
        payload = json.loads(content)
    except (ValueError, TypeError):
        return f"Trả về text ({len(content)} ký tự)", None, None
    if not isinstance(payload, dict):
        return f"Trả về JSON ({len(content)} ký tự)", None, None

    ok = payload.get("ok") if isinstance(payload.get("ok"), bool) else None
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    raw_dur = meta.get("duration_ms")
    dur = float(raw_dur) if isinstance(raw_dur, (int, float)) else None

    if ok is False:
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        return f"Lỗi {err.get('code', 'ERROR')}: {err.get('message', '')}", False, dur

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    if tool_name == "get_slow_queries":
        queries = data.get("queries") if isinstance(data.get("queries"), list) else []
        return f"Trả về {len(queries)} slow query (đã cắt comment, untrusted=true)", ok, dur
    if tool_name == "get_schema":
        tables = data.get("tables") if isinstance(data.get("tables"), list) else []
        names = [t.get("name", "?") for t in tables if isinstance(t, dict)]
        return f"Đọc schema {len(tables)} bảng: {', '.join(names) or 'không có'}", ok, dur
    if tool_name == "get_table_stats":
        table = data.get("table", "?")
        rows = data.get("row_count_estimate")
        cols = data.get("columns") if isinstance(data.get("columns"), list) else []
        return f"Thống kê bảng {table}: ~{rows} dòng, {len(cols)} cột", ok, dur
    if tool_name == "explain_query":
        access = data.get("access_type", "?")
        cost = data.get("query_cost")
        rows = data.get("rows_examined_estimate")
        return f"EXPLAIN ({access}): cost={cost}, rows≈{rows}", ok, dur
    if tool_name == "benchmark_query":
        return f"Benchmark: P50={data.get('p50_ms')} ms, P95={data.get('p95_ms')} ms", ok, dur
    return f"Hoàn tất ({len(content)} ký tự)", ok, dur


async def _run_agent_loop(
    query_id: str,
    user_prompt: str,
    *,
    llm_client,
    mcp_client,
    llm_settings: dict,
    schema_data: dict | None = None,
    run_record: dict,
    trace: list[dict] | None = None,
) -> dict:
    """Thực hiện hội thoại LLM/MCP; cập nhật hash vào bản ghi run."""
    tool_list = await mcp_client.list_tools()
    available = {
        tool.name: tool for tool in tool_list.tools
        if tool.name in ALLOWED_TOOL_NAMES
    }
    if set(available) != ALLOWED_TOOL_NAMES:
        raise RuntimeError("MCP chưa cung cấp đủ Tool 1–5")
    _append_trace(
        trace, "mcp_tools_ready",
        allowed_tools=sorted(available), tool6_hidden=True,
    )

    # Lọc tại host để Tool 6 không lọt vào danh sách gửi cho LLM.
    tools = [{
        "name": tool.name,
        "description": tool.description or "",
        "input_schema": tool.input_schema,
    } for tool in available.values()]
    max_tool_calls = llm_settings["max_tool_calls_per_query"]
    if type(max_tool_calls) is not int or max_tool_calls < 1:
        raise ValueError("max_tool_calls_per_query phải là số nguyên dương")
    max_retries = llm_settings["json_retry"]
    if type(max_retries) is not int or not 0 <= max_retries <= 2:
        raise ValueError("json_retry phải là số nguyên từ 0 đến 2")

    messages = [{"role": "user", "content": user_prompt}]
    tool_call_count = 0
    retry_count = 0
    while True:
        response = await llm_client.messages.create(
            model=llm_settings["model"],
            max_tokens=llm_settings["max_tokens"],
            temperature=llm_settings["temperature"],
            system=SYSTEM_PROMPT,
            messages=messages,
            tools=tools,
        )
        if response.stop_reason == "end_turn":
            text = "".join(block.text for block in response.content if block.type == "text")
            run_record["response_sha256"] = _sha256(text)
            try:
                if not text:
                    raise ValueError("LLM không trả JSON")
                parsed = parse_llm_response(text, query_id, schema_data)
                _append_trace(
                    trace, "llm_parse",
                    status="parsed",
                    retry_count=retry_count,
                    diagnosis=parsed.get("diagnosis", ""),
                    confidence=parsed.get("confidence", ""),
                    proposal_count=len(parsed.get("proposals", [])),
                )
                return parsed
            except (ValueError, TypeError) as exc:
                if retry_count == max_retries:
                    _append_trace(
                        trace, "llm_parse",
                        status="parse_failed",
                        retry_count=retry_count,
                        error=str(exc),
                    )
                    return {
                        "query_id": query_id,
                        "status": "parse_failed",
                        "error": {"code": "PARSE_FAILED", "message": str(exc)},
                    }
                retry_count += 1
                _append_trace(
                    trace, "llm_parse",
                    status="retry",
                    retry_count=retry_count,
                    error=str(exc),
                )
                messages.append({"role": "assistant", "content": response.content})
                messages.append({
                    "role": "user",
                    "content": (
                        f"JSON chưa hợp lệ: {exc}. Hãy trả lại đúng một JSON object theo schema, "
                        f"giữ query_id là {query_id}."
                    ),
                })
                continue
        if response.stop_reason != "tool_use":
            raise RuntimeError(f"LLM dừng trước câu trả lời cuối: {response.stop_reason}")

        uses = [block for block in response.content if block.type == "tool_use"]
        if not uses:
            raise RuntimeError("tool_use không có yêu cầu gọi tool")
        if tool_call_count + len(uses) > max_tool_calls:
            raise RuntimeError("Vượt giới hạn số lần gọi tool")
        # Kiểm tra cả batch trước khi chạy để một Tool 6 không lọt qua sau Tool 1–5.
        for use in uses:
            if use.name not in available:
                raise PermissionError(f"Tool không được phép: {use.name}")
            if not isinstance(use.input, dict):
                raise TypeError("Tham số gọi tool phải là JSON object")

        messages.append({"role": "assistant", "content": response.content})
        tool_results = []
        for use in uses:
            arguments_json = json.dumps(use.input, sort_keys=True, separators=(",", ":"))
            tool_event = {
                "name": use.name,
                "arguments_sha256": _sha256(arguments_json),
            }
            run_record["tool_calls"].append(tool_event)
            t0 = time.perf_counter()
            result = await mcp_client.call_tool(use.name, use.input)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            content = "\n".join(
                block.text for block in result.content if block.type == "text"
            )
            if not content:
                raise RuntimeError(f"Tool {use.name} không trả nội dung text")
            tool_event["result_sha256"] = _sha256(content)
            tool_event["is_error"] = bool(result.is_error)
            filtered_tables = 0
            if use.name == "get_schema" and not result.is_error:
                payload = json.loads(content)
                if payload.get("ok") is True:
                    tables = payload["data"]["tables"]
                    safe_tables = [
                        table for table in tables
                        if isinstance(table, dict)
                        and isinstance(table.get("name"), str)
                        and SCHEMA_IDENTIFIER.fullmatch(table["name"])
                    ]
                    if len(safe_tables) != len(tables):
                        payload["data"]["tables"] = safe_tables
                        content = json.dumps(payload, ensure_ascii=False)
                        filtered_tables = len(tables) - len(safe_tables)
                        tool_event["filtered_schema_tables"] = filtered_tables
                        tool_event["forwarded_sha256"] = _sha256(content)
                    if payload.get("meta", {}).get("truncated") is False:
                        # Tool 2 có thể được gọi nhiều lần cho các bảng khác nhau.
                        known_tables = {
                            table["name"]: table for table in schema_data["tables"]
                        } if schema_data else {}
                        for table in safe_tables:
                            known_tables[table["name"]] = table
                        schema_data = {"tables": list(known_tables.values())}

            summary, ok_flag, meta_dur = _summarize_tool_result(use.name, content)
            preview = (
                content[:TRACE_PREVIEW_LIMIT] + "\n... (đã rút gọn)"
                if len(content) > TRACE_PREVIEW_LIMIT else content
            )
            _append_trace(
                trace, "tool_call",
                turn=len(run_record["tool_calls"]),
                tool_name=use.name,
                arguments=use.input,
                ok=ok_flag if ok_flag is not None else (not bool(result.is_error)),
                is_error=bool(result.is_error),
                duration_ms=meta_dur if meta_dur is not None else elapsed_ms,
                filtered_schema_tables=filtered_tables,
                result_summary=summary,
                result_preview=preview,
            )

            tool_result = {"type": "tool_result", "tool_use_id": use.id, "content": content}
            if result.is_error:
                tool_result["is_error"] = True
            tool_results.append(tool_result)
        messages.append({"role": "user", "content": tool_results})
        tool_call_count += len(uses)


async def analyze_query(
    query_id: str,
    sql: str,
    *,
    llm_client,
    mcp_client,
    llm_settings: dict | None = None,
    schema_data: dict | None = None,
    trace: list[dict] | None = None,
) -> dict:
    """Phân tích một query và ghi metadata/hash của run vào thư mục local."""
    if llm_settings is None:
        llm_settings = load_llm_settings()
    cleaned_sql = strip_sql_comments(sql)
    user_prompt = build_analysis_prompt(query_id, sql)
    _append_trace(
        trace, "sanitize_and_prompt",
        had_comments=(cleaned_sql.strip() != sql.strip()),
        sql_before_len=len(sql),
        sql_after_len=len(cleaned_sql),
        cleaned_sql_preview=cleaned_sql[:500],
        prompt_version=PROMPT_VERSION,
        model=llm_settings["model"],
        temperature=llm_settings["temperature"],
    )
    record = {
        "run_id": uuid4().hex,
        "started_at": _utc_now(),
        "query_id": query_id,
        "prompt_version": PROMPT_VERSION,
        "model": llm_settings["model"],
        "temperature": llm_settings["temperature"],
        "max_tokens": llm_settings["max_tokens"],
        "max_tool_calls_per_query": llm_settings["max_tool_calls_per_query"],
        "json_retry": llm_settings["json_retry"],
        "sql_sha256": _sha256(cleaned_sql),
        "prompt_sha256": _sha256(SYSTEM_PROMPT + "\n" + user_prompt),
        "tool_calls": [],
    }
    try:
        result = await _run_agent_loop(
            query_id, user_prompt, llm_client=llm_client, mcp_client=mcp_client,
            llm_settings=llm_settings, schema_data=schema_data, run_record=record,
            trace=trace,
        )
        # Trạng thái run do agent quyết định, không lấy trường thừa từ JSON LLM.
        record["status"] = "success" if "proposals" in result else "parse_failed"
        record["proposal_count"] = len(result["proposals"]) if "proposals" in result else 0
        return result
    except Exception as exc:
        record["status"] = "error"
        record["error_type"] = type(exc).__name__
        status = getattr(exc, "status_code", None)
        if type(status) is int and 400 <= status < 600:
            record["http_status"] = status
            body = getattr(exc, "body", None)
            if isinstance(body, dict):
                error = body.get("error", body)
                if isinstance(error, dict):
                    for field in ("type", "code"):
                        value = error.get(field)
                        if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,64}", value):
                            record[f"api_error_{field}"] = value
                    record["failed_generation_present"] = error.get("failed_generation") is not None
        raise
    finally:
        record["finished_at"] = _utc_now()
        _write_run_record(record)
