"""
dashboard/pages/6_duyet_va_ap_dung.py
-------------------------------------

CHỨC NĂNG :
    TRANG 6 — Duyệt & áp dụng (Human-in-the-loop): chạy Validation chính thức
    (INVISIBLE INDEX trên lab 3309 + đo chi phí ghi trên write lab 3308), xem trade-off,
    sau đó bấm Approve (sinh approval token 1 lần gọi Tool 6) hoặc Reject (xóa index thử).

PHỤ TRÁCH  : Tình    |    REVIEW: Vũ + Hải

LƯU Ý:
    - Đề xuất 'rewrite' chỉ hiển thị, KHÔNG có nút Apply.
    - Chỉ cho Approve khi validation_report.status == 'passed' và còn hạn 24h.
    - Ô "Thư mục CSV cho write lab" điền sẵn D:\\labt2\\data trong mục Nâng cao.
"""

import asyncio
import json
import math
import sys
import time
from pathlib import Path

import streamlit as st

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dashboard.backend import (
    apply_from_dashboard,
    delete_proposal_from_dashboard,
    initialize_backend,
    quick_apply_from_trial,
    reject_from_dashboard,
    validate_from_dashboard,
)
from dashboard.journey import get_journey, improvement_pct, job_id_for
from dashboard.lab_jobs import job_status, lab_port_open
from dashboard.lab_session import lab_session
from mcp_server.store.proposals import DELETABLE_TRIAL_STATES
from mcp_server.tools.apply import ForeignKeyIndexRisk
from mcp_server.validation.rollback import recover_interrupted_trials

DEFAULT_CSV_DIR = r"D:\labt2\data"
FAILURE_REASON_VI = {
    "foreign_key_support_risk": (
        "🛡️ Bị chặn trước khi tạo DDL để bảo vệ Khóa ngoại (foreign_key_support_risk): "
        "cột đầu tiên của index trùng cột Khóa ngoại (MySQL có thể tự bỏ index hỗ trợ FK "
        "hoặc khóa không cho xóa lúc Rollback). Đề xuất này vẫn dùng được nếu DBA tạo thủ công có kiểm soát."
    ),
    "p95_below_threshold": (
        "❌ Mức giảm P95 chưa đạt ngưỡng tối thiểu 20% so với SQL gốc; index thử đã tự động rollback."
    ),
    "result_changed": (
        "❌ Kết quả truy vấn bị lệch SHA-256 hash hoặc số dòng so với SQL gốc; index thử đã tự động rollback."
    ),
    "timeout": "⚠️ Truy vấn vượt thời gian tối đa khi đo trên lab; index thử đã được dọn.",
    "measurement_error": "⚠️ Gặp lỗi trong quá trình đo P50/P95 trên lab; chưa đủ dữ liệu kết luận.",
    "measurement_incomplete": "⚠️ Chưa đủ số lượt đo hợp lệ (3 warm-up + 20 lượt) để kết luận.",
    "write_overhead_missing": "⚠️ Thiếu số liệu đo chi phí ghi trên Write Lab 3308.",
    "index_size_unknown": "⚠️ Chưa đo được dung lượng index thử để đánh giá trade-off.",
    "cleanup_failed": "⚠️ Dọn index thử gặp lỗi; cần kiểm tra trạng thái lab 3309.",
    "recovery_failed": "⚠️ Khôi phục trạng thái khóa ngoại/index gặp lỗi; hệ thống tạm khóa thao tác mới.",
}


