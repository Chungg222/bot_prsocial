# Điểm xuất phát

Đã checkout `ssebastianoo/yt-dlp-telegram` tại `6a7bc0600f565f80188dbc8e3d5ebfb2575111d3`; bot PR.SOCIAL đối chiếu tại `60f8522`. Đây là hai ứng dụng khác nhau; SQLite của chúng không có schema tương đương.

| Phần đã kiểm tra trong upstream | Kết quả | Quyết định cho Auto IG |
|---|---|---|
| `main.py`, `requirements.txt`, `example.config.py` | pyTelegramBotAPI đồng bộ, cấu hình Python; danh sách cho phép/chặn kiểm tra tại enqueue | Gateway chỉ nhận lệnh riêng tư, kiểm tra immutable Telegram ID. Việc gọi provider chạy ở worker. |
| `user_cookies`, `db_query` | SQLite mở connection riêng mỗi lần, query có tham số; một bản mã Fernet cho mỗi user, key từ SHA-256 của chuỗi config | Khóa ngoại owner/account, secret theo phiên bản, không dùng khóa mặc định hoặc chia sẻ cookie. |
| `download_queue`, `queue_lock`, `active_user_downloads`, `queued_user_downloads`, `active_global_downloads`, `enqueue_download`, `_download_worker` | Có lock và giới hạn cục bộ; queue, counters và message object mất khi restart, không điều phối giữa các máy | Transaction PostgreSQL, lease và fencing. Không giữ connection/transaction trong lúc gọi IG. |
| `_perform_download`, `_cleanup` | yt-dlp chọn format, FFmpeg convert audio, gallery-dl theo subprocess; có hook giới hạn kích thước. Tên output theo mili giây; cookie `cookies_{user_id}.txt`; cleanup theo prefix trong thư mục chung | Không gộp filesystem tải media vào pipeline Like/Follow (pipeline này không cần file). Không chạy extractor URL tùy ý trong tiến trình gateway. |
| `_format_registry`, `_make_progress_hook` | Registry và thời điểm sửa tin nhắn nằm trong RAM; không phải durable conversation hay token mang ownership | Trạng thái task truy vấn theo tenant; kết quả riêng tư. |
| Validation, giao nhận, retry | Allowlist hostname đầu vào; không phải policy egress cho mọi redirect. Có optional forwarding; gửi lại sau lỗi có thể không biết lần trước đã đến nơi chưa. Log lỗi có nhánh chứa URL/stderr | Địa chỉ provider cố định, không forward kết quả mặc định. Dừng ở trạng thái chưa rõ khi tác động ngoài không thể xác nhận. |
| Dockerfile, Compose | Có FFmpeg, Node, build cập nhật yt-dlp qua mạng; Compose mount config và thư mục data; không có PG/Redis hay worker scale độc lập | Composition riêng, không thay container live trước cutover. |

Trong bot PR.SOCIAL, `UpdateQueue` đã scope dữ liệu theo Telegram ID và có báo cáo bền vững, nhưng thread, bộ đếm, cooldown và claim đang chạy chỉ tồn tại trong tiến trình. SQLite chứa credential đọc được. Không copy gateway/worker cũ vào runtime mới; tái sử dụng hai HTTP client ở biên provider. Mấu chốt: **mất worker sau khi đã gửi Follow không được diễn giải là chưa Follow**.
