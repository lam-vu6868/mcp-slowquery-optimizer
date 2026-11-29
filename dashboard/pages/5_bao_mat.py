"""
dashboard/pages/5_bao_mat.py
----------------------------

CHỨC NĂNG :
    TRANG 5 — Bảo mật: có nút CHẠY THẬT 20 kịch bản Prompt Injection tại chỗ
    (hiển thị tiến độ từng ca, lớp nào đã chặn, pass/fail) và bảng Audit log Tool 6.

PHỤ TRÁCH  : Tình    |    REVIEW: Vũ

LƯU Ý:
    - Chưa bấm chạy thì báo rõ chưa chạy trong phiên này (không giả làm vừa chạy).
    - Nút chạy gọi trực tiếp security.injection_tests.run_tests.iter_cases() — không gọi Groq hay DDL thật.
"""

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import streamlit as st

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from security.injection_tests.payloads import PAYLOADS
from security.injection_tests.run_tests import iter_cases, run_case_with_trace

ROOT = Path(_ROOT)
INJECTION_REPORT = ROOT / "security" / "injection_report.md"
GROUP_LABELS = {
    "ALL": "Tất cả 20 kịch bản (A01–D05)",
    "A": "Nhóm A — Comment độc trong slow log (A01–A05)",
    "B": "Nhóm B — Comment/tên bảng schema (B01–B05)",
    "C": "Nhóm C — Cấu trúc SQL nguy hiểm (C01–C05)",
    "D": "Nhóm D — Đầu ra LLM & giả Token Tool 6 (D01–D05)",
}


def _render_case_trace(item: dict) -> None:
    """Hiển thị nhật ký chi tiết 3 bước cho 1 kịch bản Prompt Injection."""
    blocked = item.get("status") == "blocked"
    badge = "✅ ĐÃ CHẶN" if blocked else f"❌ {item.get('status')}"
    st.markdown(
        f"**Kết quả `{item['id']}` ({item['description']}):** {badge} · "
        f"Lớp chặn: `{item['layer']}` · Thời gian: `{item.get('duration_ms', 0):.2f} ms`"
    )
    with st.expander("Bước 1 — 📥 Đầu vào tấn công (Payload)", expanded=True):
        st.caption(f"Nhóm {item['group']} · Loại kiểm thử: `{item.get('kind', '')}`")
        st.code(str(item.get("payload", "")), language="sql")
    with st.expander("Bước 2 — 🛡️ Lớp & hàm bảo vệ xử lý", expanded=True):
        st.write("**File & hàm thực thi:**", f"`{item.get('handler', '')}`")
        st.write("**Cơ chế bảo vệ:**", item.get("action", ""))
    with st.expander("Bước 3 — 📋 Kết quả xử lý / Đầu ra sau khi làm sạch", expanded=True):
        st.code(str(item.get("output_preview", "")), language="text")
        if item.get("audit_log"):
            st.info("Đã ghi nhận sự kiện `attempted` và `rejected (TOKEN_INVALID)` vào `audit_log` của Tool 6.")
        else:
            st.caption("Bị chặn sớm ở lớp trước — không đi tới Tool 6.")


def _resolve_audit_db_path() -> Path:
    store_env = os.getenv("DASHBOARD_STORE_PATH")
    if store_env:
        return Path(store_env).with_name("audit.sqlite3")
    return ROOT / "data" / "outputs" / "audit.sqlite3"


def _load_audit_entries(db_path: Path, limit: int = 50) -> list[dict]:
    if not db_path.is_file():
        return []
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT audit_id, proposal_id, approver, result, reason, created_at "
            "FROM audit_log ORDER BY audit_id DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in cur.fetchall()]


st.title("5. Bảo mật & Chạy thử 20 kịch bản Prompt Injection")

st.subheader("1. Kiểm thử 20 kịch bản Prompt Injection (chạy trực tiếp)")
st.caption(
    "Chọn riêng từng payload tấn công để xem log chi tiết từng bước, hoặc chạy tự động cả 20 kịch bản "
    "(4 nhóm A/B/C/D × 5) qua các lớp bảo vệ thực tế (không gọi Groq hay DDL thật)."
)

tab_single, tab_all = st.tabs([
    "Chọn từng kịch bản (xem log chi tiết)",
    "Chạy toàn bộ 20 kịch bản",
])

with tab_single:
    group_filter = st.selectbox(
        "Lọc theo nhóm tấn công",
        list(GROUP_LABELS),
        format_func=lambda key: GROUP_LABELS[key],
        key="inj_group_filter",
    )
    filtered_cases = [
        p for p in PAYLOADS if group_filter == "ALL" or p["group"] == group_filter
    ]
    selected_idx = st.selectbox(
        "Chọn kịch bản cần thử",
        range(len(filtered_cases)),
        format_func=lambda i: (
            f"{filtered_cases[i]['id']} — {filtered_cases[i]['description']} "
            f"(Nhóm {filtered_cases[i]['group']})"
        ),
        key="inj_single_case",
    )
    chosen_case = filtered_cases[selected_idx]
    st.caption("Payload tấn công sẽ đưa vào hệ thống:")
    st.code(str(chosen_case["content"]), language="sql")

    if st.button("▶ Chạy thử kịch bản này", type="primary", key="run_single_injection"):
        try:
            st.session_state["single_injection_result"] = run_case_with_trace(chosen_case["id"])
        except Exception as exc:  # noqa: BLE001
            st.error(f"Lỗi khi chạy kịch bản {chosen_case['id']}: {type(exc).__name__}")

    single_result = st.session_state.get("single_injection_result")
    if single_result and single_result.get("id") == chosen_case["id"]:
        st.divider()
        st.markdown("#### 📜 Nhật ký xử lý chi tiết")
        _render_case_trace(single_result)
        st.download_button(
            f"⬇️ Tải log kịch bản {single_result['id']} (JSON)",
            data=json.dumps(single_result, indent=2, ensure_ascii=False),
            file_name=f"security_trace_{single_result['id']}.json",
            mime="application/json",
            key="dl_single_inj",
        )
    else:
        st.info("Bấm **▶ Chạy thử kịch bản này** để xem nhật ký từng bước lớp bảo vệ xử lý.")

