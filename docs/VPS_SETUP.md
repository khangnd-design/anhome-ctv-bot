# Cài đặt và vận hành trên VPS

Chạy **một tiến trình bot cho mỗi thư mục dữ liệu**. Hai tiến trình có thể cùng xử lý một lịch đăng hoặc tranh quyền sử dụng hồ sơ trình duyệt. Cấu hình cũ và các bài đã duyệt vẫn còn khi chuyển máy. Bật tạm dừng khẩn cấp ở máy cũ trước khi dừng và sao chép dữ liệu.

## 1. Windows VPS qua Remote Desktop

Cấu hình mục tiêu là VPS IP Việt Nam, 2 vCPU, RAM 4 GB và ổ đĩa cục bộ. Theo dõi RAM khi mở đồng thời nhiều nền tảng. Chọn múi giờ Việt Nam (UTC+7) để lịch đăng và hạn mức ngày khớp giờ làm việc.

1. Đăng nhập RDP bằng tài khoản Windows riêng cho bot. Cài Python 3.11 có trong PATH. Đặt mã nguồn tại `D:\GEMINI folder\anhome-ctv-bot`. Khi chuyển từ máy khác, tạo lại môi trường Python tại máy mới.
2. Mở PowerShell bằng tài khoản này và chạy các lệnh sau.

```powershell
Set-Location -LiteralPath 'D:\GEMINI folder\anhome-ctv-bot'
python --version
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item .env.example .env }
notepad .env
```

3. Để sử dụng ngay trong RDP, giữ các giá trị sau. Nên đặt mật khẩu quản trị cả khi dùng chung VPS với người khác.

```dotenv
APP_HOST=127.0.0.1
APP_PORT=8000
BROWSER_HEADLESS=false
IN_DOCKER=false
NOVNC_ENABLED=false
DASHBOARD_ADMIN_USERNAME=admin
```

