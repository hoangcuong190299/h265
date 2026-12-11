# HEVC Cloud Build — V3.4.4
Đây là bộ mã nguồn rút gọn + workflow, KHÔNG phải DLL/DEB đã build.
Chỉ đưa các tệp cần build lên kho GitHub Private do bạn sở hữu.
1. Tạo repository Private trên https://github.com/new, chọn Add a README.
2. Giải nén, upload toàn bộ nội dung (giữ nguyên thư mục). Kiểm tra .github/workflows/build-hevc.yml tồn tại trên GitHub; nếu upload trình duyệt bỏ qua thư mục chấm, tạo tệp qua Add file > Create new file với đúng đường dẫn .github/workflows/build-hevc.yml và dán nội dung từ file đó.
3. Actions > Build iOS One Manager HEVC > Run workflow. Hai job chạy độc lập. Kiểm tra giới hạn phút/chi phí của tài khoản trước khi chạy.
4. Nếu cả hai xanh, tải HEVC-Windows-x64 và HEVC-iPhone-DEB trong Artifacts. Nếu lỗi, tải Windows-build-log hoặc copy log job iPhone. Không cài tệp từ job thất bại.
5. Đóng IOS One Manager V3.4.4, đổi tên native_runtime thành native_runtime.backup (không ghi đè bản sao lưu có sẵn), đặt nguyên thư mục native_runtime mới vào cùng vị trí. Kiểm tra đủ DLL FFmpeg cùng bộ.
6. Gói iPhone: chép các DEB mới vào đúng installers/ioscpy/rootless và rootful, đồng thời dùng manifest.json mới (đã giữ checksum cũ trong bản V3.4.4). Không xóa DEB H.264 cũ. Thử cài trên một iPhone 7 trước, với Dopamine dùng rootless. Giữ bản sao ứng dụng và gói cũ để rollback.
7. Chạy Utilities/Video/Test_Native_HEVC.cmd trong app gốc để xác nhận CPU/GPU thật. Runner cloud thường không có GPU tương thích; GPU FAIL trên cloud không xác nhận GPU máy bạn lỗi. Chọn H.265 và kiểm tra log codec/backend thực.
Workflow chưa được chạy trên GitHub từ phiên chat này. Có thể cần điều chỉnh toolchain/SDK hoặc source khi build thực tế. Các nguồn SDK/FFmpeg tải từ Theos và BtbN công khai; FFmpeg latest có thể thay đổi, hash được ghi lại. Không upload API key, dữ liệu cá nhân hoặc mã nguồn app không liên quan.