def _render_validation_log(report: dict, saved_item: dict) -> None:
    """Hiển thị nhật ký kiểm định Validation chi tiết theo từng bước để dễ giải thích."""
    st.subheader("📜 Nhật ký Validation chi tiết (Log từng bước)")
    status = report.get("status", "chưa rõ")
    reason = report.get("failure_reason")
    db_id = report.get("db_identity") or {}
    before = report.get("before") or {}
    after = report.get("after") or {}
    write = report.get("write_overhead") or {}

    with st.expander("Bước 1 — 🔌 Môi trường & Danh tính DB kiểm định", expanded=False):
        if db_id:
            st.write(
                f"**Endpoint:** `{db_id.get('host', '?')}:{db_id.get('port', '?')}` · "
                f"**Schema:** `{db_id.get('schema', '?')}` · "
                f"**Server UUID:** `{db_id.get('server_uuid', '?')}`"
            )
            st.caption("Validation chạy tách biệt trên lab, gắn chặt server_uuid để Tool 6 đối chiếu khi Approve.")
        else:
            st.caption("Chưa ghi nhận danh tính DB (dừng sớm trước bước đo hoặc bản ghi cũ).")

    with st.expander("Bước 2 — 🛡️ Kiểm tra an toàn & Khóa ngoại (FK guard)", expanded=bool(reason)):
        if reason:
            st.warning(FAILURE_REASON_VI.get(reason, f"Lý do dừng/chặn: `{reason}`"))
        else:
            st.success("Đạt kiểm tra an toàn: tên bảng/cột hợp lệ, không đụng cột Khóa ngoại.")

    with st.expander("Bước 3 — ⏱️ Đo đọc (3 warm-up + 20 lượt) & SHA-256 hash", expanded=bool(before and after)):
        if before and after:
            p95_b, p95_a = before.get("p95_ms"), after.get("p95_ms")
            gain = (
                round((p95_b - p95_a) / p95_b * 100.0, 2)
                if isinstance(p95_b, (int, float)) and isinstance(p95_a, (int, float)) and p95_b > 0
                else None
            )
            st.write(
                f"**P50:** `{before.get('p50_ms')}` → `{after.get('p50_ms')}` ms · "
                f"**P95:** `{p95_b}` → `{p95_a}` ms"
                + (f" (**giảm {gain:+.2f}%**)" if gain is not None else "")
            )
            st.write(
                f"**EXPLAIN cost:** `{before.get('query_cost')}` → `{after.get('query_cost')}` · "
                f"**Số dòng quét:** `{before.get('rows_examined')}` → `{after.get('rows_examined')}`"
            )
            st.write(
                f"**Số lượt hợp lệ:** `{before.get('measured_runs', '?')}` / `{after.get('measured_runs', '?')}` · "
                f"**Timeout:** `{before.get('timeouts', 0)}` / `{after.get('timeouts', 0)}`"
            )
            st.write(
                "**Tương đương kết quả (SHA-256):** "
                + ("✅ Khớp 100%" if report.get("result_equivalent") is True else "❌ Không khớp / chưa đo")
            )
            if before.get("result_hash") or after.get("result_hash"):
                st.code(
                    f"before: {before.get('result_hash')}\nafter : {after.get('result_hash')}",
                    language="text",
                )
        else:
            st.caption("Không có số đo đọc (dừng trước bước benchmark 20 lượt).")

    with st.expander("Bước 4 — ✍️ Đo chi phí ghi (Write Lab 3308) & Dung lượng", expanded=bool(write)):
        if write:
            size_b = write.get("index_size_bytes")
            size_str = f"{size_b / 1048576:.2f} MiB ({size_b:,} bytes)" if isinstance(size_b, (int, float)) else "chưa có"
            st.write(
                f"**Dung lượng index:** `{size_str}` (nguồn: `{write.get('index_size_source', '?')}`)"
            )
            if write.get("sample_rows") is not None:
                st.write(
                    f"**Mẫu INSERT (CSV):** `{write.get('sample_rows'):,}` dòng "
                    f"(preload `{write.get('preload_rows', 0):,}` dòng)"
                )
            if write.get("before_rows_per_second") is not None:
                st.write(
                    f"**Tốc độ ghi:** `{write.get('before_rows_per_second'):,.1f}` → "
                    f"`{write.get('after_rows_per_second', 0):,.1f}` dòng/giây "
                    f"(`{write.get('insert_throughput_change_pct', 0):+.2f}%`)"
                )
        else:
            st.caption("Chưa chạy bước đo chi phí ghi trên Write Lab 3308.")

    with st.expander("Bước 5 — ✅ Kết luận mở khóa duyệt (Human-in-the-loop)", expanded=False):
        st.write(
            f"**Trạng thái Validation:** `{status}` · "
            f"**Trạng thái trial:** `{saved_item.get('trial_state')}` · "
            f"**Bằng chứng đầy đủ:** `{'có' if report.get('evidence_complete') is True else 'chưa'}`"
        )
        if status == "passed" and saved_item.get("trial_state") == "passed":
            st.success("Đủ điều kiện mở khóa nút Approve (cấp Approval Token 1 lần gọi Tool 6) hoặc Reject.")
        elif saved_item.get("trial_state") == "applied":
            st.info("Đề xuất đã được Approve và áp dụng thật qua Tool 6 (xem Audit log ở Trang 5).")
        else:
            st.caption("Không mở nút Approve để đảm bảo an toàn cho DB.")

    st.download_button(
        f"⬇️ Tải Validation Report ({saved_item['proposal_id'][:10]}.json)",
        data=json.dumps(report, indent=2, ensure_ascii=False),
        file_name=f"validation_report_{saved_item['query_id']}_{saved_item['proposal_id'][:10]}.json",
        mime="application/json",
        key=f"dl_val_report_{saved_item['proposal_id']}",
    )

