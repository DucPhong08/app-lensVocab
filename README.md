# LensVocab Backend

Backend FastAPI cho ứng dụng học từ vựng tiếng Anh từ ảnh thực tế, tích hợp nhận diện đa vật thể, tách sticker viền trắng và ôn tập lặp lại ngắt quãng (SM-2).

## Kiến trúc 3 tầng gọn nhẹ

```text
app/
├── main.py              # FastAPI app, lifespan (Beanie + Redis), middleware & error envelope chuẩn snake_case
├── config.py            # Cấu hình Pydantic Settings từ .env
├── bootstrap.py         # Khởi tạo Beanie ODM & di trú partial unique index cho users
├── database.py          # Singleton AsyncIOMotorClient
├── redis_client.py      # ConnectionPool Redis cô lập theo từng asyncio event loop
├── dependencies/auth.py # Bearer JWT guard: get_current_user, get_current_admin
├── models/              # Beanie Active Record: User, GlobalFlashcard, UserFlashcard, ReviewLog, SystemSetting
├── schemas/             # Hợp đồng Pydantic DTO cho auth, vision, flashcard, review, user, admin
├── routers/             # Thin HTTP controllers chuyển lỗi miền sang mã HTTP chuẩn
└── services/            # Nghiệp vụ thuần: AI (Rekognition/Nova Lite/Polly), cache 3 tầng, sticker ONNX, S3/B2, SM-2, quota
```

## Luồng nhận diện & học từ

1. **Kiểm tra đầu vào sớm:** Xác thực MIME (`image/jpeg`, `image/png`), ảnh khác rỗng và tối đa 5 MB trước khi trừ quota.
2. **Snapshot cấu hình & hạn mức:** Đọc `SystemSetting` một lần cho request, chặn sớm khi `maintenance_mode=true`, trừ quota nguyên tử (MongoDB cho user đăng nhập, Lua script Redis kèm chống burst cho khách).
3. **Nhận diện & chọn vật thể:** Rekognition thu thập tối thiểu 30 nhãn ứng viên (ngưỡng thu thập 25%, ngưỡng chấp nhận mặc định 50%), ưu tiên danh từ cụ thể có `BoundingBox`, loại trùng vùng chồng lấn (`IoU >= 0.85`) và ký `selection_token` ngắn hạn cho từng vật thể.
4. **Tra cứu & sinh từ vựng 3 tầng:** `Redis` → `MongoDB GlobalFlashcard` → gọi song song `Amazon Nova Lite` + `AWS Polly` (có gộp yêu cầu đồng thời cùng từ khóa trên một worker).
5. **Lưu thẻ & ảnh cá nhân:** `POST /flashcards/confirm` lưu thẻ chính thức không tạo trùng; `PUT /flashcards/{id}/image` cắt vùng vật thể, tách nền sticker bằng `u2netp.onnx` hoặc chuẩn hóa ảnh JPEG sạch EXIF rồi lưu private lên AWS S3 / Backblaze B2.
6. **Ôn tập SM-2 an toàn:** `POST /review/{id}` cập nhật thẻ và ghi `ReviewLog` trong cùng một MongoDB transaction, hỗ trợ `review_id` chống chấm lặp khi mạng chập chờn.

## API chính (Swagger tại `/api`)

| Method | Endpoint | Hành vi |
| --- | --- | --- |
| GET | `/health`, `/health/ready` | Kiểm tra sống và sẵn sàng kết nối MongoDB + Redis |
| POST | `/auth/register`, `/auth/login` | Đăng ký `username` + `password` (email tùy chọn); đăng nhập bằng username hoặc email cũ |
| POST | `/auth/google`, `/auth/google/link` | Đăng nhập Google ID token hoặc liên kết vào tài khoản hiện tại |
| GET | `/auth/me` | Hồ sơ người dùng, hạn mức quét trong ngày, preferences và giới hạn gói cước |
| GET/PATCH | `/users/me/preferences` | Đọc/cập nhật mục tiêu ôn, tốc độ phát (`0.75x`/`1x`/`1.25x`), hiệu ứng, số vật thể tối đa |
| DELETE | `/users/me` | Xóa tài khoản, thẻ cá nhân, lịch sử ôn và ảnh trên S3/B2 |
| POST | `/vision/scan`, `/vision/scan/guest` | Quét ảnh có đăng nhập (hoàn quota nếu lỗi thượng nguồn 502) hoặc quét thử cho khách |
| POST | `/vision/scan/stream` | Quét ảnh trả tiến trình qua Server-Sent Events (SSE) |
| POST | `/vision/objects/select`, `/vision/objects/select/guest` | Đổi sang vật thể khác trong ảnh vừa quét qua `selection_token` |
| POST | `/flashcards/confirm` | Lưu thẻ từ bản nháp `{ "keyword": "chair" }` |
| GET | `/flashcards/page` | Phân trang `{ items, total, next_offset }` kèm tìm kiếm `q` và lọc `filter=all\|new\|reviewed` |
| GET | `/flashcards` | Mảng legacy giới hạn (`limit <= 100`), không kèm audio |
| DELETE | `/flashcards/{user_flashcard_id}` | Xóa một thẻ đã lưu cùng lịch sử ôn và ảnh riêng |
| GET | `/flashcards/{user_flashcard_id}/audio` | Tải `audio_base64` của từ hoặc câu mẫu (`part`) cho thẻ thuộc sở hữu, tự tạo khi thiếu |
| PUT/GET/DELETE | `/flashcards/{user_flashcard_id}/image` | Tải lên (`photo`/`sticker` + `crop`), lấy signed URL hoặc xóa ảnh riêng |
| GET | `/review/today` | Hàng đợi từ đến hạn ôn hôm nay, giới hạn theo mục tiêu cá nhân và gói cước |
| GET | `/review/summary` | Số từ đến hạn trong 7 ngày tới, 3 từ sắp đến lượt ôn và số từ mới, đang nhớ, đã thuộc |
| POST | `/review/{user_flashcard_id}` | Chấm điểm SM-2 (`quality` 0–5, `review_id` idempotent) |
| GET | `/admin/stats` | Số người dùng, người dùng Plus, người mới, thẻ đã lưu và lượt ôn 7 ngày (chỉ admin) |
| GET/PATCH | `/admin/settings` | Xem/cập nhật cấu hình hệ thống động (chỉ admin đang hoạt động) |

## Chạy local

Yêu cầu Python 3.12 và Docker Compose. Tạo `.venv`, cài `requirements.txt` và cấu hình `.env` từ `.env.example` (`SECRET_KEY` bắt buộc):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
docker compose up -d mongodb redis
make dev
```

MongoDB Atlas Local trong `docker-compose.yml` cung cấp replica set cho transaction ôn tập SM-2. Mở tài liệu tương tác Swagger tại [http://localhost:8000/api](http://localhost:8000/api).

## Proxy và quota khách

Mặc định `TRUST_PROXY_HEADERS=false` (chỉ dùng IP kết nối trực tiếp). Khi đặt sau reverse proxy, cần cấu hình tường minh CIDR của proxy trong `TRUSTED_PROXIES`, bật `TRUST_PROXY_HEADERS=true` và chọn đúng `PROXY_CLIENT_IP_HEADER`. Xem thêm `docs/06_MVP_SCAN_AND_DELIVERY.md`, `docs/07_USERNAME_AND_GOOGLE_AUTH.md`, `docs/08_PERSONAL_CARD_IMAGES.md` và `docs/09_STICKER_OBJECTS.md`.

## Kiểm tra chất lượng

```bash
make test
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```
