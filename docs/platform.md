# Auto IG — runtime PostgreSQL

## Chạy staging

1. Dùng Python 3.12 hoặc Docker Compose v2. Tạo file môi trường **ngoài repo** từ
   `deployment/platform.env.example`, quyền `0600`. Tạo **5 mật khẩu DB độc lập** bằng
   `openssl rand -hex 32`; các mật khẩu hex không cần escape trong DSN.
2. `CREDENTIAL_KEYS` là JSON dạng `{"v1":"<base64url của 32 byte ngẫu nhiên>"}`.
   Dùng `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
   trên máy quản trị, lưu trực tiếp vào secret manager. `ACTIVE_KEY=v1`.
3. Cấu hình token **staging**, `BOT_ID` (phần số đứng trước `:` trong token), allowlist Telegram ID, URL WebKey và `PORTAL_ORIGIN` HTTPS.
   Mỗi DB chỉ thuộc một bot: migration ghi ID; gateway, worker, portal và delivery kiểm tra khi
   khởi động. Token mới của **cùng** bot vẫn dùng được. Dùng DB riêng cho bot khác.
   Trỏ domain Mini App trong BotFather đến domain portal; đặt TLS reverse proxy tới
   `127.0.0.1:8010`. Chỉ public `GET/POST /connect`. `/ready`, `/live`, `/metrics` dành cho vận hành.
   Tắt ghi request body, query string, Authorization và response body tại proxy.
   `PROXY_ROUTES` là JSON tên tuyến → proxy URL do quản trị cấu hình; user không truyền địa chỉ proxy tùy ý.
4. `docker compose --env-file /secure/platform.env -f compose.platform.yml up -d --build --scale worker=2`.
   Không publish port DB/Redis. Dùng **volume mới**: `roles.sh` chỉ chạy khi khởi tạo PG.
   Một gateway cho một token; delivery không gọi `getUpdates`. Giới hạn mặc định 4 lượt đồng thời
   toàn hệ thống, một phiên mỗi người, 100 phiên chờ/hoạt động, một subprocess mỗi worker.
5. Chat riêng: `/connect` → nhập file Netscape Instagram và cấp quyền trong Mini App.
   Mỗi phiên có PR token, WebKey và tuyến riêng. Kết nối chưa được PR xác minh nằm ở
   `validation_required`. `/ig_link <tên> confirm` liên kết rõ ràng; nếu PR yêu cầu xác minh,
   hoàn thành yêu cầu PR rồi `/ig_check <tên>`. Chỉ tài khoản `active` được cấp đơn.
6. `/settings mixed 2 15` → `/switch <tên>` → `/ig_run 10`. `/ig_next` xếp một đơn.
   `/status`, `/history`, `/ig_stop`, `/ig_error_log [on|off]`. Log tự gửi mặc định tắt;
   lịch sử truy vấn trong chat luôn giới hạn theo owner. `/disconnect <tên> confirm` thu hồi credential local,
   không đồng nghĩa unlink ở PR hay thu hồi phiên trên Instagram.

## Đảm bảo và giới hạn của bản này

- Scheduler dùng SQL qua asyncpg thay vì một ORM bổ sung: transaction ngắn, advisory lock cho
  tổng số slot, `SKIP LOCKED`, luân phiên tenant theo lần phục vụ cuối; không giữ khóa khi gọi API.
  Các bước `taking`, `acting`, `reporting` được commit trước tác động ngoài. Lease hết ở bước
  mơ hồ chuyển `uncertain`. Không tự Follow lần nữa. Sau khi đối soát mới `/resolve <uuid> confirm`.
- Trước khi gọi Instagram, PG giữ cặp tài khoản–mã đơn tới khi xóa hồ sơ. Nhận cùng mã
  cho tài khoản khác vẫn hợp lệ; nhận lại cho cùng tài khoản, kể cả đổi cookie, sẽ dừng
  ở `uncertain`. `/status` hiển thị mã đơn để đối soát. Khi nâng cấp, chỉ các mã còn lưu
  cùng account ID trong bảng `jobs` được khôi phục; không suy ra đơn lịch sử đã mất.
- Khi PR trả 429 ở báo cáo, job chỉ gửi lại thao tác báo cáo đã lưu, không lặp Like/Follow.
  Đích gửi kết quả được suy từ chủ sở hữu, không lấy chat ID từ payload. Gửi Telegram có
  kết quả không rõ sẽ ghi `delivery_records.state='uncertain'`, không gửi lại tự động.
- PG lưu update ID và chỉ nâng polling offset khi batch đã được dispatch. Xử lý theo thứ tự trong
  từng người, tối đa 16 nhóm cùng lúc. Nếu chết ngay sau gửi trả lời tương tác nhưng trước ghi nhận,
  tin nhắn trả lời có thể lặp; không cam kết exactly-once với Telegram.
- `gateway` không được cấp encryption key; PostgreSQL tách role gateway/worker/portal/delivery.
  Worker là tiến trình được tin cậy để giải mã, chỉ lấy credential ứng với lease + owner + account +
  session + version. RLS theo tenant **chưa** được bật. Production nên tách mạng/secret theo role.
- Đây là luồng **Auto Instagram**, không phải bản đã đạt acceptance của toàn bộ nền tảng media.
  Chưa có pipeline tải media, OAuth Facebook/YouTube/TikTok/X, webhook, hoặc benchmark chuyển mã.
  Xác minh lần đầu cần hành động trên PR chưa được tự động hóa toàn bộ. Chưa xác nhận API live
  hay thử cutover dữ liệu VPS thật. Không đưa bản này lên thay bot chính chỉ dựa vào test mock.

## Dữ liệu, migration, backup, phục hồi

- Dừng tiếp nhận công việc cũ, chờ báo cáo còn treo được xử lý, sao lưu file cấu hình/secret và
  SQLite. **Không dùng cùng bot token cho hai poller**. Thử trước với token và bản sao dữ liệu staging.
- Chạy `python -m app migrate` với DSN role migration ở database đích riêng. Các file SQL đánh số
  được áp dụng trong transaction và kiểm checksum khi chạy lại. Không sửa migration đã triển khai.
- Hồ sơ mới nhập từ bot SQLite giữ mode, quota, thời gian nghỉ (tối thiểu 5 giây), lựa chọn
  nhận log và trạng thái bị chặn. Hồ sơ bị chặn không nhập credential. Nếu hồ sơ đích đã có,
  giữ thiết lập tại đích; áp dụng chặn cũ một lần. Có đơn thủ công đang lưu ở nguồn thì phải
  đối soát trước khi nhập. Nhập lại cùng snapshot không bật lại log đã tắt hoặc khóa lại người
  dùng đã được quản trị viên mở sau lần nhập đầu.
- `python -m app.maintenance import <source.sqlite> <new-private-backup.sqlite>` tạo backup qua
  SQLite backup API, kiểm `integrity_check`, từ chối ghi đè backup cũ. Đặt database, allowlist,
  key ring trong môi trường migration. Upstream `user_cookies` cần thêm `LEGACY_SECRET_KEY`.
  Không nhập lại đơn cũ; nếu còn `instagram_order_reports` thì dừng. Credential không phân loại
  được, thiếu PR/WebKey, hoặc tuyến proxy cũ không ánh xạ an toàn: kết nối lại. Kiểm bảng
  `legacy_imports` cho **mọi** owner trong allowlist trước cutover. Bản upstream chỉ có cookie
  không đủ quyền Auto IG, kể cả khi giải mã được. Không chạy `/ig_run` trên dữ liệu chưa xác minh.
- Sao lưu PG bằng `pg_dump --format=custom --file=/secure/platform.dump` với `PGDATABASE`,
  `PGUSER`, `PGHOST`, `PGPASSFILE` cấu hình riêng. Lưu key ring, secret proxy và credentials triển
  khai ở backup mã hóa riêng. Restore thử sang **DB trống**, đã provision các role, bằng
  `pg_restore --exit-on-error --single-transaction --dbname=<restore_db> /secure/platform.dump`.
  Kiểm schema checksum, số owner/account/session và tình trạng các job/report còn treo; đối soát
  giao dịch đã xảy ra sau snapshot **trước khi bật worker**. `pg_restore --list` không thay được restore drill.
- Xoay khóa: triển khai key ring chứa cả khóa mới/cũ cho mọi tiến trình có quyền, đổi `ACTIVE_KEY`,
  chạy `python -m app.maintenance rotate` bằng role bảo trì; kiểm không còn envelope dùng key cũ.
  Giữ key cũ cho backup cũ. Định kỳ chạy `python -m app.maintenance prune`.
- Rollback: dừng gateway/worker/delivery mới, đối soát đơn mơ hồ, giữ nguyên DB mới và bản sao;
  chỉ sau đó bật lại bot SQLite ở commit trước với dữ liệu cũ. Không tự đồng bộ ngược các tác động
  đã gửi cho Instagram, PR hoặc Telegram. Không dùng `docker compose down -v` để rollback.

## Kiểm tra

`python -m unittest discover -q` chạy suite cũ. `python -m unittest discover -s tests -v`
chạy suite mới; đặt `PLATFORM_TEST_DSN` của **database test riêng** để chạy integration thật
(nếu thiếu DSN các bài PG sẽ skip). Không có test nào cần cookie hoặc token thật.
`python -m scripts.platform_benchmark` đo transaction từ command service tới DB và batch claim.

Phép đo phát triển trên Windows, Python 3.12, PostgreSQL 16.2 local, 2 lõi/4 luồng, RAM 7.7 GiB:

| Lệnh `/ig_run 1` đến cùng lúc | Admission/s | p95 (ms) |
|---:|---:|---:|
| 10 | 70.6 | 117.8 |
| 50 | 227.2 | 194.0 |
| 100 | 318.5 | 304.0 |
| 500 | 463.5 | 1024.4 |

Đây là phép đo admission đã chạy trong quá trình xây dựng, với queue capacity nâng cho batch,
không tính latency mạng Telegram, Redis, WebKey, Instagram, tải media hay năng lực VPS đích.