def _latest_page3_passed_result() -> dict | None:
    """Lấy kết quả vừa chạy thử đạt ở Trang 3 cho query đang làm việc (nếu có)."""
    job_id = job_id_for(st.session_state, "llm")
    if not job_id:
        return None
    status = job_status(job_id)
    if status.get("state") != "done":
        return None
    result = status.get("result")
    if isinstance(result, dict) and result.get("status") == "passed":
        return result
    return None


def _render_quick_apply_log(log: dict) -> None:
    """Hiển thị kết quả & nhật ký 4 bước sau khi Duyệt nhanh + đo Trade-off ghi thành công."""
    before = log.get("read_before") or {}
    after = log.get("read_after") or {}
    write = log.get("write_overhead") or {}
    gain = improvement_pct(before.get("p95_ms"), after.get("p95_ms"))
    size_b = write.get("index_size_bytes")
    throughput = write.get("insert_throughput_change_pct")

    st.success(f"✅ Đã áp dụng thành công `{log['table']}.{log['index_name']}` trên lab 3309 và ghi Audit log!")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Đọc (Trang 3)", f"{gain:+.2f}%" if gain is not None else "đạt")
    m2.metric("Thông lượng INSERT", f"{throughput:+.2f}%" if isinstance(throughput, (int, float)) else "—")
    m3.metric("Dung lượng index", f"{size_b / 1048576:.2f} MiB" if isinstance(size_b, (int, float)) else "—")
    m4.metric("Audit Tool 6", "Đã ghi (applied)")

    st.subheader("📜 Nhật ký Duyệt & Áp dụng nhanh (Trade-off Đọc/Ghi)")
    with st.expander("Bước 1 — ⏱️ Kết quả đo đọc từ Trang 3 & SHA-256 hash", expanded=True):
        st.write(
            f"**Chế độ Trang 3:** `{log.get('mode')}` · "
            f"**P95 trước → sau:** `{before.get('p95_ms')}` → `{after.get('p95_ms')}` ms "
            f"(**giảm {gain:+.2f}%**)" if gain is not None else ""
        )
        st.code(
            f"before: {before.get('result_hash')}\nafter : {after.get('result_hash')}",
            language="text",
        )
    with st.expander("Bước 2 — ✍️ Đo chi phí ghi (Write Lab 3308) & Dung lượng", expanded=True):
        if isinstance(size_b, (int, float)):
            st.write(f"**Dung lượng index:** `{size_b / 1048576:.2f} MiB` ({size_b:,} bytes · nguồn `{write.get('index_size_source', '?')}`)")
        if write.get("sample_rows") is not None:
            st.write(f"**Mẫu INSERT CSV:** `{write['sample_rows']:,}` dòng (preload `{write.get('preload_rows', 0):,}` dòng)")
        if write.get("before_rows_per_second") is not None:
            st.write(
                f"**Tốc độ ghi:** `{write['before_rows_per_second']:,.1f}` → "
                f"`{write.get('after_rows_per_second', 0):,.1f}` dòng/giây (`{throughput:+.2f}%`)"
            )
    with st.expander("Bước 3 — 🔐 Approval Token 1 lần & Áp dụng trên Lab 3309", expanded=True):
        db_id = log.get("db_identity") or {}
        st.write(
            f"**DB đích:** `{db_id.get('host')}:{db_id.get('port')}/{db_id.get('schema')}` "
            f"(`server_uuid={db_id.get('server_uuid')}`)"
        )
        st.write(f"**Người duyệt:** `{log.get('approver')}` · **Token HMAC 1 lần:** đã cấp & tiêu thụ")
        st.code(log.get("visible_ddl", ""), language="sql")
    with st.expander("Bước 4 — 📋 Nhật ký kiểm toán (Audit log)", expanded=False):
        st.write(f"Đã ghi `attempted` + `applied` cho `{log['proposal_id']}` (xem bảng tiếng Việt ở Trang 5).")

    st.download_button(
        f"⬇️ Tải log Duyệt nhanh ({log['query_id']}.json)",
        data=json.dumps(log, indent=2, ensure_ascii=False),
        file_name=f"quick_apply_{log['query_id']}_{log['proposal_id'][:10]}.json",
        mime="application/json",
        key=f"dl_quick_apply_{log['proposal_id']}",
    )


