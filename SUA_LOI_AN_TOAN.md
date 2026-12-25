# Bản vá bảo vệ phiên Instagram — 25/12/2026

Nguồn: bản ZIP bot_prsocial-main do người dùng cung cấp (commit trong ZIP
42cb383aea596ae03963a22212cdab95244d80da). Bản gốc không bị ghi đè.
Bản vá tập trung vào lỗi an toàn và khả năng chẩn đoán, không sửa giao thức
Instagram nội bộ để vượt từ chối truy cập, không thay đổi hạn mức của PR.SOCIAL.

## Đã thay đổi

- **ig_engine.py**: chặn thao tác trước khi gửi nếu actorID khác ds_user_id,
  thiếu hoặc mâu thuẫn dữ liệu danh tính. Không lấy UID trong cookie làm
  bằng chứng xác thực từ phản hồi. Nếu Set-Cookie thay đổi danh tính,
  cách ly client. Đổi cookie sẽ tạo HTTP session mới, xóa bộ nhớ đệm và
  các trạng thái phiên cũ. Đổi tuyến kết nối cũng làm sạch trạng thái,
  nhưng không bỏ cách ly danh tính. Không coi một kết quả đã Like là
  thành công nếu không khớp danh tính.
- **ig_engine.py**: thêm mã missing_like_data, phân loại đúng HTTP 429
  và yêu cầu đăng nhập lại ở luồng Like. missing_target_id và
  field_exception vẫn được phân biệt với lỗi danh tính.
- **ig_worker.py**: log lỗi nhận đơn có limit (pace/hour/day, nếu máy
  chủ cung cấp) và retry_after, không sao chép nội dung lỗi tùy ý
  của PR.SOCIAL vào log đó. Không bỏ thời gian chờ, không đổi giới hạn.
- **telegram_bot.py**: phân biệt Cookie đã lưu với phiên đã xác minh;
  khi /ig_check phát hiện danh tính khác, cách ly cookie của đúng
  người dùng/tài khoản. Lỗi gửi thông báo Telegram không được làm
  sập worker xử lý người dùng.
- **app/instagram.py**: bổ sung các mã chẩn đoán an toàn cho runtime
  PostgreSQL, không thay đổi số worker hoặc giới hạn kết nối.
- **test_identity_safety.py**: 12 kiểm thử hồi quy dùng mock, không
  cần cookie, token, tài khoản thực hoặc gọi API bên ngoài. Bổ sung
  bằng chứng actor hợp lệ trong các fixture cũ đang kiểm thử luồng
  thành công; không thay đổi điều kiện assert của chúng.

## Các mã lỗi và giới hạn bản vá

| Mã | Ý nghĩa | Xử lý |
|---|---|---|
| actor_mismatch | Hai thông tin danh tính khác nhau | Cách ly, không gửi thao tác tiếp theo |
| actor_unverified | Thiếu hoặc mâu thuẫn dữ liệu danh tính | Dừng an toàn, không mặc định lấy UID cookie |
| missing_target_id | Trang không cung cấp đủ dữ liệu ID đích | Ghi nhận lỗi, không đoán ID |
| missing_like_data | Không đủ dữ liệu bài đích | Ghi nhận lỗi, không đoán dữ liệu |
| field_exception / 1675030 | Instagram từ chối thao tác | Không biến lỗi thành thành công |
| account_limit | PR.SOCIAL từ chối vì giới hạn | Hiển thị lý do và thời gian chờ nếu có |
| empty | Chưa có đơn phù hợp với tài khoản | Hiển thị đúng trạng thái, tôn trọng thời gian chờ |
| HTTP 429 | Giới hạn tần suất | Giữ nguyên cơ chế backoff, không lách giới hạn |

Không thể xác nhận từ các log đã cung cấp rằng IP chung bị chặn, cookie
bị trộn hay có tài khoản bị xâm nhập. So sánh actor/UID là kiểm tra phòng
vệ, không phải bằng chứng tuyệt đối về người thực sự đang đăng nhập;
khuyến nghị dùng OAuth/API chính thức cho chức năng quản lý tài khoản.
Nếu thấy danh tính sai, dừng phiên, kiểm tra hoạt động đăng nhập bằng
ứng dụng Instagram chính thức và thu hồi các phiên lạ nếu có. Không
đưa cookie, token hoặc mã đăng nhập vào log/tin nhắn.

Runtime SQLite vẫn lưu cookie dạng văn bản trong DB; chưa chuyển dữ liệu
production sang cơ chế mã hóa vì cần kế hoạch quản lý khóa và sao lưu riêng.
Runtime PostgreSQL có cơ chế credential vault nhưng chưa kiểm nghiệm trên
VPS thật; không bật song song hai gateway sử dụng cùng bot token.

## Kiểm thử

- `python -m unittest discover -q`: 74 test, đạt (bao gồm 12 test mới).
- `python -m unittest discover -s tests -q`: 3 test đạt, 17 test tích hợp
  PostgreSQL được bỏ qua vì không có database test chuyên dụng.
- Không sử dụng credential thật hoặc gửi tác vụ thật. Chưa triển khai lên VPS.

## Trước khi triển khai

Giữ Auto IG đang dừng trong khi kiểm tra tài khoản có báo sai danh tính;
sao lưu source và DB trước. Đọc tài liệu runtime trong repo để xác định
đúng phiên bản. Không đưa bản này lên thay bot đang hoạt động chỉ dựa vào
test mock, và không xóa DB hoặc bỏ khóa bảo vệ danh tính để thử lại.
