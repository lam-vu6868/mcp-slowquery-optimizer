"""
dashboard/app.py
----------------
CHỨC NĂNG:
    Điểm vào Dashboard Streamlit: cấu hình trang, khôi phục backend Validation, dựng
    menu (st.navigation, khai báo trong dashboard/ui.py), sidebar trạng thái hệ thống,
    thanh tiến trình "Hành trình của 1 query" rồi chạy trang đang chọn.
    Nội dung trang chủ nằm ở dashboard/home.py; 7 trang nằm trong dashboard/pages/.

PHỤ TRÁCH: Tình    |    REVIEW: Tường

CHẠY:
    streamlit run dashboard/app.py --server.address 127.0.0.1 --server.port 8501
    (Windows: nhấp đúp run_dashboard.bat ở thư mục gốc)

LƯU Ý:
    - Dashboard KHÔNG tự chạy DDL: chỉ gọi Tool 6 kèm approval token sau khi người bấm Approve.
    - Theme màu/font ở .streamlit/config.toml; CSS chung ở dashboard/assets/style.css.
"""

import sys
from pathlib import Path

import streamlit as st

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dashboard import ui
from dashboard.backend import initialize_backend

st.set_page_config(
    page_title="MCP Slow Query Optimizer",
    page_icon=str(ui.ASSETS / "icon.svg"),
    layout="wide",
    initial_sidebar_state="expanded",
)
ui.apply_theme()


@st.cache_resource
def _startup_backend():
    return initialize_backend()


try:
    st.session_state["proposal_store"] = _startup_backend()
except Exception:  # noqa: BLE001 - không cho Dashboard nhận việc khi recovery lỗi
    st.error("Không khôi phục được index thử. Kiểm tra trial pending trước khi tiếp tục.")
    st.stop()

try:
    from dashboard.common import is_demo_meta

    if is_demo_meta():
        st.warning("Đang dùng **dữ liệu demo** (META_DB_PATH trỏ tới file demo). "
                   "Số liệu trên trang KHÔNG phải kết quả thực nghiệm.", icon="🧪")
except Exception:  # noqa: BLE001 - cảnh báo phụ, không chặn trang
    pass

nav, steps = ui.build_navigation()
ui.render_sidebar()
ui.render_stepper(steps.get(nav.url_path))
nav.run()