def _render_quick_apply_tab(store_obj, all_proposals: list[dict], journey_obj: dict, trial_result: dict) -> None:
    st.subheader("⚡ Duyệt & Áp dụng nhanh từ kết quả Trang 3")
    before = trial_result.get("before") or {}
    after = trial_result.get("after") or {}
    gain = improvement_pct(before.get("p95_ms"), after.get("p95_ms"))
    st.info(
        f"**{journey_obj['query_id']}** đã chạy thử **ĐẠT** ở Trang 3: "
        f"`{before.get('p95_ms')} → {after.get('p95_ms')} ms` "
        f"(**giảm {gain:+.2f}%**), **SHA-256 hash khớp 100%**. "
        "Không cần đo lại 20 lượt — hệ thống sẽ đo nhanh **Trade-off ghi (Write Lab 3308)** + **dung lượng MiB** (~10 giây) rồi cấp Approval Token 1 lần áp dụng lên lab `3309`."
    )

    session_ids = set(journey_obj.get("proposal_ids", []))
    usage = trial_result.get("index_usage") or {}
    index_items = [
        item for item in all_proposals
        if item["proposal_id"] in session_ids and item["proposal"].get("type") == "index"
    ]
    rewrite_items = [
        item for item in all_proposals
        if item["proposal_id"] in session_ids and item["proposal"].get("type") == "rewrite"
    ]
    if rewrite_items:
        st.markdown("**Đề xuất viết lại SQL (Rewrite — chỉ hiển thị cho dev sửa code, không tự áp dụng vào DB):**")
        for rw in rewrite_items:
            sql_rw = rw["proposal"].get("rewritten_sql") or ""
            if sql_rw:
                st.code(sql_rw, language="sql")
            if rw["proposal"].get("rationale"):
                st.caption(f"Lý do: {rw['proposal']['rationale']}")

    if not index_items:
        st.warning("Query này không có đề xuất index (chỉ có Rewrite SQL ở trên — không áp dụng vào DB).")
        return

    # Ưu tiên đưa index được MySQL dùng (✅ Có) lên đầu danh sách.
    index_items.sort(key=lambda it: not bool(usage.get(it["proposal"]["index_name"], False)))
    quick_by_id = {it["proposal_id"]: it for it in index_items}

    def _quick_label(pid: str) -> str:
        it = quick_by_id[pid]
        idx_name = it["proposal"]["index_name"]
        used = usage.get(idx_name)
        tag = "✅ MySQL có dùng" if used is True else ("❌ MySQL không dùng" if used is False else "—")
        return f"{it['proposal']['table']}.{idx_name} · {tag} · [{it['trial_state']}]"

    chosen_pid = st.selectbox("Chọn index muốn duyệt áp dụng", list(quick_by_id), format_func=_quick_label, key="quick_pid")
    chosen = quick_by_id[chosen_pid]
    if usage.get(chosen["proposal"]["index_name"]) is False:
        st.warning("MySQL không dùng index này ở Trang 3 (có thể là index thừa). Nên ưu tiên index có dấu ✅.")

    labs_ok = lab_port_open(3309) and lab_port_open(3308)
    if not labs_ok:
        st.error("Cần bật cả lab 3309 và write lab 3308: `docker start mcp_validation_lab_db mcp_write_lab_db`.")
    with st.expander("Nâng cao (Thư mục CSV cho Write Lab 3308)", expanded=False):
        q_csv = st.text_input("Thư mục CSV", value=DEFAULT_CSV_DIR, key=f"quick_csv_{chosen_pid}")

    q_confirm = st.checkbox(
        "Tôi xác nhận đo chi phí ghi (3308) và áp dụng index thật trên lab 3309 (cấp Approval Token 1 lần)",
        key=f"quick_confirm_{chosen_pid}",
    )
    if st.button("⚡ Đo Trade-off ghi (3308) & Approve áp dụng ngay", type="primary",
                 disabled=not (labs_ok and q_confirm and q_csv.strip()), key=f"quick_btn_{chosen_pid}"):
        with st.spinner("Đang đo Trade-off INSERT trên Write Lab 3308, tạo index & bật VISIBLE trên 3309 (~10–20 giây)..."):
            try:
                with lab_session():
                    applied_log = quick_apply_from_trial(
                        store_obj, chosen_pid, trial_result=trial_result, write_csv_dir=Path(q_csv),
                    )
            except ForeignKeyIndexRisk:
                st.warning(FAILURE_REASON_VI["foreign_key_support_risk"])
            except Exception as exc:  # noqa: BLE001
                st.error(f"Không áp dụng nhanh được: {exc}")
            else:
                st.session_state["quick_apply_log"] = applied_log

    prev_log = st.session_state.get("quick_apply_log")
    if prev_log and prev_log.get("query_id") == journey_obj["query_id"]:
        st.divider()
        _render_quick_apply_log(prev_log)