4. Chạy `.\start.bat`. Lần đầu script tạo `.venv` rồi cài `requirements.txt` và Playwright Chromium. Nếu cài đặt gián đoạn, xem lỗi trong cửa sổ và khắc phục trước khi chạy lại. Biến môi trường của tiến trình được ưu tiên hơn `.env`.
5. Mở [Dashboard trên VPS](http://127.0.0.1:8000/). Kiểm tra các công tắc tự động, số điện thoại CTV, nhóm đích, lịch và giới hạn ngày. Tắt tự đăng trước khi thử thao tác chuẩn bị bài. **Đăng tự động ngay** có thể đăng thật. **Thao tác khác → Test thử (không đăng)** chỉ chuẩn bị nội dung trong trình soạn thảo.
6. Chạy dịch vụ 7ssCode / OpenCode trên VPS bằng cùng tài khoản Windows để dùng AI mặc định. Địa chỉ mặc định là `http://127.0.0.1:28894`, model `opencode/deepseek-v4.1-flash-free`. Để trống API Key để đọc mật khẩu local từ `service.json`; có thể đổi đường dẫn bằng `OPENCODE_SERVICE_JSON`. Muse Web, Ollama và OpenAI-Compatible vẫn chọn được trong Cài đặt. Mở trình duyệt đăng nhập Zalo, Facebook, Nhatrovn và Muse Web nếu chọn Muse. Có thể cấu hình riêng `NHATROVN_USERNAME` và `NHATROVN_PASSWORD` trong `.env`. Khi gặp CAPTCHA hoặc báo cần chú ý, kiểm tra thủ công. Tránh dùng tab của bot để làm việc khác vì bot tự đóng tab phụ.
7. Sau khi kiểm tra, dừng tiến trình bằng Ctrl+C, đợi cửa sổ trình duyệt của bot đóng rồi chạy `.\start_vps.bat`. Khi tiến trình con thoát với mã khác 0, watchdog ghi thời gian và mã lỗi vào `data\logs\watchdog.log` (xoay ở 1 MiB), chờ 5 giây rồi tăng dần 15 giây, 30 giây, 120 giây và tối đa 300 giây giữa các lần khởi động lại. Mã 0 kết thúc vòng lặp. Sau 8 lần lỗi liên tiếp watchdog dừng hẳn; lỗi cài đặt/cấu hình của `start.bat` trả mã 86 để watchdog dừng ngay. Sửa nguyên nhân rồi chạy lại `start_vps.bat`. Trước mỗi lần khởi động lại sau lỗi, watchdog dọn tiến trình Chrome/Chromium mồ côi dùng hồ sơ trong `data\browser_profiles`. Chỉ một tiến trình được chạy trên mỗi thư mục dữ liệu qua khóa `data\bot.lock`; tiến trình thứ hai thoát ngay khi khởi động.

### Tự chạy bằng Task Scheduler

Mở **Task Scheduler → Create Task**. Đặt tên riêng cho tác vụ và chọn đúng tài khoản vừa đăng nhập các trình duyệt.

| Mục | Thiết lập |
| --- | --- |
| General | Chọn **Run only when user is logged on** để nhìn thấy cửa sổ trình duyệt trong RDP. |
| Triggers | Chọn **At log on** của tài khoản bot cho chế độ có giao diện. Có thể đặt trễ 30 giây để chờ mạng. |
| Actions → Start a program | Program là `C:\Windows\System32\cmd.exe`. Arguments là `/d /c start_vps.bat`. |
| Start in | `D:\GEMINI folder\anhome-ctv-bot`, không thêm dấu ngoặc kép. |
| Settings | Bật chạy lại khi bỏ lỡ lịch, bỏ giới hạn thời gian chạy và chọn **Do not start a new instance**. |

Tắt phiên chạy thủ công trước khi chọn **Run** để kiểm tra tác vụ. Khi rời VPS, dùng **Disconnect** để giữ phiên. Kiểm tra chính sách tự đăng xuất phiên RDP ngắt kết nối. Sau khi khởi động máy, chế độ này cần đăng nhập Windows một lần.

Nếu cần chạy **ngay khi khởi động máy** trước khi đăng nhập, thay trigger bằng **At startup**, chọn **Run whether user is logged on or not**, dùng cùng tài khoản và đặt `BROWSER_HEADLESS=true`. Kiểm tra từng nền tảng sau khi khởi động lại. Phiên nền không có cửa sổ tương tác trên màn hình RDP. Khi cần quét QR hoặc xử lý xác minh, dừng tác vụ rồi mở `start.bat` trong RDP bằng cùng tài khoản. Dừng bản tương tác trước khi chạy lại tác vụ.

### Xem Dashboard từ xa

Ưu tiên RDP hoặc đường hầm riêng. Nếu cần mở cổng qua VPN, đặt `DASHBOARD_ADMIN_PASSWORD` dài, ngẫu nhiên và riêng cho bot trong `.env`. Có thể đặt thêm `DASHBOARD_SESSION_SECRET` độc lập. Giới hạn quyền đọc file cho tài khoản chạy bot.

1. Trong Windows Defender Firewall và firewall nhà cung cấp, tạo quy tắc inbound TCP cho cổng 8000, giới hạn địa chỉ nguồn theo IP quản trị trên VPN. Không mở cho mọi IP.
2. Đặt `APP_HOST` bằng IP giao diện VPN hoặc `0.0.0.0` nếu đã giới hạn firewall trên mọi giao diện. Giữ `APP_PORT=8000` và khởi động lại bằng script. Docker và mọi host ngoài `127.0.0.1`, `localhost`, `::1` đều yêu cầu mật khẩu. Dùng script để địa chỉ lắng nghe luôn khớp với cấu hình kiểm tra quyền.
3. Mở `http://<IP-VPS-trong-VPN>:8000/` qua kết nối đã mã hóa. HTTP thuần không bảo vệ mật khẩu trên Internet. Dùng cùng địa chỉ khi đăng nhập và thao tác. Sau 10 lần sai trong 5 phút, chờ hết thời hạn trước khi thử lại.

## 2. Linux VPS với Docker Compose

Cần Docker Engine và Compose. Chạy trong thư mục dự án. Tạo thư mục dữ liệu mới cho UID 1000. Nếu đã có dữ liệu, kiểm tra chủ sở hữu và quyền ghi trước khi chạy.

```bash
test -f .env || cp .env.example .env
chmod 600 .env
if [ ! -d data ]; then sudo install -d -o 1000 -g 1000 -m 700 data; fi
```

Điền `DASHBOARD_ADMIN_PASSWORD` vào `.env` trước khi khởi động. Image không cài kèm dịch vụ OpenCode. Khi chọn OpenCode, cấu hình URL dịch vụ AI mà container truy cập được cùng API Key hoặc file `service.json` được gắn vào container. Có thể chọn Muse Web trong Cài đặt. Compose đặt múi giờ `Asia/Ho_Chi_Minh`, gắn `./data:/app/data`, cấp `shm_size: 1gb` và tự khởi động lại theo `unless-stopped`. Chỉ cổng `127.0.0.1:8000` trên máy chủ được chuyển tiếp vào container.

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
docker compose logs --tail 80 bot
```

Từ máy quản trị, thay tên tài khoản và IP trong lệnh sau rồi giữ kết nối SSH mở.

```bash
ssh -N -L 8000:127.0.0.1:8000 user@VPS_IP
```

Đăng nhập [Dashboard](http://127.0.0.1:8000/) và chọn **Mở màn hình trình duyệt (noVNC)** hoặc mở [màn hình từ xa](http://127.0.0.1:8000/vnc/). Mở phiên đăng nhập nền tảng trên Dashboard để cửa sổ xuất hiện trong Xvfb. Cả HTTP và WebSocket của noVNC dùng phiên quản trị. Giữ 5900 và 6080 bên trong container. Để tắt noVNC, đổi `NOVNC_ENABLED` ở mục `environment` trong Compose thành `"0"` và tạo lại container. Giá trị Compose ghi đè `.env`.

## 3. Theo dõi, sao lưu và nâng cấp

- Kiểm tra `GET /api/health` bằng `Invoke-RestMethod http://127.0.0.1:8000/api/health` hoặc `curl -fsS http://127.0.0.1:8000/api/health`. Xem `status`, `service`, `uptime_seconds`, `scheduler_running`, `active_browsers`, `posted_today` và `max_posts_per_day`. Trình duyệt có thể bằng 0 trước lượt mở đầu tiên. Kiểm tra đăng nhập riêng trên Dashboard.
- Bot kiểm tra hộp thư mỗi 10 giây. Thư mục Messenger phụ được kiểm tra cách nhau ít nhất 45 giây. Khi Facebook đang bận đăng, bot bỏ qua lượt quét Facebook đó. Hàng đợi đăng chạy mỗi 5 phút. Đồng bộ khách chạy mỗi 15 phút. Chu kỳ giữ phiên Nhatrovn mặc định là 25 phút.
- Xem console và `data/logs/bot.log`. Log ứng dụng xoay ở 5 MiB, giữ tối đa 5 bản cũ. Log watchdog xoay ở 1 MiB và giữ một bản cũ `watchdog.log.old`. Kiểm tra riêng dung lượng hồ sơ trình duyệt và ảnh phòng. Cứ 6 giờ bot dọn ảnh tạm quá 48 giờ trong `data/images/variants` và `data/images/incoming`. Ảnh phòng nằm trong `data/images/rooms`.
- Trước khi chuyển máy hoặc nâng cấp, tạm dừng tự động hóa, tắt tác vụ/watchdog hoặc chạy `docker compose stop`. Đợi tiến trình thoát, sao lưu toàn bộ `data/` gồm SQLite và các file WAL liên quan, ảnh và hồ sơ trình duyệt. Bảo vệ bản sao lưu và lưu `.env` riêng. Khôi phục khi bot đã dừng. Giữ đường dẫn cũ nếu có thể vì DB có thể lưu đường dẫn ảnh tuyệt đối. Khi đổi hệ điều hành hoặc tài khoản, kiểm tra thumbnail và sẵn sàng đăng nhập lại.
- Với môi trường Windows có sẵn, sau khi cập nhật mã nguồn chạy `.\.venv\Scripts\python.exe -m pip install -r requirements.txt` và `.\.venv\Scripts\python.exe -m playwright install chromium`. Trên Linux chạy lại `docker compose up -d --build`. Kiểm tra health, ảnh và các trạng thái nền tảng trước khi bỏ tạm dừng.

## 4. One-time group sync

Stop the scheduler and watchdog and back up `data/` first. Run `.\.venv\Scripts\python.exe -m app.services.phongtro_club` on Windows. For Compose, stop the service with `docker compose stop bot` and run `docker compose run --rm --no-deps --entrypoint python bot -m app.services.phongtro_club`. Review the printed totals before restarting.

The local catalog adds missing FREE groups and keeps only previously configured VIP groups. Each room follows **FREE → regular → VIP**, with district matches first inside each tier. Old out-of-zone targets remain at the end with their approval status unchanged. Repeating the sync on the same data adds no duplicates. No periodic sync runs.

Live publishing can request group membership up to six times per worker per day. The counter resets on restart. A pending request, a join attempt or the daily cap delays that post by 24 hours. Dry runs never join a group or submit a post.
