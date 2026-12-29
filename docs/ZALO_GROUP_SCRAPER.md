# Luồng quét group Zalo nguồn

## Cấu hình và trạng thái

- Dashboard Bước 1 có công tắc quét, chu kỳ và lựa chọn từng group.
- Mặc định quét mỗi 15 phút, bật Sài Gòn và Hà Nội, tắt Thủ Đức & Bình Dương cùng group hỏi đáp.
- Nút Quét group Zalo ngay gọi POST /api/zalo/scrape-groups-now và sử dụng cấu hình đã lưu.
- Nút quét ngay bỏ qua chu kỳ cùng công tắc quét tự động. Nút vẫn tôn trọng tạm dừng khẩn cấp và danh sách group đã bật.
- Tin nhắn và ảnh được đọc trong cùng lock với inbox và gửi Zalo. Worker nguồn không có thao tác gửi tin nhắn, reaction hoặc đăng Facebook.

## Xử lý bài và ảnh

Separator chỉ chứa emoji hoặc ký tự trang trí chia các block. Mỗi block có thể bắt đầu bằng ảnh hoặc caption. Khi không có separator, bộ tách dùng thứ tự ảnh/caption đầu block. Nếu nhiều bài chuyển thứ tự mà hoàn toàn thiếu ranh giới, việc gán ảnh vẫn có thể mơ hồ.

Lần đầu chỉ nhập tối đa 15 bài mới nhất đang đọc được. Backlog cũ được ghi dấu bỏ qua. Các lần sau dùng fingerprint gồm group nguồn và caption chuẩn hóa Unicode/khoảng trắng để chống trùng qua restart. Xóa Room/PostQueue không xóa lịch sử fingerprint.

Ảnh được tải từ blob của Zalo Web hoặc HTTPS trên CDN Zalo. Không theo redirect sang host khác. Ảnh được giải mã và lọc screenshot trước khi ghi vào thư mục phòng. Ảnh hợp lệ được tạo biến thể JPEG theo pipeline hiện có. Screenshot bị loại không làm mất các ảnh phòng khác cùng bài. Bài chỉ có screenshot sẽ chưa được nhập.

Bộ lọc dùng Pillow, kết hợp vùng trắng phẳng, vùng xanh UI và nhiều nét chữ nhỏ. Bộ lọc đã được đối chiếu trên vùng screenshot cùng hai ảnh phòng trong ảnh người dùng cung cấp. Đây là nhận diện thị giác có ngưỡng, có thể bỏ lọt screenshot đổi màu, mờ hoặc cắt quá sát. Không có OCR/API ngoài mới.

Caption giữ nguyên bản nguồn trong raw_caption. Bản sử dụng đăng bài thay SĐT/tên CTV theo cấu hình, bổ sung số điện thoại nếu thiếu, đọc các giá như 2,990K, 3tr490k và 5tr790.

## Hết phòng và định tuyến

Reaction phẫn nộ chỉ được đọc từ phần tổng hợp reaction đang hiển thị. Toolbar chọn reaction và phần tử cha ẩn được loại.

Reply báo hết phòng ưu tiên ID gốc và các alias ID đã lưu. Fallback dùng URL ảnh hoặc snippet có nghĩa. Hash byte ảnh hỗ trợ trường hợp URL blob đổi sau reload. Chỉ đánh dấu khi khớp duy nhất trong cùng group. Thumbnail bị nén hoặc đổi kích thước sẽ cần ID/URL/snippet để khớp. Tin ngắn không quote và câu phủ định/câu hỏi không tự đánh dấu phòng.

Phòng đã nhập được chuyển sold_out. Các PostQueue chưa đăng chuyển skipped, bài posted giữ nguyên. Bài chưa nhập cũng được lưu dấu bỏ qua để không xuất hiện trở lại khi reply rời khung nhìn.

