<div align="center">

  <h1>Verisem - Backend API & AI Engine</h1>
  <h3>Phân tích CV, kiểm định tài liệu và xếp hạng ứng viên đa tiêu chí cho nền tảng tuyển dụng SaaS</h3>

  <p>
    REST API của Verisem: trích xuất thông tin từ CV PDF/DOCX bằng luật và LLM, phát hiện văn bản ẩn,
    nhồi từ khóa và prompt injection, chấm điểm đa tiêu chí theo ngành (kỹ năng, kinh nghiệm, học vấn và
    độ tương đồng lai BGE-M3 + BM25) kèm giải thích, cùng các nghiệp vụ tuyển dụng nhiều doanh nghiệp (multi-tenant).
  </p>

  <p>
    <img src="https://img.shields.io/badge/FastAPI-0.162-009688?logo=fastapi&logoColor=white" alt="FastAPI">
    <img src="https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white" alt="Python">
    <img src="https://img.shields.io/badge/MongoDB-Motor_3.7-47A248?logo=mongodb&logoColor=white" alt="MongoDB">
    <img src="https://img.shields.io/badge/Redis-cache_(tùy_chọn)-DC382D?logo=redis&logoColor=white" alt="Redis">
    <img src="https://img.shields.io/badge/Embedding-BGE--M3-FF6F00" alt="BGE-M3">
    <img src="https://img.shields.io/badge/LLM-Gemini_3.6_Flash-4285F4?logo=google&logoColor=white" alt="Gemini">
    <img src="https://img.shields.io/badge/tests-737_pytest-success" alt="Tests">
  </p>

</div>

<br />

