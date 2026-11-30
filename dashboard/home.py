"""
dashboard/home.py
-----------------
CHỨC NĂNG :
    TRANG CHỦ — giới thiệu đề tài, số liệu tổng quan của bộ thực nghiệm và lối vào
    "Hành trình của 1 query" (Trang 1 → 6) cùng 2 trang Bảo mật / Đánh giá.

PHỤ TRÁCH  : Tình    |    REVIEW: Tường

LƯU Ý:
    - Chỉ hiển thị. Số liệu là thông số cố định của bộ thực nghiệm (README mục 5–8),
      không tự đo lại ở trang này.
"""

import streamlit as st

st.markdown(
    """
<div class="sq-hero">
  <span class="eyebrow">Đồ án môn học · An ninh Cơ sở dữ liệu</span>
  <h1 class="sq-hero-title">MCP Slow Query Optimizer</h1>
  <p>LLM phân tích query chậm qua <b>6 Tool MCP</b> (Tool 1–5 chỉ đọc), đề xuất index / rewrite dạng JSON có cấu trúc,
  được kiểm chứng bằng <b>INVISIBLE INDEX</b> + <b>SHA-256</b> và chỉ áp dụng khi con người bấm <b>Approve</b>.</p>
  <div class="chips">
    <span class="chip">MySQL 8.0</span><span class="chip">MCP SDK 2.x · stdio</span>
    <span class="chip">Groq · gpt-oss-120b</span><span class="chip">sqlglot AST whitelist</span>
    <span class="chip">Human-in-the-loop</span>
  </div>
</div>
""",
    unsafe_allow_html=True,
)

KPIS = [
    ("🗄️", "5M", "dòng", "5 bảng · shopdb"),
    ("🐢", "30", "query", "chậm > 0,5 s · 5 nhóm lỗi"),
    ("🧰", "6", "tool MCP", "Tool 6 ẩn khỏi LLM"),
    ("🛡️", "20/20", "", "ca Prompt Injection bị chặn"),
]
for col, (ic, value, unit, label) in zip(st.columns(4), KPIS):
    col.markdown(
        f'<div class="sq-kpi"><span class="ic">{ic}</span>'
        f'<div class="v">{value} <small>{unit}</small></div><div class="l">{label}</div></div>',
        unsafe_allow_html=True,
    )

st.markdown(
    '<div class="sq-section-title">Hành trình của 1 query</div>'
    '<div class="sq-section-sub">Đi lần lượt từ trái sang phải — mỗi bước dùng kết quả của bước trước.</div>',
    unsafe_allow_html=True,
)

STEPS = [
    ("1", "Chọn query chậm", "Chạy 1 trong 30 query hoặc slow log trên DB chính, đo ms và số dòng quét.",
     "DB 3307 · readonly", "pages/1_chon_query_cham.py"),
    ("2", "LLM đề xuất", "Groq gọi Tool 1–5 qua MCP, trả JSON đề xuất index / rewrite kèm nhật ký từng bước.",
     "Groq + MCP", "pages/2_llm_de_xuat.py"),
    ("3", "Chạy thử đề xuất", "Tạo INVISIBLE INDEX tạm trên lab, đo trước/sau và so hash kết quả.",
     "Lab 3309", "pages/3_chay_thu_de_xuat.py"),
    ("4", "So sánh Baseline", "Gốc vs LLM vs Greedy, và pt-query-digest vs Tool 1.",
     "Greedy · pt-query-digest", "pages/4_so_sanh.py"),
    ("5", "Duyệt & áp dụng", "Validation chính thức (P95, SHA-256, chi phí INSERT) rồi Approve bằng token 1 lần.",
     "Tool 6 · index_admin", "pages/6_duyet_va_ap_dung.py"),
]
cols = st.columns(len(STEPS))
for col, (n, title, desc, tag, path) in zip(cols, STEPS):
    with col.container(border=True, height="stretch"):
        st.markdown(
            f'<div class="sq-card-step"><div class="num">{n}</div><div>'
            f'<div class="t">{title}</div><div class="d">{desc}</div><span class="tag">{tag}</span>'
            f'</div></div>',
            unsafe_allow_html=True,
        )
        st.page_link(path, label="Mở trang", icon=":material/arrow_forward:")

left, right = st.columns([1.15, 1], gap="large")

with left:
    st.markdown('<div class="sq-section-title">Bảo mật 6 lớp</div>'
                '<div class="sq-section-sub">Trước – trong – sau khi gọi LLM.</div>', unsafe_allow_html=True)
    layers = [
        ("Tách quyền DB", "Tool 1–5 dùng readonly_user; chỉ Tool 6 dùng index_admin."),
        ("Làm sạch đầu vào", "Xóa comment SQL, gắn untrusted: true trước khi đưa cho LLM."),
        ("AST whitelist", "sqlglot fail-closed chặn DROP/DELETE, INTO OUTFILE, SLEEP(), mysql.*"),
        ("Parser JSON chặt", "LLM không tự điền approved / approval_token; chặn homoglyph."),
        ("Approval token 1 lần", "HMAC, hết hạn 10 phút, gắn server_uuid, ghi audit_log."),
        ("FK guard & timeout", "MAX_EXECUTION_TIME 60 s; chặn sớm index trùng cột đầu khóa ngoại."),
    ]
    with st.container(border=True):
        st.markdown(
            "".join(f'<div class="sq-layer"><span class="k">{i}</span><div><b>{t}</b><br>'
                    f'<span class="d">{d}</span></div></div>' for i, (t, d) in enumerate(layers, 1)),
            unsafe_allow_html=True,
        )
        st.page_link("pages/5_bao_mat.py", label="Chạy thử 20 kịch bản Prompt Injection",
                     icon=":material/shield_lock:")

with right:
    st.markdown('<div class="sq-section-title">Hạ tầng thực nghiệm</div>'
                '<div class="sq-section-sub">3 container MySQL tách biệt — DB chính không bao giờ chạy DDL thử.</div>',
                unsafe_allow_html=True)
    with st.container(border=True):
        st.markdown(
            '<div class="sq-infra">'
            '<div class="box"><b>3307 · DB chính</b>5M dòng, chỉ đọc</div>'
            '<div class="box"><b>3309 · Validation Lab</b>INVISIBLE INDEX, đo P95</div>'
            '<div class="box"><b>3308 · Write Lab</b>Bơm 100k dòng, đo chi phí INSERT</div>'
            '</div>',
            unsafe_allow_html=True,
        )
        st.markdown(
            "**Tiêu chí đạt:** P95 giảm ≥ 20 %, 0 timeout, SHA-256 khớp 100 %, "
            "kèm dung lượng index và % chậm đi của `INSERT`."
        )
        st.page_link("pages/7_danh_gia_llm.py", label="Xem đánh giá LLM & tổng kết 30 query",
                     icon=":material/insights:")