st.title("6. Duyệt & áp dụng (Human-in-the-loop)")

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
        "Nếu có trial pending/hết hạn, hãy đảm bảo lab 3309 (`mcp_validation_lab_db`) đang chạy rồi F5."
    )
    st.stop()

notice = st.session_state.pop("proposal_notice", None)
if notice:
    st.success(notice)

if not proposals:
    st.info("Chưa có đề xuất trong store cục bộ. Hãy tạo đề xuất ở bước 2 (LLM đề xuất).")
    st.stop()

def _format_proposal_label(item: dict) -> str:
    prop = item["proposal"]
    state = item["trial_state"]
    short_id = item["proposal_id"][:10]
    if prop.get("type") == "index":
        return f"{item['query_id']} · [{state}] index {prop['table']}.{prop['index_name']} ({short_id})"
    return f"{item['query_id']} · [{state}] rewrite SQL ({short_id})"


journey = get_journey(st.session_state)
page3_passed = _latest_page3_passed_result() if journey else None


def _render_delete_section(store_obj, item: dict) -> None:
    """Cho phép xóa đề xuất cũ/dư không còn index thử trên DB khỏi danh sách."""
    st.divider()
    state = item["trial_state"]
    pid = item["proposal_id"]
    if state in DELETABLE_TRIAL_STATES:
        if st.button("🗑️ Xóa đề xuất này khỏi danh sách", key=f"delete_{pid}"):
            try:
                delete_proposal_from_dashboard(store_obj, pid)
            except Exception:  # noqa: BLE001
                st.error("Không xóa được đề xuất. Kiểm tra trạng thái hiện tại.")
            else:
                st.session_state["proposal_notice"] = "Đã xóa đề xuất khỏi danh sách."
                st.rerun()
    elif state in ("pending", "passed"):
        st.caption("Đề xuất đang có index thử trên DB — hãy bấm **Reject** để dọn index trước khi xóa.")
    elif state == "applied":
        st.caption("Đề xuất đã áp dụng được giữ lại trong lịch sử để đối chiếu với Audit log.")


