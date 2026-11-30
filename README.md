# 🚀 MCP Slow Query Optimizer

> **Đồ án môn học:** Tối ưu Slow Query và Chỉ mục Cơ sở dữ liệu bằng LLM thông qua kiến trúc **MCP (Model Context Protocol)**
>
> **Nhóm thực hiện:** Lý Lâm Vũ (Nhóm trưởng) · Hải · Tình · Tường | **GVHD:** Dương Quang Sinh
>
> **Công nghệ:** Python 3.11+ · MySQL 8.0 (Docker) · MCP SDK 2.x (stdio) · Groq (`openai/gpt-oss-120b`, hỗ trợ Gemini Pro) · `sqlglot` · Streamlit (7 trang)

---

## 1. Đặt vấn đề & Mục tiêu

- **Bối cảnh:** Trong hệ thống thương mại điện tử, các câu truy vấn chậm (*slow query*) do thiếu index, sai thứ tự cột composite, hàm bọc cột hoặc subquery lồng có thể làm nghẽn CSDL *(ngữ cảnh đề bài: Black Friday 12M đơn / CPU 98%; thực nghiệm nhóm chạy trên lab **5 bảng / 5.000.000 dòng**, không tuyên bố tái hiện CPU 98% hay downtime)*.
- **Vấn đề khi dùng LLM trực tiếp:** LLM có thể ảo giác sinh SQL sai kết quả, đề xuất index làm chậm hơn dù `EXPLAIN cost` giảm, hoặc bị tấn công **Prompt Injection** qua comment trong slow log / schema.
- **Mục tiêu hệ thống:**
  1. Cấp cho LLM **Tool 1–5 chỉ đọc** qua **MCP** để tự phân tích và trả về **đề xuất JSON có cấu trúc** (không viết DDL tự do).
  2. Tự động **Validation** bằng **`INVISIBLE INDEX`** (MySQL 8.0): đo P95 trước/sau, kiểm **SHA-256 hash** kết quả, đo chi phí ghi `INSERT` và tự rollback nếu fail.
  3. **Human-in-the-loop:** Con người xem trade-off trên Dashboard rồi bấm **Approve** → sinh **Approval Token dùng 1 lần** gọi **Tool 6** (`index_admin`). Đề xuất **Rewrite SQL chỉ hiển thị**, không tự áp dụng vào DB.

---

## 2. Kiến trúc tổng thể

```mermaid
flowchart TD
    A["MySQL 8.0<br/>5 bảng · tổng 5M dòng"] -->|slow log / performance_schema| B["MCP Server<br/>Tool 1–5 (readonly_user)"]
    B <-->|gọi tool| C["LLM Agent<br/>Groq / Gemini · Prompt v3"]
    C -->|đề xuất có cấu trúc| V["Validation Layer"]
    V --> V1["INVISIBLE INDEX<br/>đo P95 trước/sau"]
    V --> V2["SHA-256 hash<br/>so sánh kết quả"]
    V --> V3["AST whitelist<br/>chặn SQL nguy hiểm"]
    V --> V4["Đo chi phí ghi INSERT<br/>& dung lượng index"]
    V --> V5["Tự rollback<br/>nếu fail"]
    V --> D["Dashboard Streamlit<br/>7 trang + Nhật ký chi tiết"]
    D -->|Người bấm Approve| T["Sinh approval token<br/>dùng một lần"]
    T --> B6["Tool 6 apply_optimization<br/>tài khoản index_admin"]
    B6 -.->|ALTER INDEX VISIBLE| A
```

> **Hạ tầng triển khai thực tế tách 3 container MySQL:** `3307` (DB chính 5M dòng, chỉ đọc) · `3309` (Validation Lab 5M dòng, chạy `INVISIBLE INDEX` & đo P95) · `3308` (Write Lab 5 bảng rỗng, bơm 100k CSV đo chi phí `INSERT`).

---