Nguồn Sài Gòn dùng group_router vùng sai_gon, Hà Nội dùng ha_noi và Thủ Đức & Bình Dương dùng thu_duc_binh_duong. Chọn toàn bộ group khớp, không ép sang nhóm không rõ khu vực. PostQueue tạo trạng thái approved. Khi chưa có nhóm khớp, giữ bản nháp không có đích và lịch để xuất hiện ở Bước 1.

Lịch đăng dùng giờ vàng khi bật. Các kiểm tra cờ tự đăng, tạm dừng, trạng thái nền tảng và giới hạn ngày vẫn nằm ở publisher. Luồng quét không bật bất kỳ cờ gửi/đăng nào.

## Kết quả khảo sát chỉ đọc

Đã dùng profile Zalo Web của dự án để mở cả hai group bằng tìm kiếm. Không gửi tin nhắn, không mở menu reaction và không tham gia nhóm qua link.

Ở Sài Gòn, tiêu đề thật là KHU SÀI GÒN kèm emoji cam. Các selector đã quan sát gồm #header, .header-title, #messageView, #messageViewContainer .transform-gpu, [data-component="bubble-message"], [data-component="message-content-view"], [data-component="message-text-content"], img.zimg-el và data-qid. Album có nhiều ảnh trong một bubble. Ảnh có URL blob và kích thước tự nhiên tới 1024 pixel. Có separator hình máy bay xen dãy dấu bằng. Video preview có vùng video-message riêng và được loại khỏi ảnh bài đăng.

Ở Hà Nội, profile Web tại thời điểm khảo sát chỉ hiển thị onboarding cùng thông báo tham gia khi cuộn tới đầu. Ảnh người dùng cung cấp từ Zalo PC xác nhận có lịch sử bài mẫu cũ. Theo chỉ định của người dùng, adapter dùng chung khung Sài Gòn cho Hà Nội. Chưa xác nhận được bài Hà Nội cũ bằng DOM trong profile Web này.

Chưa thấy mẫu reaction phẫn nộ hoặc quote báo hết trong phần DOM thật đã tải. Selector dự phòng nằm ở config/selectors.yaml, được kiểm chứng bằng Playwright DOM tests. Không báo các mẫu này là đã xác nhận trực tiếp trên live DOM.

## Migration và kiểm chứng

Migration bổ sung cột cấu hình, source_region và các bảng zalo_group_imports, zalo_group_scans. Không thay target_fb_groups_json. Test migration chạy hai lần và giữ nguyên 140 nhóm đích cùng Room cũ.

Các test nằm trong tests/test_zalo_group_parser.py, tests/test_zalo_image_filter.py, tests/test_zalo_group_scraper.py, tests/test_zalo_group_dashboard.py và tests/test_facebook_auto_publish_guard.py. Chạy compileall và toàn bộ pytest với -W error trước khi triển khai.

## Danh sách file trong lần nâng cấp

Các file được sửa gồm app/db/models.py, app/db/database.py, app/main.py, app/scheduler.py, app/workers/browser_manager.py, app/workers/zalo_worker.py, app/workers/facebook_worker.py, app/web/templates/dashboard.html và config/selectors.yaml.

Các file được tạo gồm app/services/zalo_group_config.py, app/services/zalo_group_parser.py, app/services/zalo_image_filter.py, app/workers/zalo_group_worker.py, tests/test_zalo_group_parser.py, tests/test_zalo_image_filter.py, tests/test_zalo_group_scraper.py, tests/test_zalo_group_dashboard.py, tests/test_facebook_auto_publish_guard.py cùng tài liệu này.

Trong phiên kiểm thử, hai cờ auto_post_groups và auto_reply_fb_messenger được đặt về 0 để tránh gửi/đăng thật. Kiểm tra cuối xác nhận cấu hình vẫn giữ 140 group Facebook, auto_scrape_zalo_groups bằng 1, chu kỳ bằng 15 và PRAGMA integrity_check trả ok. Không tự bật lại hai cờ gửi/đăng.
