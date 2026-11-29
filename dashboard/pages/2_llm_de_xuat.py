"""
dashboard/pages/2_llm_de_xuat.py
--------------------------------

CHỨC NĂNG :
    TRANG 2 — Gửi query đang làm việc cho LLM (Groq qua MCP Tool 1–5, chỉ đọc) và xem
    đề xuất có cấu trúc: index và/hoặc viết lại SQL. Chưa chạy thử đề xuất ở trang này.

PHỤ TRÁCH  : Tình · Vũ    |    REVIEW: Tường

LƯU Ý:
    - Backend kiểm AST whitelist trước khi gọi API; LLM không thấy Tool 6.
    - Đề xuất viết lại SQL chỉ để xem/đo, không có đường tự áp dụng vào DB.
"""

import asyncio
import inspect
import json
import sys
from pathlib import Path

import streamlit as st

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dashboard.backend import generate_proposals_from_dashboard, initialize_backend
from dashboard.journey import (
    get_journey,
    record_llm_trace,
    record_proposals,
    select_query,
)
from dashboard.lab_jobs import lab_port_open
from dashboard.lab_session import lab_session

NEXT_PAGE = "pages/3_chay_thu_de_xuat.py"

st.title("2. LLM phân tích và đề xuất")

try:
    if "proposal_store" not in st.session_state:
        if lab_port_open(3309):
            with lab_session():
                st.session_state["proposal_store"] = initialize_backend()
        else:
            st.session_state["proposal_store"] = initialize_backend()
    store = st.session_state["proposal_store"]
    proposals = store.recent_proposals()
except Exception:  # noqa: BLE001 - không cho thao tác khi store/recovery lỗi
    st.error(
        "Không đọc được đề xuất hoặc khôi phục index thử. "
        "Nếu có trial pending, hãy đảm bảo lab 3309 (`mcp_validation_lab_db`) đang chạy rồi F5."
    )
    st.stop()

notice = st.session_state.pop("proposal_notice", None)
if notice:
    st.success(notice)

selected_query_id = st.session_state.pop("analysis_query_id", None)
selected_sql = st.session_state.pop("analysis_sql", None)
if selected_query_id is not None and selected_sql is not None:
    st.session_state["proposal_query_id"] = selected_query_id
    st.session_state["proposal_sql"] = selected_sql
else:
    active_journey = get_journey(st.session_state)
    if active_journey and not st.session_state.get("proposal_query_id"):
        st.session_state["proposal_query_id"] = active_journey["query_id"]
        st.session_state["proposal_sql"] = active_journey["sql"]

st.subheader("Gửi query cho LLM")
query_id_input = st.text_input("Mã query", key="proposal_query_id")
sql_input = st.text_area("SQL cần phân tích", height=140, key="proposal_sql")
st.caption("LLM có thể gọi EXPLAIN/benchmark ở chế độ đọc. "
           "SQL từ performance_schema có thể cần thay dấu ? bằng giá trị cụ thể.")
confirmed_generation = st.checkbox("Tôi xác nhận gửi SQL tới LLM")
if st.button("Phân tích và lưu đề xuất", disabled=not (
    query_id_input.strip() and sql_input.strip() and confirmed_generation
)):
    trace: list[dict] = []
    try:
        with st.spinner("LLM đang đọc schema và phân tích (khoảng 10–60 giây)..."):
            sig = inspect.signature(generate_proposals_from_dashboard)
            extra = {"trace": trace} if "trace" in sig.parameters else {}
            created = asyncio.run(generate_proposals_from_dashboard(
                store, query_id_input.strip(), sql_input, **extra,
            ))
    except Exception:  # noqa: BLE001 - không hiển thị SQL hoặc nội dung lỗi API
        if trace:
            select_query(st.session_state, query_id_input.strip(), sql_input, "manual")
            record_llm_trace(st.session_state, trace)
        st.error("Không tạo được đề xuất. Kiểm tra SQL, cấu hình LLM/MCP và log lần chạy.")
    else:
        select_query(st.session_state, query_id_input.strip(), sql_input, "manual")
        record_llm_trace(st.session_state, trace)
        if created:
            record_proposals(st.session_state, created)
            st.session_state["proposal_notice"] = f"Đã lưu {len(created)} đề xuất."
            st.rerun()
        else:
            st.info("LLM không đưa ra đề xuất cho query này.")