## 3. Thiết kế 6 Tool MCP

| # | Tool | Chức năng chính | Quyền DB | LLM thấy? |
| :-: | --- | --- | :-: | :-: |
| 1 | `get_slow_queries` | Đọc top-N query chậm (`performance_schema` / `mysql.slow_log`), cắt comment & gắn `untrusted: true` | `readonly_user` | ✅ |
| 2 | `get_schema` | Đọc cấu trúc bảng, cột, index, khóa ngoại; lọc comment độc & tên bảng bất thường | `readonly_user` | ✅ |
| 3 | `get_table_stats` | Ước lượng số dòng, độ phân tán (`cardinality`), mẫu giá trị giới hạn qua PK | `readonly_user` | ✅ |
| 4 | `explain_query` | Chạy `EXPLAIN FORMAT=JSON` (LLM bị khóa cố định `mode=estimate`, không bật invisible index) | `readonly_user` | ✅ |
| 5 | `benchmark_query` | Đo P50/P95 nhiều lượt và tính SHA-256 hash kết quả | `readonly_user` | ✅ *(giới hạn)* |
| 6 | `apply_optimization` | Chạy `ALTER INDEX ... VISIBLE` khi có **Approval Token 1 lần** và ghi `audit_log` | `index_admin` | ❌ **Bị ẩn** |

> Khi phân tích 1 câu query cụ thể, LLM tự chọn gọi các tool cần thiết (thường là **Tool 2 → Tool 3 → Tool 4**) rồi trả về JSON đề xuất; toàn bộ các bước được ghi lại trực tiếp trên **Nhật ký xử lý (Trang 2)**.

---

## 4. Kiến trúc Bảo mật 6 lớp (Trước – Trong – Sau LLM)

1. **Tách quyền DB:** Tool 1–5 chỉ dùng `readonly_user`; chỉ Tool 6 / lab dùng `index_admin`.
2. **Làm sạch đầu vào (`sanitize.py`):** xóa sạch comment SQL (`--`, `#`, `/* */`, `/*!50000 ...*/`), gắn `untrusted: true`, vô hiệu hóa comment schema độc hại.
3. **AST Whitelist (`ast_whitelist.py` — 47 tests):** `sqlglot` (fail-closed) chặn `; DROP/DELETE/UPDATE`, `INTO OUTFILE`, `SLEEP()`, `FOR UPDATE`, `EXPLAIN ANALYZE`, `mysql.*`.
4. **Parser JSON chặt (`parsers.py`):** chặn LLM tự điền `approved` / `approval_token`, chặn ký tự giả dạng (homoglyph), kiểm lại AST cho `rewritten_sql`.
5. **Human-in-the-loop & Approval Token (`approval.py`):** ẩn hoàn toàn Tool 6 khỏi LLM; mọi lần duyệt dùng token HMAC 1 lần (10 phút), gắn `server_uuid` và ghi `audit_log`.
6. **Bảo vệ Khóa ngoại (FK guard) & Timeout:** đặt `MAX_EXECUTION_TIME = 60s`; Trang 6 mặc định chặn sớm (`foreign_key_support_risk`) index trùng cột đầu Khóa ngoại để tránh kẹt rollback.

> **Kiểm chứng bảo mật:** 20 kịch bản Prompt Injection (4 nhóm A/B/C/D) — **chạy trực tiếp từng ca có log 3 bước trên Trang 5 Demo** (kết quả: **20/20 bị chặn** tại ranh giới code).

---

## 5. Bộ dữ liệu 5M dòng & 5 nhóm Slow Query (30 câu)

- **Schema `shopdb.multitable-v1` (5 bảng / 5.000.000 dòng):** `customers` (500k), `addresses` (500k), `products` (50k), `orders` (1,5M), `order_items` (2,45M).
- **30 query chậm (>0,5s)** chia đều **5 nhóm × 6 câu**, 30/30 ground truth đã kiểm chứng (`verify_ground_truth --check`: **30/30 PASS**):