Kho mã nguồn **backend** của **Verisem**, đồ án tốt nghiệp ngành Công nghệ Thông tin. Verisem đối sánh CV với mô tả công việc (JD) theo nhiều tiêu chí, giải thích từng điểm số cho nhà tuyển dụng và phát hiện các thủ thuật thao túng hệ thống lọc hồ sơ (chữ trắng, chữ siêu nhỏ, chữ ngoài trang, nhồi từ khóa, prompt injection). Giao diện web nằm ở kho [Verisem-Web](https://github.com/hvt299/Verisem-Web).

---

## Mục lục

- [1. Công nghệ sử dụng](#1-công-nghệ-sử-dụng)
- [2. Kiến trúc và thuật toán](#2-kiến-trúc-và-thuật-toán)
  - [2.1. Kiến trúc phân lớp](#21-kiến-trúc-phân-lớp)
  - [2.2. Độ tương đồng lai (BGE-M3 + BM25)](#22-độ-tương-đồng-lai-bge-m3--bm25)
  - [2.3. Kiểm định tài liệu (forensics)](#23-kiểm-định-tài-liệu-forensics)
  - [2.4. Trích xuất thông tin CV](#24-trích-xuất-thông-tin-cv)
  - [2.5. Công thức chấm điểm đa tiêu chí](#25-công-thức-chấm-điểm-đa-tiêu-chí)
  - [2.6. LLM và phòng chống prompt injection](#26-llm-và-phòng-chống-prompt-injection)
  - [2.7. Phân quyền và phạm vi doanh nghiệp](#27-phân-quyền-và-phạm-vi-doanh-nghiệp)
  - [2.8. Tác vụ định kỳ và nhiều worker](#28-tác-vụ-định-kỳ-và-nhiều-worker)
  - [2.9. Dữ liệu cá nhân](#29-dữ-liệu-cá-nhân)
- [3. Danh mục API](#3-danh-mục-api)
- [4. Cài đặt và khởi chạy](#4-cài-đặt-và-khởi-chạy)
- [5. Kiểm thử, thực nghiệm và CI/CD](#5-kiểm-thử-thực-nghiệm-và-cicd)
- [6. Cấu trúc thư mục](#6-cấu-trúc-thư-mục)
- [7. Tác giả](#7-tác-giả)

---

## 1. Công nghệ sử dụng

Phiên bản lấy từ `requirements.txt` (mọi gói đều được ghim đúng phiên bản mà bộ test đã chạy).

| Nhóm | Thư viện / dịch vụ | Phiên bản | Vai trò |
| :--- | :--- | :--- | :--- |
| API | FastAPI, Uvicorn, python-multipart | `0.162.0`, `0.54.0`, `0.0.32` | REST API bất đồng bộ, tài liệu OpenAPI, nhận file tải lên |
| Kiểm tra dữ liệu | `pydantic[email]` | `2.14.1` | Schema vào/ra, schema đầu ra có cấu trúc của LLM |
| Cơ sở dữ liệu | Motor + MongoDB Atlas | `3.7.1` | Truy cập MongoDB bất đồng bộ (replica set, có transaction) |
| Bộ đệm | redis, hiredis | `8.1.0`, `3.5.0` | Đệm cấu hình hệ thống và kho lưu của rate limiter; không có Redis thì dùng bộ nhớ trong |
| Bảo mật | PyJWT, passlib[bcrypt], nh3, SlowAPI | `2.15.1`, `1.7.4`, `0.3.7`, `0.1.10` | JWT trong cookie httpOnly, băm mật khẩu, lọc HTML, giới hạn tần suất |
| LLM | google-genai | `2.33.0` | Gemini 3.6 Flash → 3.1 Flash-Lite → 2.5 Flash |
| Embedding | BGE-M3 (endpoint từ xa) + httpx | `0.28.1` | Véc-tơ 1024 chiều; notebook `scripts/ngrok_bge_m3.ipynb` chạy trên Google Colab |
| Đọc tài liệu | PyMuPDF, pdfplumber, python-docx | `2.0`, `0.11.10`, `1.2.0` | PyMuPDF cho forensics (span, màu, bbox), pdfplumber cho văn bản chấm điểm, python-docx cho Word |
| Tính toán | NumPy, Unidecode | `1.26.4`, `1.4.0` | Cosine, chuẩn hóa chữ không dấu |
| Tác vụ nền | APScheduler, QStash | `3.11.3`, `3.4.0` | Cron trong process riêng; chấm lại điểm theo hàng đợi |
| Lưu trữ file | Cloudinary SDK | `1.38.0` | CV, thư giới thiệu, giấy phép (riêng tư); logo, ảnh (công khai) |
| Dịch vụ ngoài | Brevo (API qua httpx), SePay, Cloudflare Turnstile | - | Email, xác nhận chuyển khoản VietQR, chống bot |

---

## 2. Kiến trúc và thuật toán

### 2.1. Kiến trúc phân lớp

```text
routers (14 router, 237 endpoint dưới /api/v1)
   └─ services (nghiệp vụ, AI engine)  ──>  repositories (truy cập MongoDB)
core: cấu hình, JWT, link file riêng tư · middleware: rate limit, gói cước · scheduler.py: cron
```

AI engine nằm trong tầng service:

| Module | Vai trò |
| :--- | :--- |
| `nlp_engine.py` | Trích văn bản, trích xuất bằng luật (từ điển kỹ năng), xác minh ngữ cảnh kỹ năng, công thức `score_cv` |
| `vector_engine.py` | Chia đoạn, gọi endpoint embedding, điểm dense và sparse, câu minh chứng |
| `document_forensics.py` | Phân tích file gốc PDF/DOCX tìm nội dung ẩn và prompt injection |
| `llm_service.py`, `career_timeline.py` | Gọi Gemini với schema cố định; tính số năm kinh nghiệm, số lần đổi việc, khoảng trống bằng code |
| `ai_scoring_service.py` | Điều phối khi tải CV lên; `build_scoring_input` là đầu vào chung của nộp đơn, tự chấm, chấm lại và săn ứng viên |

Mỗi CV đi qua hai pha: **phân tích một lần** khi tải lên (văn bản, forensics, trích xuất, embedding, lưu vào `cvs`) và **chấm điểm** mỗi khi ghép với một JD (nộp đơn, HR ghép CV, tự chấm, chấm lại khi JD đổi). Các bước nặng CPU chạy trong thread pool để không chặn event loop.

### 2.2. Độ tương đồng lai (BGE-M3 + BM25)

$$
S_{\text{nlp}} = \alpha \cdot S_{\text{dense}} + (1 - \alpha) \cdot S_{\text{sparse}}
$$

* **$S_{\text{dense}}$:** CV được chia thành các đoạn 300 từ, gối nhau 50 từ; mỗi đoạn và JD được mã hóa bằng BGE-M3 (1024 chiều). Điểm là trung bình cosine (×100) của 3 đoạn giống JD nhất (top-3 pooling). JD được mã hóa một lần từ văn bản rút gọn (`compress_jd_data`).
* **$S_{\text{sparse}}$:** điểm kiểu BM25 với $k_1 = 1{,}5$, $b = 0{,}75$, độ dài trung bình cố định 400 từ, chia cho điểm tối đa có thể đạt để đưa về thang 0–100.
* **$\alpha$:** lấy từ hồ sơ trọng số của ngành trong `system_settings` (25 ngành và một hồ sơ mặc định). $\alpha$ nằm trong khoảng 0,30 (y tế) đến 0,75 (bán hàng, chăm sóc khách hàng, bất động sản); IT là 0,35, tài chính 0,45, mặc định 0,5.
* Endpoint embedding hiện là notebook BGE-M3 trên Google Colab qua ngrok (`COLAB_API_URL`). Khi endpoint lỗi, véc-tơ rỗng và điểm dense của bản ghi đó bằng 0. Container suy luận cục bộ (TEI/ONNX Runtime) là hướng phát triển.

### 2.3. Kiểm định tài liệu (forensics)

`document_forensics.detect_hidden_text` đọc file gốc bằng PyMuPDF (PDF) hoặc python-docx (DOCX). Mỗi trang PDF được render một lần để biết màu nền thật phía sau từng đoạn chữ, nên chữ trắng trên thanh bên màu tối của mẫu CV không bị báo nhầm.

| Tín hiệu | Thuộc tính kiểm tra | Điểm rủi ro |
| :--- | :--- | :--- |
| Chữ siêu nhỏ | Cỡ chữ span (PDF) / run (DOCX) < 2 pt | +60 |
| Chữ rất nhỏ | Cỡ chữ từ 2 đến 4 pt | +20 |
| Chữ trắng / tương phản thấp | Tỷ lệ tương phản < 1,5 giữa màu chữ và màu render phía sau (PDF) hoặc màu nền ô bảng (DOCX) | +60 |
| Chữ ngoài trang (PDF) | Bounding box vượt mép trang quá 5 pt | +60 |
| Cờ ẩn (DOCX) | Thuộc tính `hidden` của run | +60 |
| Nhồi từ khóa | Một dòng có ≥ 8 kỹ năng trong từ điển, ≥ 3 kỹ năng lặp lại | +60 |
| Prompt injection | Một trong 12 mẫu câu lệnh tiếng Anh/tiếng Việt gửi tới AI chấm điểm (sau khi bỏ dấu và ký tự zero-width) | +60 |
| Ký tự zero-width | ≥ 3 ký tự U+200B–U+200D, U+2060, U+FEFF | +60 |

Rủi ro cộng dồn, tối đa 100; **gian lận khi rủi ro ≥ 60**; mức phạt 10 / 20 / 30 điểm khi rủi ro ≥ 40 / 60 / 80. Mỗi phát hiện trả về bằng chứng (trang, đoạn chữ, bounding box, điểm, lý do). Toàn văn các đoạn có tín hiệu mạnh (`flagged_text`) được **bỏ khỏi văn bản trước khi trích kỹ năng, gọi LLM và tạo embedding**, nên kỹ năng giấu trong chữ ẩn hay câu injection không được tính; văn bản gốc vẫn được lưu để đối chiếu bằng chứng.

### 2.4. Trích xuất thông tin CV

* **Từ điển kỹ năng:** 2.521 kỹ năng thuộc 24 ngành và nhóm "khác" (`data/skills/<ngành>/*.csv`), mỗi kỹ năng có tên chuẩn và các biến thể (alias). Admin sửa trên giao diện, mọi worker tự nạp lại.
* **So khớp kỹ năng** (`extract_skills`): bỏ qua email, link, số điện thoại. Alias dễ nhầm (≤ 3 ký tự, alias dùng chung cho nhiều kỹ năng, một từ tiếng Anh thay cho tên tiếng Việt như "model" → người mẫu) chỉ được tính khi kỹ năng thuộc ngành chính của CV, tức ngành có ít nhất 2 kỹ năng khớp chắc chắn.
* **Bằng luật:** email, số điện thoại, link GitHub/LinkedIn, trình độ học vấn, số năm kinh nghiệm dự phòng.
* **Bằng LLM:** quá trình làm việc và học tập (chép nguyên mốc thời gian), ngôn ngữ, chứng chỉ, số năm dùng từng kỹ năng. Số năm kinh nghiệm, số lần đổi việc và khoảng trống dài nhất được **tính bằng code** (`career_timeline.py`) nên cùng một CV luôn ra cùng kết quả. Khi cả ba mô hình Gemini lỗi, hệ thống dùng kết quả bằng luật.

### 2.5. Công thức chấm điểm đa tiêu chí

$$
S_{\text{total}} = \max\left(0,\; w_{\text{skill}} S_{\text{skill}} + w_{\text{exp}} S_{\text{exp}} + w_{\text{edu}} S_{\text{edu}} + w_{\text{nlp}} S_{\text{nlp}} - P\right)
$$

* **Trọng số** $w$ và $\alpha$ lấy từ hồ sơ ngành của JD (ví dụ IT: kỹ năng 0,50, NLP 0,20, kinh nghiệm 0,25, học vấn 0,05); nhà tuyển dụng có thể đặt trọng số riêng cho từng JD (tổng bằng 1).
* **$S_{\text{skill}}$:** cộng trên các kỹ năng của JD có trong CV: trọng số kỹ năng (bắt buộc mặc định 1,0, ưu tiên 0,5, tức bắt buộc nặng gấp đôi) × độ tin cậy ngữ cảnh (1,0 khi kỹ năng nằm trong câu mô tả có động từ hành động, 0,5 nếu chỉ được liệt kê) × hệ số số năm so với yêu cầu (thưởng tối đa 20%). Kỹ năng không ghi số năm được coi là dùng bằng một nửa tổng kinh nghiệm.
* **$S_{\text{exp}}$, $S_{\text{edu}}$:** tỷ lệ so với yêu cầu tối thiểu; vượt yêu cầu kinh nghiệm được thưởng tối đa 10 điểm và gắn huy hiệu "Vượt kỳ vọng kinh nghiệm" (điểm từng tiêu chí bị chặn ở 100).
* **Phạt $P$:** phạt gian lận (mục 2.3), phạt khoảng trống sự nghiệp và phạt đổi việc dạng sigmoid, cộng 25 điểm nếu thiếu bất kỳ yêu cầu knock-out nào (kỹ năng, ngôn ngữ hoặc chứng chỉ; tên ngôn ngữ được chuẩn hóa giữa tiếng Việt và tiếng Anh, ví dụ "Tiếng Anh", "IELTS", "TOEIC").

$$
P_{\text{gap}} = \begin{cases} 0, & G \le 3 \\ \dfrac{25}{1 + e^{-0{,}4(G - 12)}}, & G > 3 \end{cases}
\qquad
P_{\text{hop}} = \begin{cases} 0, & \text{YoE} = 0 \text{ hoặc } \tau \ge 1{,}2 \\ \dfrac{20}{1 + e^{5(\tau - 0{,}8)}}, & \tau < 1{,}2 \end{cases}
\qquad \tau = \frac{\text{YoE}}{\max(N_{\text{hops}}, 1)}
$$

với $G$ là khoảng trống dài nhất (tháng). Khoảng trống 4, 12, 24 tháng bị phạt khoảng 1; 12,5; 24,8 điểm. Điểm cuối xếp hạng: **TOP_MATCH** ≥ 90, **STRONG_MATCH** ≥ 75, **POTENTIAL_MATCH** ≥ 60, còn lại **NOT_RECOMMENDED**.

**Giải thích kết quả:** mỗi kết quả lưu `score_breakdown`, `skill_details` (khớp hay không, độ tin cậy, số năm, có phải knock-out), các huy hiệu và 3 câu trong CV có nhiều từ chung với JD nhất (`get_top_contributing_sentences`).

### 2.6. LLM và phòng chống prompt injection

* Văn bản CV được cắt còn 8.000 ký tự, che email/số điện thoại/link, đặt trong cặp thẻ `<cv_text>...</cv_text>`; prompt yêu cầu mô hình coi mọi mệnh lệnh bên trong là dữ liệu.
* Đầu ra phải theo schema Pydantic, `temperature=0`, `seed` cố định; LLM chỉ điền dữ kiện, **điểm số luôn do công thức tất định** ở mục 2.5 tính.
* Câu injection bị forensics phát hiện còn bị bỏ hẳn khỏi văn bản trước khi gửi LLM (mục 2.3).
* Các tính năng LLM khác: 4 câu hỏi phỏng vấn kèm tiêu chí đánh giá cho từng ứng viên (`GET /api/v1/cv/applications/{id}/ai-interview`) và AI Mentor gợi ý viết lại CV cho ứng viên (`POST /api/v1/apply/ai-mentor`, trừ credit).

### 2.7. Phân quyền và phạm vi doanh nghiệp

| Vai trò | Phạm vi |
| :--- | :--- |
| `admin` | Duyệt KYC doanh nghiệp, quản lý người dùng, kỹ năng, địa giới, gói cước, cấu hình trọng số, blog, ticket, báo cáo vi phạm, nhật ký |
| `hr_owner` | Toàn bộ dữ liệu của công ty mình: tin tuyển dụng, ứng viên, thành viên, phòng ban, gói cước, thống kê |
| `hr_member` | Chỉ các tin tuyển dụng được giao (ứng viên, kho hồ sơ, săn ứng viên, xuất CSV) |
| `applicant` | Thư viện CV và thư giới thiệu, nộp/rút đơn, tự chấm điểm, việc đã lưu, đánh giá công ty |

Mọi truy vấn của HR được lọc theo `company_id`; quyền của gói cước (số tin, số lượt phân tích CV, tùy chỉnh trọng số, săn ứng viên) và credit được kiểm tra ở backend. Trạng thái đơn đi theo bảng chuyển trạng thái (`application_workflow.py`), bước sai trả về 409.

### 2.8. Tác vụ định kỳ và nhiều worker

Các tác vụ định kỳ nằm trong `app/scheduler.py` và chạy trong **một process riêng** (`python -m app.scheduler`), không chạy trong các worker web. Mỗi lần chạy giữ một khóa trong collection `scheduler_runs` (một bản ghi cho mỗi tác vụ và mỗi phút), nên lỡ có hai scheduler thì tác vụ vẫn chỉ chạy một lần.

* `auto_expire_jobs`: mỗi giờ, chuyển tin tuyển dụng quá hạn nộp sang `expired`.
* `auto_downgrade_subscriptions`: 00:00 UTC hằng ngày, chuyển gói đã quá `period_end` sang `expired`; có gói đặt trước thì gói đó bắt đầu, không thì chủ gói về gói Free.
* `auto_expire_stale_applications`: 01:00 UTC hằng ngày, đơn "Mới"/"Đang xem xét" của tin đã đóng hoặc hết hạn quá 30 ngày chuyển sang "Hết hạn".
* `cleanup_audit_logs`: 02:00 UTC Chủ Nhật, xóa nhật ký cũ hơn 90 ngày.

`SCHEDULER_MODE`: `embedded` (mặc định, cho `uvicorn app.main:app --reload` khi phát triển) thì process web tự chạy các tác vụ; `off` thì không. `scripts/start.sh` (lệnh khởi động của Docker image) chạy process scheduler bên cạnh `WEB_CONCURRENCY` worker Uvicorn và đặt `SCHEDULER_MODE=off` cho các worker. Khi không đặt `WEB_CONCURRENCY`, số worker tính theo giới hạn RAM của container (khoảng 200 MB mỗi worker, 65 MB cho scheduler): 512 MB được 1 worker, 1 GB được 3, tối đa 4.

Mỗi worker giữ một bản cấu hình hệ thống và từ điển kỹ năng trong bộ nhớ. Admin sửa cấu hình hoặc kỹ năng thì bộ đếm phiên bản trong collection `config_versions` tăng, và các worker khác nạp lại trong vòng 15 giây (`app/services/config_sync.py`). Việc chấm lại điểm khi JD thay đổi được đẩy qua hàng đợi QStash (`POST /api/v1/jobs/internal/webhook/rescore`, có kiểm chữ ký).

### 2.9. Dữ liệu cá nhân

* **File riêng tư:** CV, thư giới thiệu và giấy phép kinh doanh (`POST /api/v1/upload?private=true`) lưu trên Cloudinary với kiểu `authenticated`; URL lưu trong DB không mở được. Mọi response JSON có URL đó được `PrivateFileLinkMiddleware` (`app/core/file_links.py`) đổi thành `{BACKEND_URL}/api/v1/files/view?token=...`, hết hạn sau 60 phút; endpoint kiểm token rồi tải file bằng URL ký có hạn của Cloudinary. Link client gửi ngược lên (ví dụ form cài đặt công ty) được đổi lại thành URL gốc trước khi tới route. Logo, ảnh đại diện, ảnh gallery và ảnh blog vẫn công khai.
* **Gửi Gemini:** email, số điện thoại và link hồ sơ trong CV được thay bằng `[email]`, `[phone]`, `[link]` trước khi gửi (`app/services/pii_redaction.py`); các thông tin này do bước trích xuất bằng luật lấy từ văn bản gốc trên server.
* **Xóa tài khoản ứng viên** (`DELETE /api/v1/auth/me/anonymize`): xóa file CV/thư giới thiệu và nội dung trích xuất, ẩn danh thông tin cá nhân; đơn đã nộp giữ điểm nhưng bỏ link file.

---

## 3. Danh mục API

239 route: 237 dưới `/api/v1` (14 router) và 2 health check (`GET /`, `GET /ping`). Danh sách đầy đủ có ở Swagger UI (`/docs`).

| Router (tiền tố) | Số route | Chức năng chính | Ví dụ |
| :--- | :---: | :--- | :--- |
| `auth` (`/api/v1/auth`) | 21 | Đăng ký, xác thực email, đăng nhập (mật khẩu, Google, LinkedIn), quên mật khẩu, hồ sơ, xóa tài khoản | `POST /login` (đặt cookie `token` httpOnly), `GET /me` |
| `admin` | 50 | Duyệt công ty, người dùng, kỹ năng, địa giới, gói cước, báo giá gói riêng, cấu hình, cẩm nang (nháp, hẹn giờ, lưu trữ, khôi phục), ticket, báo cáo vi phạm, nhật ký, thống kê | `PUT /admin/system/settings`, `PATCH /admin/companies/{id}/verify` |
| `jobs` | 19 | Tạo/sửa tin, phân công, bảng xếp hạng, xuất CSV, danh sách công khai, chấm lại | `GET /jobs/{id}/ranking`, `POST /jobs/{id}/rescore` |
| `cv` | 30 | Kho hồ sơ của công ty, ghép CV vào tin, đổi trạng thái đơn, câu hỏi phỏng vấn AI, săn ứng viên | `POST /cv/map-batch`, `PATCH /cv/applications/{id}`, `POST /cv/talent-pool/discover` |
| `apply` | 42 | Thư viện CV, nộp/rút đơn, tự chấm điểm, AI Mentor, việc gợi ý, việc/công ty đã lưu, thông báo | `POST /apply/library/upload`, `POST /apply/self-score` |
| `companies` | 30 | Hồ sơ công ty, tra mã số thuế, KYC, thành viên, lời mời, phòng ban, trang công khai | `GET /companies/lookup-tax/{tax_code}` |
| `company-reviews` | 6 | Đánh giá trải nghiệm tuyển dụng của ứng viên, phản hồi của chủ công ty, ẩn đánh giá | `PUT /company-reviews/company/{id}/me` |
| `interviews` | 9 | Vòng phỏng vấn (lên lịch, dời, hủy, email mời) và phiếu đánh giá | `POST /interviews/` |
| `subscriptions` | 12 | Gói cước, xem trước số tiền khi đổi gói, đặt trước gói, yêu cầu báo giá, thanh toán VietQR, đơn hàng, webhook SePay | `POST /subscriptions/checkout/{plan_code}` |
| `system` | 15 | Dữ liệu danh mục, cẩm nang công khai, báo cáo vi phạm, ticket hỗ trợ, thống kê công khai | `GET /system/skills` |
| `search` | 1 | Tìm nhanh (`Ctrl+K`), kết quả theo đúng quyền của người gọi | `GET /search/quick?q=...` |
| `upload` | 1 | Tải file (công khai hoặc `?private=true`) | `POST /upload` |
| `files` | 1 | Mở file riêng tư bằng link có hạn | `GET /files/view?token=...` |

---

## 4. Cài đặt và khởi chạy

### Yêu cầu

* Python `3.11`.
* MongoDB 6.0+ có replica set (MongoDB Atlas, hoặc container trong `docker-compose.yml`); thanh toán dùng transaction nhiều document.
* Redis (không bắt buộc).
* Khóa Gemini API, endpoint embedding BGE-M3 (`scripts/ngrok_bge_m3.ipynb` trên Colab), tài khoản Cloudinary, Brevo.

### Cài đặt

```bash
git clone https://github.com/hvt299/Verisem-Backend.git
cd Verisem-Backend
python -m venv venv
.\venv\Scripts\Activate.ps1            # Linux / macOS: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                    # rồi điền các giá trị
```

`.env.example` liệt kê đủ biến môi trường, nhóm theo chức năng: ứng dụng/CORS (`ENVIRONMENT`, `ALLOWED_ORIGINS`, `FRONTEND_URL`, `BACKEND_URL`, `PROXY_SHARED_SECRET`), cơ sở dữ liệu (`MONGO_URL`, `MONGO_DB_NAME`, `REDIS_URL`), xác thực (`JWT_SECRET`, `GOOGLE_CLIENT_ID`, LinkedIn, Turnstile), email (Brevo), Cloudinary, AI (`GEMINI_API_KEY`, `COLAB_API_URL`, `EMBEDDING_API_KEY`), QStash, SePay và tiến trình (`SCHEDULER_MODE`, `RUN_SCHEDULER`, `WEB_CONCURRENCY`). `PROXY_SHARED_SECRET` phải trùng giá trị bên web; `BACKEND_URL` là địa chỉ công khai của API (dùng trong link xem file riêng tư).

### Dữ liệu ban đầu

```bash
# XÓA rồi nạp lại 6 collection danh mục: địa giới, ngôn ngữ, chứng chỉ, kỹ năng, gói cước, system_settings
python -m scripts.seed_initial_master_data
# Tạo tài khoản quản trị
python scripts/admin_cli.py --create-user --email admin@example.com --password "..." --name "Quản trị viên" --role admin
```

Các script ghi dữ liệu khác (`migrate_*`, `privatize_existing_files.py`, `reextract_skills.py`, `retime_demo_data.py`, `seed_interviews.py`, ...) mặc định chỉ chạy thử, thêm `--apply` mới ghi. `scripts/backup_collections.py` sao lưu toàn bộ DB (chỉ đọc) vào `backups/`.

Dữ liệu demo gắn với ngày: trước buổi trình bày, chạy hai lệnh sau với cùng một ngày để hồ sơ ứng tuyển, đánh giá công ty và lịch phỏng vấn mẫu dời theo. Chạy lại nhiều lần không tạo bản ghi trùng.

```bash
python -B scripts/retime_demo_data.py --anchor 2027-01-08 --apply
python -B scripts/seed_interviews.py  --anchor 2027-01-08 --apply
```

### Khởi chạy

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload   # cron chạy ngay trong process này
```

Swagger UI: `http://localhost:8000/docs` · ReDoc: `http://localhost:8000/redoc`.

### Chạy bằng Docker Compose

`docker-compose.yml` dựng `api` (các worker Uvicorn), `scheduler` (process cron), `mongo` (replica set một node, để thanh toán và trừ credit chạy được transaction) và `redis` cục bộ. Khóa API và dịch vụ ngoài (Gemini, endpoint embedding, Cloudinary, Brevo, ...) lấy từ `.env`; `MONGO_URL` và `REDIS_URL` luôn trỏ vào container, nên không ghi gì lên Atlas.

```bash
docker compose up -d --build                  # API ở http://localhost:8000
docker compose --profile seed run --rm seed   # một lần: nạp bản backup mới nhất trong backups/ (thêm --force để ghi đè)
docker compose logs -f scheduler
```

`scripts/restore_backup.py` dựng lại ObjectId và kiểu ngày giờ từ file JSON của backup, tạo các index mà Atlas đang có (gồm text index cho tìm kiếm), và từ chối ghi vào MongoDB Atlas. Web (`Verisem-Web`) chạy bằng `npm run dev` với `BACKEND_ORIGIN=http://localhost:8000`. Model embedding vẫn là endpoint BGE-M3 từ xa (`COLAB_API_URL`).

---

## 5. Kiểm thử, thực nghiệm và CI/CD

```bash
pip install -r requirements-dev.txt
python -B -m pytest -p no:cacheprovider -q       # 737 test
```

* **Test** (`tests/`) không gọi dịch vụ ngoài: MongoDB thay bằng mongomock trong bộ nhớ, không dùng Redis và `.env`, mọi lời gọi Gemini, embedding, QStash, Cloudinary đều được thay thế. Phạm vi: công thức chấm điểm, forensics, trích xuất kỹ năng, chấm lại, webhook thanh toán, phân quyền, workflow đơn, file riêng tư, scheduler, các script dữ liệu và các script thực nghiệm.
* **Thực nghiệm Chương 4** (`experiments/`, xem `experiments/README.md`): xếp hạng trên benchmark 5 JD × 50 cặp CV–JD (`rank_exp.py`: NDCG@5 = 0,997, Spearman ρ = 0,981 cho điểm Verisem đầy đủ), phân bố độ tin cậy kỹ năng, forensics trên 50 CV gốc và 50 bản bị thao túng, thời gian chấm điểm, tái lập điểm đã lưu. Các script đọc bản backup mới nhất trong `backups/`.
* **CI** (`.github/workflows/ci.yaml`): mỗi push/PR vào `main`, `dev` chạy pytest và build Docker image; nhánh `main` sau đó gọi deploy hook của Render. Image chạy `scripts/start.sh` (scheduler + worker Uvicorn, cổng 8000).

---

## 6. Cấu trúc thư mục

```text
Verisem-Backend/
├── app/
│   ├── main.py                 # Khởi tạo FastAPI: CORS, rate limit, middleware link file, 14 router, lifespan
│   ├── scheduler.py            # 4 tác vụ định kỳ, chạy bằng python -m app.scheduler
│   ├── core/                   # env, security (JWT), file_links (link file riêng tư), html_sanitizer, errors
│   ├── database/config.py      # Kết nối Motor/MongoDB, Redis, tên collection
│   ├── middleware/             # rate_limit (SlowAPI), subscription (quyền gói cước, credit)
│   ├── repositories/           # Truy cập dữ liệu, mỗi collection một repository
│   ├── routers/                # 14 router: auth, admin, job, cv, applicant (apply), company, company_workspace,
│   │                           #   company_review, interview, search, subscription, system, upload, file
│   ├── schemas/                # Pydantic DTO và enum
│   └── services/               # Nghiệp vụ và AI engine (nlp_engine, vector_engine, document_forensics,
│       │                       #   llm_service, career_timeline, ai_scoring_service, rescore, talent discovery, ...)
│       └── domain/             # admin_service, auth_service, subscription_service
├── data/                       # Dữ liệu danh mục (kỹ năng, địa giới, ngôn ngữ, chứng chỉ, gói cước, trọng số ngành)
│                               #   và benchmark Chương 4
├── scripts/                    # Seed, migration, sao lưu/khôi phục, start.sh, notebook BGE-M3
├── experiments/                # Script thực nghiệm Chương 4
├── backups/                    # Bản sao lưu DB (dữ liệu demo), bản mới nhất dùng cho thực nghiệm và Docker Compose
├── tests/                      # pytest
├── docs/                       # Tài liệu phụ (bảo vệ WAF, thay đổi gói cước, ...)
├── Dockerfile, docker-compose.yml
└── requirements.txt, requirements-dev.txt
```

---

## 7. Tác giả

Đồ án tốt nghiệp được nghiên cứu và phát triển bởi:

* **Hứa Viết Thái** — Mã sinh viên: `22IT262`  
  Email: [huavietthai299@gmail.com](mailto:huavietthai299@gmail.com) | GitHub: [https://github.com/hvt299](https://github.com/hvt299)
* **Phạm Thế Anh** — Mã sinh viên: `22IT007`  
  Email: [pacman16012004@gmail.com](mailto:pacman16012004@gmail.com) | GitHub: [https://github.com/giodong34567](https://github.com/giodong34567)