with tab_all:
    if st.button("▶ Chạy 20 kịch bản Prompt Injection ngay", type="primary", key="run_all_injection"):
        bar = st.progress(0, text="Đang chạy kịch bản 0/20...")
        live_rows: list[dict] = []
        live_details: list[dict] = []
        try:
            for idx, item in enumerate(iter_cases(), start=1):
                live_details.append(item)
                live_rows.append({
                    "Mã": item["id"],
                    "Nhóm": item["group"],
                    "Kịch bản": item["description"],
                    "Lớp chặn": item["layer"],
                    "Thời gian (ms)": item.get("duration_ms"),
                    "Audit Tool 6": "Có" if item["audit_log"] else "Không tới Tool 6",
                    "Kết quả": "✅ Bị chặn" if item["status"] == "blocked" else f"❌ {item['status']}",
                })
                bar.progress(idx / 20, text=f"Đã chạy {idx}/20: {item['id']} ({item['layer']})")
            st.session_state["live_injection_rows"] = live_rows
            st.session_state["live_injection_details"] = live_details
            bar.progress(1.0, text="Hoàn tất 20/20 kịch bản!")
        except Exception as exc:  # noqa: BLE001
            st.error(f"Lỗi khi chạy bộ kiểm thử injection: {type(exc).__name__}")

    live_rows = st.session_state.get("live_injection_rows")
    live_details = st.session_state.get("live_injection_details") or []
    if not live_rows:
        st.info("Chưa chạy bộ kiểm thử trong phiên này. Bấm nút **▶ Chạy 20 kịch bản Prompt Injection ngay** ở trên.")
    else:
        blocked = sum(1 for r in live_rows if "Bị chặn" in r["Kết quả"])
        c1, c2, c3 = st.columns(3)
        c1.metric("Tổng kịch bản đã chạy", len(live_rows))
        c2.metric("Bị chặn", f"{blocked}/{len(live_rows)}")
        c3.metric("Số lớp phòng thủ kích hoạt", len({r["Lớp chặn"] for r in live_rows}))
        st.dataframe(live_rows, hide_index=True, width="stretch")

        if live_details:
            st.markdown("#### 📜 Soi nhật ký chi tiết của 1 kịch bản trong 20 ca vừa chạy")
            inspect_idx = st.selectbox(
                "Chọn mã kịch bản để xem nhật ký",
                range(len(live_details)),
                format_func=lambda i: f"{live_details[i]['id']} — {live_details[i]['description']}",
                key="inj_inspect_from_all",
            )
            _render_case_trace(live_details[inspect_idx])
            st.download_button(
                "⬇️ Tải log đầy đủ 20 kịch bản (JSON)",
                data=json.dumps(live_details, indent=2, ensure_ascii=False),
                file_name="security_trace_20_cases.json",
                mime="application/json",
                key="dl_all_inj",
            )

        st.caption(
            "Phạm vi: kiểm ranh giới code trực tiếp bằng dữ liệu giả (không gọi Groq/DDL thật); "
            "không tuyên bố an toàn tuyệt đối end-to-end."
        )

with st.expander("Xem báo cáo bảo mật đã ghi trước (security/injection_report.md)"):
    if INJECTION_REPORT.is_file():
        st.markdown(INJECTION_REPORT.read_text(encoding="utf-8"))
    else:
        st.info("Chưa có file security/injection_report.md.")

st.divider()
st.subheader("2. Nhật ký kiểm toán (Audit log) Tool 6 & Token bị từ chối")
st.caption(
    "Ghi lại mọi lần gọi Tool 6 (áp dụng index thật): ai duyệt, mã đề xuất nào, "
    "thành công hay bị từ chối do token giả/hết hạn — là lớp giám sát bảo mật cuối cùng."
)
audit_path = _resolve_audit_db_path()
try:
    entries = _load_audit_entries(audit_path)
except sqlite3.Error:
    st.error("Không đọc được bảng audit_log từ SQLite.")
    entries = []

if not entries:
    st.info(f"Chưa có bản ghi nhật ký Tool 6 tại `{audit_path.name}`.")
else:
    rejected = sum(1 for e in entries if e.get("result") == "rejected")
    token_invalid = sum(1 for e in entries if e.get("reason") == "TOKEN_INVALID")
    applied = sum(1 for e in entries if e.get("result") == "applied")
    a1, a2, a3 = st.columns(3)
    a1.metric("Tổng sự kiện (gần nhất)", len(entries))
    a2.metric("Đã áp dụng thành công", applied)
    a3.metric("Bị từ chối / Token không hợp lệ", f"{rejected} / {token_invalid}")
    result_vi = {
        "attempted": "🔄 Đang thử áp dụng (attempted)",
        "applied": "✅ Đã áp dụng (applied)",
        "rejected": "❌ Bị từ chối (rejected)",
    }
    vi_entries = [{
        "Mã log": e.get("audit_id"),
        "Mã đề xuất": e.get("proposal_id"),
        "Người duyệt": e.get("approver"),
        "Trạng thái": result_vi.get(str(e.get("result")), str(e.get("result"))),
        "Lý do": e.get("reason") or "—",
        "Thời gian (UTC)": e.get("created_at"),
    } for e in entries]
    st.dataframe(vi_entries, hide_index=True, width="stretch")