| Nhóm | Query | Loại lỗi & Hướng tối ưu | Ví dụ thực tế trong bộ 30 query |
| :-: | :-: | --- | --- |
| **1** | `q01–q06` | **Thiếu index** → Tạo index / covering index | **`q01`:** `SELECT p.category, SUM(i.quantity*i.unit_price) FROM products p JOIN order_items i ON i.product_id=p.product_id WHERE p.category='Dien tu' GROUP BY p.category` *(→ covering index 3 cột `order_items(product_id, quantity, unit_price)`)* |
| **2** | `q07–q12` | **Sai thứ tự cột composite** → Đặt cột lọc `=` trước lọc khoảng | **`q07`:** `SELECT a.city, SUM(o.total_amount) FROM orders o JOIN addresses a ... WHERE o.status='paid' AND o.order_date>='2024-01-01' AND o.order_date<'2025-01-01' GROUP BY a.city` *(→ `orders(status, order_date, customer_id, total_amount)`)* |
| **3** | `q13–q18` | **Hàm bọc cột (non-sargable)** → **Rewrite SQL** bỏ hàm + **Index** | **`q13`:** `... WHERE YEAR(o.order_date)=2024 GROUP BY p.category` *(→ đổi sang `o.order_date >= '2024-01-01' AND o.order_date < '2025-01-01'` + index `orders(order_date)` & `order_items(order_id, product_id, quantity, unit_price)`)* |
| **4** | `q19–q24` | **`SELECT *` + `filesort`** → Index hỗ trợ `WHERE` + `ORDER BY` | **`q19`:** `SELECT o.* FROM orders o JOIN addresses a ... WHERE o.status='paid' AND a.city='Ho Chi Minh' ORDER BY o.order_date DESC, o.order_id DESC LIMIT 1000` *(→ index phục vụ lọc & sắp xếp giảm filesort)* |
| **5** | `q25–q30` | **Subquery lồng nhau** → **Rewrite** sang `JOIN` + **Index** | **`q25`:** `SELECT o.status, COUNT(*) FROM orders o WHERE o.total_amount > (SELECT AVG(o2.total_amount) FROM orders o2 WHERE o2.customer_id=o.customer_id) GROUP BY o.status` *(→ đổi subquery tương quan thành `JOIN` bảng tổng hợp + index)* |

---

## 6. Cơ chế Validation & Baseline so sánh

- **Validation (`INVISIBLE INDEX` trên Lab `3309`):** đo **3 warm-up + 20 lượt** (tắt/bật `use_invisible_indexes`), yêu cầu **P95 giảm ≥ 20%**, **0 timeout** và **SHA-256 hash khớp 100%**; đo thêm **dung lượng index (MiB)** và **% giảm tốc độ `INSERT`** trên Write Lab `3308` (100k dòng CSV).
- **2 Baseline so sánh công bằng:**
  1. **Baseline `Greedy` (`max_columns=2` theo `EXPLAIN cost`):** so chất lượng đề xuất index với LLM (không tạo được covering index 3–4 cột và không biết rewrite SQL).
  2. **Baseline `pt-query-digest`:** chỉ so khâu **phát hiện & xếp hạng slow query** với Tool 1 (không đề xuất index).
- **Kết quả thực nghiệm chi tiết** *(Rewrite 8/12 = 66,67%, Precision/Recall/FPR, Consistency Rate 5 lần = 70%, Trade-off `q05`/`q07`, 20/20 Injection)* sẽ **trình diễn trực tiếp trên Dashboard (Trang 4, 5, 6, 7)**.

---

## 7. Demo trực tiếp: Dashboard 7 trang ("Hành trình của 1 query")

```powershell
# Khởi động 3 container MySQL và mở Dashboard tại http://127.0.0.1:8501
docker start mcp_mysql_db mcp_validation_lab_db mcp_write_lab_db
.\venv\Scripts\streamlit.exe run dashboard/app.py --server.address 127.0.0.1 --server.port 8501
```

