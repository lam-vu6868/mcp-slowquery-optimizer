"""
dashboard/ui.py
---------------
CHỨC NĂNG :
    Khung giao diện chung cho cả Dashboard: danh sách trang (st.navigation), theme CSS,
    sidebar (logo + trạng thái hệ thống) và thanh tiến trình "Hành trình của 1 query".

PHỤ TRÁCH  : Tình    |    REVIEW: Tường

LƯU Ý:
    - Chỉ lo phần trình bày; không chạy SQL, không gọi LLM, không đổi logic các trang.
    - Kiểm tra trạng thái chỉ mở socket TCP tới cổng MySQL (không đăng nhập DB) và
      chỉ kiểm có/không có GROQ_API_KEY (không đọc, không hiện giá trị key).
"""

from __future__ import annotations

import html
import os
import socket
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "dashboard" / "assets"

# (đường dẫn so với dashboard/app.py, tiêu đề menu, icon, url_path, số bước trong hành trình)
HOME = ("home.py", "Trang chủ", ":material/space_dashboard:", "home", None)
JOURNEY_PAGES = [
    ("pages/1_chon_query_cham.py", "Chọn query chậm", ":material/manage_search:", "chon-query-cham", 1),
    ("pages/2_llm_de_xuat.py", "LLM đề xuất", ":material/auto_awesome:", "llm-de-xuat", 2),
    ("pages/3_chay_thu_de_xuat.py", "Chạy thử đề xuất", ":material/science:", "chay-thu-de-xuat", 3),
    ("pages/4_so_sanh.py", "So sánh Baseline", ":material/compare_arrows:", "so-sanh", 4),
    ("pages/6_duyet_va_ap_dung.py", "Duyệt & áp dụng", ":material/verified:", "duyet-va-ap-dung", 5),
]
OTHER_PAGES = [
    ("pages/5_bao_mat.py", "Bảo mật & Injection", ":material/shield_lock:", "bao-mat", None),
    ("pages/7_danh_gia_llm.py", "Đánh giá LLM", ":material/insights:", "danh-gia-llm", None),
]
STEP_LABELS = {1: "Chọn query", 2: "LLM đề xuất", 3: "Chạy thử", 4: "So sánh", 5: "Duyệt & áp dụng"}


def _page(spec, default: bool = False):
    path, title, icon, url_path, _ = spec
    return st.Page(path, title=title, icon=icon, url_path=url_path, default=default)


def build_navigation():
    """Trả về (navigation, step_by_url) — menu chia 3 nhóm, có icon và tên tiếng Việt."""
    nav = st.navigation({
        "Tổng quan": [_page(HOME, default=True)],
        "Hành trình của 1 query": [_page(p) for p in JOURNEY_PAGES],
        "Bảo mật & Đánh giá": [_page(p) for p in OTHER_PAGES],
    })
    steps = {p[3]: p[4] for p in JOURNEY_PAGES}
    return nav, steps


# ============================================================
# THEME
# ============================================================

def _css() -> str:
    try:
        return (ASSETS / "style.css").read_text(encoding="utf-8")
    except OSError:
        return ""


def apply_theme() -> None:
    st.markdown(f"<style>{_css()}</style>", unsafe_allow_html=True)


# ============================================================
# SIDEBAR
# ============================================================

def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@st.cache_data(ttl=15, show_spinner=False)
def system_checks() -> list[tuple[str, bool, str]]:
    try:
        from mcp_server.utils.config import Config  # nạp .env
        host, port = Config.DB_HOST, int(Config.DB_PORT)
    except Exception:  # noqa: BLE001 — chỉ hiển thị trạng thái
        host, port = "127.0.0.1", 3307
    return [
        (f"DB chính {port}", _port_open(host, port), "chỉ đọc"),
        ("Validation Lab 3309", _port_open("127.0.0.1", 3309), "INVISIBLE"),
        ("Write Lab 3308", _port_open("127.0.0.1", 3308), "INSERT"),
        ("Groq API key", bool(os.getenv("GROQ_API_KEY", "").strip()), "LLM"),
    ]


def render_sidebar() -> None:
    logo, icon = ASSETS / "logo.svg", ASSETS / "icon.svg"
    if logo.exists():
        st.logo(str(logo), icon_image=str(icon) if icon.exists() else None, size="large")

    rows = "".join(
        f'<div class="sq-status-row"><span><span class="sq-dot {"on" if ok else "off"}"></span>'
        f'{html.escape(name)}</span><span class="sq-status-val">{"sẵn sàng" if ok else "chưa bật"}</span></div>'
        for name, ok, _ in system_checks()
    )
    with st.sidebar:
        st.markdown(
            f'<div class="sq-status"><div class="sq-status-title">Trạng thái hệ thống</div>{rows}</div>'
            '<div class="sq-footer">Đồ án: Tối ưu Slow Query &amp; Chỉ mục CSDL bằng LLM qua MCP<br>'
            'MySQL 8.0 · Groq · Streamlit</div>',
            unsafe_allow_html=True,
        )
        if st.button("Kiểm tra lại", icon=":material/refresh:", use_container_width=True, type="tertiary"):
            system_checks.clear()
            st.rerun()


# ============================================================
# THANH TIẾN TRÌNH HÀNH TRÌNH
# ============================================================

def _done_steps() -> set[int]:
    journey = st.session_state.get("journey") or {}
    done = set()
    if journey.get("original_run"):
        done.add(1)
    if journey.get("proposal_ids"):
        done.add(2)
    if journey.get("jobs"):
        done.add(3)
    return done


def render_stepper(active: int | None) -> None:
    if not active:
        return
    done = _done_steps()
    parts = []
    for n, label in STEP_LABELS.items():
        cls = "active" if n == active else ("done" if n in done else "")
        mark = "✓" if (n in done and n != active) else str(n)
        parts.append(f'<div class="sq-step {cls}"><span class="n">{mark}</span>{html.escape(label)}</div>')
    st.markdown(f'<div class="sq-stepper">{"".join(parts)}</div>', unsafe_allow_html=True)

    journey = st.session_state.get("journey")
    if journey and journey.get("query_id"):
        st.markdown(
            f'<div class="sq-journey-query">Đang làm việc với query <code>{html.escape(str(journey["query_id"]))}</code></div>',
            unsafe_allow_html=True,
        )