def _render_official_section() -> None:
    session_ids = set(journey.get("proposal_ids", [])) if journey else set()
    filtered_proposals = proposals
    if session_ids:
        only_current = st.checkbox(
            f"Chỉ hiện đề xuất vừa tạo của phiên hiện tại ({journey['query_id']})",
            value=True,
            key="filter_current_journey_proposals",
        )
        if only_current:
            scoped = [item for item in proposals if item["proposal_id"] in session_ids]
            if scoped:
                filtered_proposals = scoped

    by_id = {item["proposal_id"]: item for item in filtered_proposals}
    proposal_id = st.selectbox(
        f"Chọn đề xuất ({len(filtered_proposals)} mục)", list(by_id),
        format_func=lambda value: _format_proposal_label(by_id[value]),
    )
    saved = by_id[proposal_id]
    proposal = saved["proposal"]
    report = saved.get("report") or {}

    st.write("Trạng thái trial:", saved["trial_state"])
    st.write("Loại đề xuất:", proposal["type"])
    if proposal["type"] == "index":
        st.write("Index:", f"{proposal['table']}.{proposal['index_name']}")
    st.write("Validation:", report.get("status", "chưa chạy"))
    st.code(saved["original_sql"], language="sql")

    if report:
        st.subheader("Số liệu Validation")
        before = report.get("before") or {}
        after = report.get("after") or {}
        write = report.get("write_overhead") or {}
        p95_before = before.get("p95_ms")
        p95_after = after.get("p95_ms")
        if all(type(value) in (int, float) and math.isfinite(value)
               for value in (p95_before, p95_after)):
            before_col, after_col = st.columns(2)
            before_col.metric("P95 trước", f"{p95_before:.2f} ms")
            after_col.metric("P95 sau", f"{p95_after:.2f} ms")
        throughput = write.get("insert_throughput_change_pct")
        size_bytes = write.get("index_size_bytes")
        if type(throughput) in (int, float) and math.isfinite(throughput):
            st.metric("Thay đổi thông lượng INSERT", f"{throughput:+.2f}%")
        if type(size_bytes) in (int, float) and math.isfinite(size_bytes):
            st.metric("Dung lượng index thử (ước tính)", f"{size_bytes / 1048576:.2f} MiB")
        sample_rows = write.get("sample_rows")
        if type(sample_rows) is int:
            st.caption(f"Mẫu INSERT: {sample_rows:,} dòng trên write lab; report này chưa gồm UPDATE hoặc tải đồng thời.")
        if type(report.get("result_equivalent")) is bool:
            st.text("Kết quả tương đương: " + ("có" if report["result_equivalent"] else "không"))
        st.text("Bằng chứng đầy đủ: " + ("có" if report.get("evidence_complete") is True else "chưa"))
        reason_code = report.get("failure_reason")
        if reason_code:
            st.warning(FAILURE_REASON_VI.get(reason_code, f"Lý do kết luận: `{reason_code}`"))
        _render_validation_log(report, saved)

    if proposal["type"] != "index":
        st.info("Đề xuất viết lại SQL chỉ để xem; không áp dụng tự động.")
        _render_delete_section(store, saved)
        return

    if saved["trial_state"] == "new":
        st.warning("Validation chính thức sẽ tạo index INVISIBLE trên lab 3309 và đo chi phí ghi trên write lab 3308.")
        if not lab_port_open(3309) or not lab_port_open(3308):
            st.caption("Cần bật cả 2 container lab: `docker start mcp_validation_lab_db mcp_write_lab_db`.")
        with st.expander("Nâng cao (Thư mục CSV cho write lab)", expanded=False):
            csv_dir = st.text_input(
                "Thư mục CSV cho write lab",
                value=DEFAULT_CSV_DIR,
                key=f"csv_dir_{proposal_id}",
            )
        confirmed = st.checkbox("Tôi xác nhận chạy Validation trên lab", key=f"validate_{proposal_id}")
        if st.button("Chạy Validation", disabled=not (confirmed and csv_dir.strip())):
            try:
                with lab_session():
                    result = asyncio.run(validate_from_dashboard(
                        store, proposal_id, write_csv_dir=Path(csv_dir),
                    ))
            except Exception:  # noqa: BLE001 - không hiển thị SQL/chi tiết DB nội bộ
                st.error("Validation không chạy được. Kiểm tra lab 3309, write lab 3308 và thư mục CSV.")
            else:
                st.session_state["proposal_notice"] = f"Validation: {result['status']}"
                st.rerun()
        _render_delete_section(store, saved)
        return

    if saved["trial_state"] == "pending":
        st.warning(
            "Đề xuất đang bị treo ở trạng thái `pending` (Validation bị ngắt giữa chừng). "
            "Hãy bấm nút bên dưới để dọn index thử còn sót (nếu có) trên lab 3309 và chuyển về `cleaned`."
        )
        lab_ready = lab_port_open(3309)
        if not lab_ready:
            st.caption("Cần bật lab 3309: `docker start mcp_validation_lab_db`.")
        if st.button("🧹 Dọn trial đang treo (pending) trên lab 3309",
                     disabled=not lab_ready, key=f"recover_{proposal_id}"):
            try:
                with lab_session():
                    outcome = recover_interrupted_trials(store)
            except Exception:  # noqa: BLE001
                st.error("Không dọn được trial pending trên lab 3309.")
            else:
                if outcome.get(proposal_id) == "recovery_failed":
                    st.error("Dọn trial pending thất bại (recovery_failed). Kiểm tra lại lab 3309.")
                else:
                    st.session_state["proposal_notice"] = "Đã dọn trial pending trên lab 3309 (trạng thái: cleaned)."
                    st.rerun()
        return

    expires_at = saved.get("review_expires_at")
    if type(expires_at) is int:
        st.write("Hạn duyệt:", time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(expires_at)))

    can_act = saved["trial_state"] == "passed" and report.get("status") == "passed"
    can_approve = (can_act and report.get("evidence_complete") is True
                   and type(expires_at) is int and expires_at > int(time.time()))
    if can_act:
        st.warning("Approve sẽ chuyển index thử thành VISIBLE; Reject sẽ xóa index thử trên MySQL.")
        confirmed = st.checkbox("Tôi xác nhận thao tác trên MySQL", key=f"confirm_{proposal_id}")
        approve_col, reject_col = st.columns(2)
        if approve_col.button("Approve", disabled=not (confirmed and can_approve)):
            try:
                with lab_session():
                    asyncio.run(apply_from_dashboard(store, proposal_id))
            except Exception:  # noqa: BLE001 - backend giữ chi tiết trong audit
                st.error("Không áp dụng được đề xuất. Kiểm tra audit và trạng thái index.")
            else:
                st.session_state["proposal_notice"] = "Đã áp dụng index."
                st.rerun()
        if reject_col.button("Reject", disabled=not confirmed):
            try:
                with lab_session():
                    reject_from_dashboard(store, proposal_id)
            except Exception:  # noqa: BLE001 - không báo đã dọn khi DDL lỗi
                st.error("Không dọn được index thử. Kiểm tra trial pending.")
            else:
                st.session_state["proposal_notice"] = "Đã dọn index thử."
                st.rerun()
    elif saved["trial_state"] == "passed":
        st.info("Report chưa đủ điều kiện thao tác; kiểm tra Validation.")

    _render_delete_section(store, saved)


if page3_passed and journey:
    tab_quick, tab_official = st.tabs([
        "⚡ Duyệt & Áp dụng nhanh từ Trang 3 (có Trade-off ghi)",
        "🔬 Validation chính thức (20 lượt + Write Lab 3308)",
    ])
    with tab_quick:
        _render_quick_apply_tab(store, proposals, journey, page3_passed)
    with tab_official:
        _render_official_section()
else:
    _render_official_section()