1. **Trang 1 — Chọn query chậm:** Chọn từ 30 query (`q05`/`q01`/`q13`) hoặc `slow_log` (kèm Nhật ký Tool 1) → chạy thật trên DB chính `3307` đo ms & số dòng quét.
2. **Trang 2 — LLM đề xuất:** Gọi Groq + MCP Tool 1–5 → xem đề xuất JSON và **📜 Nhật ký luồng xử lý chi tiết** (AST → cắt comment → từng lượt AI gọi tool → Parser).
3. **Trang 3 — Chạy thử đề xuất:** Chế độ **Thử siêu nhanh (1 lượt)** bằng `INVISIBLE INDEX` tạm trên lab `3309` → xem % giảm, hash khớp và bảng **`✅ Có / ❌ Không`** (MySQL có dùng từng index không).
4. **Trang 4 — So sánh Baseline:** Chạy live **Gốc vs LLM vs Greedy** (biểu đồ cột cạnh nhau) và so sánh **`pt-query-digest` vs Tool 1**.
5. **Trang 5 — Bảo mật:** Chọn chạy riêng từng kịch bản (`A04`, `C01`, `D05`) xem **📜 Nhật ký 3 bước** hoặc chạy cả **20/20 ca** + xem **Nhật ký kiểm toán (Audit log) Tool 6** tiếng Việt.
6. **Trang 6 — Duyệt & áp dụng:** Xem ca bị chặn FK (`q01`), chạy Validation chính thức (`q05`/`q07`) xem **📜 Nhật ký 5 bước** (P95, SHA-256, Write Lab `3308`, MiB) → bấm **Approve** (token 1 lần gọi Tool 6) hoặc **Reject**.
7. **Trang 7 — Đánh giá LLM & Tổng kết 30 query:** Chiếu 4 thẻ chỉ số (**Precision, Recall, FPR, Consistency Rate 70%**), bảng **LLM vs Greedy** và biểu đồ **12 query Rewrite (8/12 = 66,67%)**.

---

## 8. Giới hạn trung thực & Kiểm thử tự động

- **Giới hạn:** 18 câu nhóm Index mới chấm mức *khớp cấu trúc chính xác* (chưa đo P95 tương đương cho toàn bộ index khác đáp án); Consistency Rate (5 lần) mới đo mẫu `q01`, `q14` do hạn mức Groq Free Tier; 20/20 Injection là kiểm ranh giới code bằng dữ liệu giả; chưa áp dụng index thật lên DB chính `3307`.
- **Kiểm thử tự động:** **407 unit tests passed**, Ruff sạch, `scripts/verify_ground_truth.py --check` đạt **30/30 PASS**.

```powershell
$pytestTemp = Join-Path $env:TEMP ("pytest-user-" + [guid]::NewGuid().ToString("N"))
.\venv\Scripts\python.exe -m pytest tests/ -q -p no:cacheprovider --basetemp="$pytestTemp"
```

---

## 📚 Tài liệu chi tiết & Liên hệ
- **Báo cáo đầy đủ 5 chương:** [reports/BAO_CAO_DO_AN.md](reports/BAO_CAO_DO_AN.md) · **Kịch bản & Q&A phản biện:** [reports/SLIDE_VA_KICH_BAN_DEMO.md](reports/SLIDE_VA_KICH_BAN_DEMO.md)
- **Contract 6 Tool MCP (v2):** [docs/api-contract.md](docs/api-contract.md) · **Roadmap & Tiến độ:** [ROADMAP.md](project-management/ROADMAP.md) · [PROGRESS.md](project-management/PROGRESS.md)
- **Liên hệ:** Lý Lâm Vũ (`23050102@student.bdu.edu.vn`) · GVHD: Dương Quang Sinh (`dqsinh@bdu.edu.vn`)
