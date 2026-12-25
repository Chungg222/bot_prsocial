# Bot Telegram cho PR.SOCIAL

**Runtime mới cho Auto IG (staging):** xem [cài đặt, chuyển đổi dữ liệu và rollback](docs/platform.md)
và [audit upstream](docs/platform-audit.md). Gateway mới là `python -m app gateway`, worker chạy riêng.
Hướng dẫn bên dưới là cho bot SQLite hiện tại; không bật hai gateway cùng token.

Bot dùng `PRSocialClient` trong `prsocial.py` và chạy bằng long polling. Bạn nhận link nhiệm vụ trong chat riêng, thực hiện thao tác bằng tài khoản đã liên kết rồi gửi kết quả từ Telegram.

## Cài đặt một người trên Windows

1. Tạo bot qua [@BotFather](https://t.me/BotFather) và giữ token trên máy chạy bot. Cài Python 3.10 trở lên và thư viện `requests`.

   ```powershell
   python -m pip install requests
   ```

2. Trong PowerShell tại thư mục dự án, nhập token và khởi động bot để lấy Telegram ID.

   ```powershell
   $env:TELEGRAM_BOT_TOKEN = Read-Host 'Token BotFather'
   python telegram_bot.py
   ```

3. Gửi `/id` cho bot trong chat riêng. Dừng bot bằng `Ctrl+C`, nhập ID nhận được và chạy lại.

   ```powershell
   $env:TELEGRAM_OWNER_ID = Read-Host 'Telegram ID'
   python telegram_bot.py
   ```

   Bot đọc token PR.SOCIAL từ `api_token` trong `config.json`. Có thể đặt `PR_SOCIAL_API_TOKEN` trong PowerShell để ghi đè. Chỉ Telegram ID đã cấu hình mới gọi được lệnh PR.SOCIAL. Chạy một tiến trình bot cho mỗi token Telegram. [Tài liệu long polling của Telegram](https://core.telegram.org/bots/api#getupdates)

## Kết nối WebKey cho một người

Tạo một key Plus hoặc Pro dành riêng cho bot trên WebKey. Đặt `WEBKEY_URL` thành địa chỉ gốc HTTPS của web và `WEBKEY_LICENSE_KEY` thành key vừa tạo. Bot kiểm tra qua `POST /api/verify` bằng HTTPS và dùng ID thiết bị cố định `prsocial-telegram-<TELEGRAM_OWNER_ID>`, kể cả sau khi khởi động lại. Key này chiếm một suất thiết bị của WebKey.

Bot giữ một lần xác thực thành công tối đa 60 giây và kiểm tra lại sớm hơn nếu key sắp hết hạn. Khi cần xác thực lại, bot tạm dừng các lệnh PR.SOCIAL nếu key bị thu hồi, đã hết hạn hoặc WebKey không phản hồi. `/start`, `/help` và `/id` vẫn dùng được. Các lệnh PR.SOCIAL tiếp tục chỉ dành cho `TELEGRAM_OWNER_ID`.

## Chạy một người trên VPS bằng Docker

Tạo `.env.bot` trong thư mục dự án trên VPS. Đặt quyền đọc file cho tài khoản triển khai bằng `chmod 600 .env.bot`. Thay URL bên dưới nếu WebKey của bạn dùng tên miền khác.

```dotenv
TELEGRAM_BOT_TOKEN=<token do BotFather cấp>
TELEGRAM_OWNER_ID=<Telegram ID nhận từ /id>
PR_SOCIAL_API_TOKEN=<token PR.SOCIAL>
WEBKEY_URL=https://cetustech-webkey.go.altare.global
WEBKEY_LICENSE_KEY=<key Plus hoặc Pro dành cho bot>
```

Docker nhận các token từ file biến môi trường lúc chạy. Giữ `.env.bot` trên VPS và lưu key quản trị trong cấu hình riêng của WebKey. [Tài liệu biến môi trường của Docker](https://docs.docker.com/reference/cli/docker/container/run/#env)

```sh
docker build -t prsocial-bot .
docker run -d --name prsocial-bot --restart unless-stopped --env-file .env.bot \
  --log-driver json-file --log-opt max-size=10m --log-opt max-file=3 prsocial-bot
docker logs --tail 50 prsocial-bot
```

Dừng phiên bot trên máy Windows trước khi chạy cùng token trên VPS. Container bot dùng một tiến trình long polling, chỉ cần kết nối HTTPS ra ngoài tới Telegram, PR.SOCIAL và WebKey. Bot chỉ giữ kết quả xác thực trong bộ nhớ, nên không cần ổ bổ sung hoặc KV. WebKey vẫn lưu key và thiết bị trong thư mục dữ liệu của web.

Kiểm tra kết nối từ VPS bằng `curl -fsS "$WEBKEY_URL/api/health"` sau khi đặt `WEBKEY_URL` trong shell. Sau khi bot khởi động, gửi `/services` từ Telegram ID đã cấu hình để kiểm tra cả WebKey lẫn PR.SOCIAL.

## Chạy nhiều người tự kích hoạt trên Altare

Trong Variables của app, đặt các biến dưới đây. Mỗi người tự nhập key WebKey và token PR.SOCIAL của mình trong chat riêng với bot. Khi có `TELEGRAM_ADMIN_ID` và không đặt `TELEGRAM_OWNER_ID` hay `TELEGRAM_USERS_FILE`, bot mặc định dùng chế độ tự kích hoạt. `TELEGRAM_SELF_SERVICE=1` cũng có thể bật chế độ này trực tiếp.

```dotenv
TELEGRAM_BOT_TOKEN=<token do BotFather cấp>
TELEGRAM_ADMIN_ID=<Telegram ID của quản trị viên>
WEBKEY_URL=https://cetustech-webkey.go.altare.global
TELEGRAM_SELF_SERVICE=1
TELEGRAM_QUEUE_DB=/data/telegram_queue.sqlite3
```

Nếu dùng Docker App, đặt **Data folder** thành `/data` để hồ sơ và hàng đợi còn sau khi triển khai lại. Với app GitHub đang chạy thử, có thể bỏ `TELEGRAM_QUEUE_DB` để dùng `bot-data/telegram_queue.sqlite3`. Giữ SQLite trong thư mục lưu bền chỉ tài khoản chạy bot truy cập được. File này lưu token PR.SOCIAL và key WebKey của từng người. Khi chuyển từ `TELEGRAM_USERS_FILE` sang chế độ tự kích hoạt, người dùng gửi `/activate` để tạo hồ sơ trong SQLite.

1. Người dùng mở chat riêng với bot và gửi `/start`.
2. Gửi `/activate <key_WebKey> <token_PR_SOCIAL>`. Bot kiểm tra cả hai trước khi lưu và gắn hồ sơ với Telegram ID người gửi.
3. Gửi `/services` để kiểm tra. Có thể gửi lại `/activate` để đổi thông tin, hoặc `/logout` để gỡ hồ sơ khỏi bot.

Telegram nhận tin nhắn kích hoạt như tin nhắn chat thông thường. Bot gửi yêu cầu xóa tin nhắn đó, không lặp lại thông tin xác thực trong phản hồi và tránh ghi nội dung `/activate` vào hàng đợi SQLite. Nếu bot báo xóa chưa thành công, người dùng hãy xóa tin nhắn trong Telegram. [Quyền xóa tin nhắn của bot](https://core.telegram.org/bots/api#deletemessage)

### Bảng điều khiển quản trị

Dùng `/id` để lấy Telegram ID của bạn, đặt `TELEGRAM_ADMIN_ID` trong Variables rồi triển khai lại. Từ ID đó, gửi `/admin` trong chat riêng để xem số hồ sơ, mở danh sách người dùng và khóa hoặc mở khóa từng người. Màn hình chỉ hiển thị ID và trạng thái. Quản trị viên có thể dùng màn hình ngay cả khi chưa gửi `/activate`.

Bot lưu trạng thái khóa trong SQLite và kiểm tra trước khi chạy lệnh PR.SOCIAL hoặc lưu một lần kích hoạt mới. Lệnh PR.SOCIAL đã gửi đi có thể hoàn tất trước khi khóa có hiệu lực. Sau khi mở khóa, người dùng có thể dùng lại hồ sơ đã lưu nếu key vẫn hợp lệ.

- **Gửi thông báo**: dùng `/broadcast nội dung` trong chat riêng, xem trước rồi xác nhận. Bot gửi đến các hồ sơ đang dùng bot và không bị khóa, sau đó báo số gửi thành công.
- **Phó quản trị viên**: quản trị viên chính chỉ định hoặc thay thế bằng `/admin_deputy <Telegram ID>`; thu hồi bằng `/admin_deputy off`. Phó có thể quản lý người dùng và gửi thông báo, nhưng không thể đổi quyền hoặc khóa quản trị viên. Quyền phó được lưu trong SQLite.

## Chạy nhiều người bằng hồ sơ do quản trị viên nhập

Mỗi người gửi `/id` trong chat riêng. Quản trị viên tạo hồ sơ theo Telegram ID và nhập key WebKey cùng token PR.SOCIAL của người đó trực tiếp trên VPS. Bot từ chối cấu hình dùng chung token PR.SOCIAL giữa hai ID. Mỗi lần xác nhận, PR.SOCIAL đối chiếu mã đơn, tài khoản đã nhận đơn và token của người gửi lệnh.

Tạo thư mục dữ liệu và file cấu hình bằng tài khoản sẽ chạy container.

```sh
mkdir -p bot-data
chmod 700 bot-data
umask 077
touch bot-data/users.json .env.bot
chmod 600 bot-data/users.json .env.bot
```

Trong `bot-data/users.json`, nhập Telegram ID và thông tin thật của từng người thay cho các giá trị minh họa.

```json
{
  "123456789": {
    "pr_social_api_token": "prsa_token_nguoi_1",
    "webkey_license_key": "PLUS-KEY-NGUOI1"
  },
  "987654321": {
    "pr_social_api_token": "prsa_token_nguoi_2",
    "webkey_license_key": "PRO-KEY-NGUOI2"
  }
}
```

Trong `.env.bot`, đặt các biến sau. `TELEGRAM_USERS_FILE` bật chế độ nhiều người và mỗi hồ sơ cung cấp thông tin xác thực riêng.

```dotenv
TELEGRAM_BOT_TOKEN=<token do BotFather cấp>
WEBKEY_URL=https://cetustech-webkey.go.altare.global
TELEGRAM_USERS_FILE=/data/users.json
```

Khởi động từ thư mục dự án. Nếu token đang chạy ở một bot cũ, dừng phiên đó trước. Dùng tên container mới nếu tên `prsocial-bot` đã được đăng ký trên Docker.

```sh
docker build -t prsocial-bot .
docker run -d --name prsocial-bot --restart unless-stopped --stop-timeout 90 \
  --user "$(id -u):$(id -g)" --env-file .env.bot --volume "$PWD/bot-data:/data" \
  --log-driver json-file --log-opt max-size=10m --log-opt max-file=3 prsocial-bot
docker logs --tail 50 prsocial-bot
```

Sau khi sửa `users.json` để thêm người hoặc đổi token, chạy `docker restart -t 90 prsocial-bot`. Kiểm tra bằng hai tài khoản Telegram gửi `/services` hoặc `/accounts` cùng lúc. Bot xử lý song song tối đa bốn lệnh từ các ID khác nhau và giữ thứ tự lệnh của mỗi ID.

Hàng đợi dùng SQLite trong `bot-data`. Giữ thư mục này khi cập nhật container để bot xử lý tiếp lệnh đã nhận. Nếu tiến trình bị dừng ngay sau khi PR.SOCIAL nhận một lệnh, lệnh đó có thể được thử lại khi khởi động. PR.SOCIAL giới hạn mỗi tài khoản giữ một đơn đang hoạt động. [Cách Telegram xác nhận đã nhận cập nhật](https://core.telegram.org/bots/api#getupdates)

WebKey có giới hạn mặc định 300 lượt gọi API trong 15 phút trên mỗi IP. Bot lưu kết quả xác thực tối đa 60 giây cho từng người. Khi nhiều người hoạt động liên tục cùng lúc, giới hạn của WebKey có thể làm lệnh phải đợi đến lượt xác thực tiếp theo.

## Tự động làm nhiệm vụ Instagram bằng Cookie & PR.SOCIAL API

Mở `/start` hoặc `/menu` để điều khiển trực tiếp qua nút bấm (**Bật Auto IG**, **Chạy 1 đơn**, **Đội hình IG**, **Cookie & Proxy**, **Cấu hình Auto**, **Dịch vụ & Acc PR**).

1. **Nạp tài khoản & Cookie**: Dán trực tiếp hoặc gửi file `.txt` UTF-8 (tối đa 64 KB) theo dạng `username|cookie|proxy` (mỗi dòng một tài khoản, proxy không bắt buộc). Bot tự xóa tin nhắn chứa cookie, kiểm tra tài khoản dưới API key, tự liên kết nếu cần và thực hiện Like xác minh. Bot kiểm tra lại trong nền, kể cả sau khi khởi động lại; chỉ tài khoản đã xác minh mới được nhận đơn. Xem trạng thái trong **Đội hình IG**. Nếu PR.SOCIAL báo tài khoản còn gắn trên website (`on_site`), gỡ tài khoản khỏi hồ sơ website rồi bấm **Xác minh tất cả** để kiểm tra lại ngay.
2. **Gắn Proxy**: Dán hoặc gửi file `.txt` dạng `username|proxy`, mỗi dòng 1 proxy (`ip:port`, `ip:port:user:pass`, `socks5://...`), hoặc `username|clear` để gỡ proxy.
3. **Chạy tự động**: Bấm **Bật Auto IG** (hoặc gửi `/ig_run [số_đơn]`) để worker chạy nền nhận đơn Instagram Follow/Like từ PR.SOCIAL, tự thực thi qua `ig_engine.py` (`curl_cffi` trong Docker hoặc fallback `requests`), tự xử lý xác minh `account_not_confirmed`, tự báo `/check` · `/cancel` · `/ignore`, và hiển thị đếm ngược cooldown + lỗi gần nhất trong tiến độ.
4. **Lệnh nhanh**: `/ig_run [số_đơn]`, `/ig_stop`, `/ig_auto_status`, `/ig_next`, `/ig_check [user]`, `/ig_verify [user|all]`, `/ig_accounts`, `/ig_set <follow|like|mixed> <đơn/lượt> [nghỉ_giây]`.

Nhận đơn và báo kết quả luôn dùng **PR.SOCIAL Public API v1 chính thức** (`https://api.pr.social/api/v1`: `/getOrder`, `/getOrders`, `/check`, `/report`, `/accounts/confirm`, `/ignore`, `/cancel`), không dùng API web nội bộ `https://pr.social/api/tasks/*` của `backup_v16.py`. File `backup_v16.py` chỉ là tài liệu tham khảo cho phần tự động thao tác trên Instagram.

Follow và Like dùng Instagram Web GraphQL qua HTTP, kể cả Like bài xác minh PR.SOCIAL. Bot lấy dữ liệu phiên theo từng bài viết và chỉ ghi nhận Like khi Instagram xác nhận đúng bài. Docker không cần cài Camoufox hay trình duyệt.

Bot lưu hàng chờ, cookie/proxy Instagram và hồ sơ từng người trong SQLite (`bot-data/telegram_queue.sqlite3`). Giữ thư mục `bot-data` trên ổ lưu bền khi cập nhật container.

## Kiểm thử cục bộ

```powershell
python -m unittest -v test_telegram_bot
```