def _render_trace(trace: list[dict], query_id: str) -> None:
    st.divider()
    st.subheader("📜 Nhật ký luồng xử lý chi tiết (Trace từng bước)")
    st.caption(
        "Ghi lại toàn bộ quá trình từ kiểm tra AST, làm sạch SQL, các lượt AI gọi "
        "MCP Tool 1–5 (chỉ đọc), đến lúc Parser kiểm duyệt và lưu đề xuất."
    )
    for idx, event in enumerate(trace, start=1):
        step = event.get("step", "")
        if step == "ast_whitelist":
            with st.expander(f"Bước {idx} — 🛡️ Kiểm tra AST Whitelist: ✅ Đạt", expanded=False):
                st.write("**File xử lý:** `security/ast_whitelist.py` (`check()`)")
                st.write("**Kết quả:**", event.get("reason", "SELECT hợp lệ"))
        elif step == "sanitize_and_prompt":
            comment_note = "có cắt comment" if event.get("had_comments") else "không có comment"
            title = f"Bước {idx} — 🧹 Làm sạch SQL & dựng Prompt {event.get('prompt_version')} ({comment_note})"
            with st.expander(title, expanded=False):
                st.write(
                    f"**Độ dài SQL:** {event.get('sql_before_len')} → {event.get('sql_after_len')} ký tự "
                    f"| **Model:** `{event.get('model')}` | **Temperature:** `{event.get('temperature')}`"
                )
                st.caption("SQL sau khi chạy `strip_sql_comments()` (gắn nhãn `untrusted: true` trước khi gửi AI):")
                st.code(event.get("cleaned_sql_preview", ""), language="sql")
        elif step == "mcp_tools_ready":
            tools = event.get("allowed_tools", [])
            title = f"Bước {idx} — 🔌 Khởi chạy MCP Server (cấp {len(tools)} tool đọc, ẩn Tool 6)"
            with st.expander(title, expanded=False):
                st.write("**Danh sách tool AI được phép gọi:**", ", ".join(f"`{t}`" for t in tools))
                st.info("Tool 6 (`apply_optimization`) bị ẩn hoàn toàn khỏi danh sách tool của AI.")
        elif step == "tool_call":
            icon = "✅" if event.get("ok") else "❌"
            dur = event.get("duration_ms")
            dur_str = f" · {dur:.1f} ms" if isinstance(dur, (int, float)) else ""
            title = (
                f"Bước {idx} — 🔧 [Lượt {event.get('turn')}] AI gọi `{event.get('tool_name')}` "
                f"{icon}{dur_str} — {event.get('result_summary', '')}"
            )
            with st.expander(title, expanded=False):
                st.write("**Tham số AI gửi vào tool:**")
                st.json(event.get("arguments", {}))
                filtered = event.get("filtered_schema_tables") or 0
                if filtered > 0:
                    st.warning(f"Bộ lọc bảo mật đã loại bỏ {filtered} tên bảng bất thường trước khi gửi cho AI.")
                st.write("**Dữ liệu Tool trả về cho AI (đã làm sạch & rút gọn):**")
                preview = event.get("result_preview", "")
                try:
                    st.json(json.loads(preview))
                except (ValueError, TypeError):
                    st.code(preview, language="json")
        elif step == "llm_parse":
            status = event.get("status", "")
            icon = "✅" if status == "parsed" else ("🔄" if status == "retry" else "❌")
            title = f"Bước {idx} — 📋 AI phản hồi & Parser kiểm duyệt: {icon} {status}"
            with st.expander(title, expanded=(status == "parsed")):
                if event.get("diagnosis"):
                    st.write("**Chẩn đoán của AI:**", event["diagnosis"])
                if event.get("confidence"):
                    st.write("**Độ tin cậy:**", f"`{event['confidence']}`")
                if event.get("proposal_count") is not None:
                    st.write("**Số đề xuất qua kiểm duyệt JSON Schema + AST:**", event["proposal_count"])
                if event.get("error"):
                    st.warning(f"Lý do retry/lỗi (lần {event.get('retry_count', 0)}): {event['error']}")
        elif step == "saved_proposals":
            title = f"Bước {idx} — 💾 Lưu {event.get('count', 0)} đề xuất vào SQLite"
            with st.expander(title, expanded=False):
                st.json(event.get("proposals", []))

    st.download_button(
        "⬇️ Tải nhật ký xử lý (JSON)",
        data=json.dumps(trace, indent=2, ensure_ascii=False),
        file_name=f"trace_{query_id}.json",
        mime="application/json",
    )

st.divider()
st.subheader("Đề xuất của LLM cho query đang làm việc")
journey = get_journey(st.session_state)
trace_data = journey.get("llm_trace", []) if journey else []
if not journey or not journey["proposal_ids"]:
    st.info("Chưa có đề xuất cho query đang làm việc. Hãy gửi query cho LLM ở trên.")
    if trace_data:
        _render_trace(trace_data, journey["query_id"])
    st.stop()

wanted = set(journey["proposal_ids"])
current = [item for item in proposals if item["proposal_id"] in wanted]
st.write("**Query:**", journey["query_id"])
if not current:
    st.info("Không tìm thấy đề xuất trong store hiện tại.")
    if trace_data:
        _render_trace(trace_data, journey["query_id"])
    st.stop()

for number, item in enumerate(reversed(current), start=1):
    proposal = item["proposal"]
    if proposal.get("type") == "index":
        columns = ", ".join(c.get("name", "?") for c in proposal.get("columns", []))
        st.markdown(f"**Đề xuất {number} — Tạo index** `{proposal.get('table')}` "
                    f"(`{columns}`) tên `{proposal.get('index_name')}`")
    else:
        st.markdown(f"**Đề xuất {number} — Viết lại SQL** (chỉ để xem và đo, không tự áp dụng)")
        if proposal.get("rewritten_sql"):
            st.code(proposal["rewritten_sql"], language="sql")
    if proposal.get("rationale"):
        st.caption(f"Lý do LLM nêu: {proposal['rationale']}")

st.info("Các đề xuất này CHƯA được chạy thử. Sang trang 3 để đo thật trước/sau trên lab.")
if st.button("Tiếp theo: chạy thử đề xuất →", key="goto_trial"):
    st.switch_page(NEXT_PAGE)

if trace_data:
    _render_trace(trace_data, journey["query_id"])
