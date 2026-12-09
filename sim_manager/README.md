# SIM Manager – phần mềm quản lý SIM số đẹp (MVP)

Ứng dụng web Flask + SQLite dành cho công ty chủ quản và hai đại lý. Có phân quyền dữ liệu theo đại lý, cấp SIM theo đợt/kỳ, đại lý ghi nhận SIM bán, lưu khách hàng, tính hoa hồng theo tỷ lệ cấu hình, ghi nhận đặt cọc/phí vận hành, báo cáo và xuất CSV mở được bằng Excel.

## Chạy trên Windows
1. Cài Python 3.10 trở lên.
2. Giải nén thư mục dự án.
3. Mở CMD/PowerShell tại thư mục `sim_manager`.
4. Chạy:
   ```powershell
   py -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   python app.py
   ```
5. Mở `http://127.0.0.1:5000`.

## Chạy kiểm thử
Tại thư mục `sim_manager`, sau khi `pip install -r requirements.txt`: `python -m unittest discover -s tests -v`.

## Tài khoản demo
- Công ty: `admin` / `admin123@`
- Đại lý 01: `daily01` / `Daily01@123`
- Đại lý 02: `daily02` / `Daily02@123`

**Đổi mật khẩu và SECRET_KEY trước khi triển khai thật.** Tài khoản demo chỉ để kiểm thử ban đầu.

## Luồng sử dụng
1. Đăng nhập admin, vào Kho SIM và thêm SIM vào kho (hoặc nhập số SIM mới trực tiếp ở màn hình cấp đợt).
2. Vào Đợt cấp SIM, chọn đại lý, kỳ, ngày cấp rồi **chọn file danh sách SIM** (Excel `.xlsx` hoặc `.csv`) và/hoặc dán số SIM (mỗi số một dòng). SIM mới được tạo và gán; SIM đã tồn tại chỉ được cấp nếu đang ở trạng thái `in_stock`.
   - File: dòng tiêu đề tùy chọn với các cột `Số SIM`, `Giá cam kết`, `Giá niêm yết`, `Ghi chú` (chỉ cột Số SIM bắt buộc; tải file mẫu ngay trên màn hình). Không có tiêu đề thì cột 1 là số SIM, cột 2 là giá cam kết.
   - Số 9 chữ số không có 0 đầu (Excel tự bỏ số 0) được thêm lại số 0. File có dòng sai thì cả đợt không được tạo và báo rõ số dòng lỗi.
   - Bấm mã đợt để xem danh sách SIM của đợt đó. Mỗi đại lý chỉ thấy đợt/SIM của mình, công ty thấy tất cả.
3. Đại lý đăng nhập, chỉ thấy SIM được cấp cho mình; mở SIM và chọn “Ghi nhận bán”, nhập khách hàng và giá bán. Khi SIM đã được kích hoạt, bấm “Đánh dấu đã kích hoạt” (lưu ngày giờ kích hoạt); SIM đã kích hoạt vẫn được tính là đã bán trong mọi thống kê. Ghi nhầm thì admin bấm “Hủy kích hoạt” để đưa SIM về “Đã bán”. Trạng thái SIM hiển thị bằng tiếng Việt: Trong kho → Đã cấp → Đã bán → Đã kích hoạt. Tổng quan và Đợt cấp SIM của đại lý hiển thị số đã bán, số còn lại và giá cam kết (đã bán / còn lại).
4. Quản lý đại lý: thêm, sửa (cả tên), ngừng hoạt động/kích hoạt lại, xóa đại lý. Chỉ xóa được đại lý chưa có dữ liệu; đại lý đã có SIM/tài khoản/giao dịch thì dùng “Ngừng” (tài khoản của đại lý đó không đăng nhập được, không nhận đợt cấp mới, lịch sử được giữ). Bấm tên đại lý để **theo dõi**: SIM được cấp/đã bán/còn lại, doanh thu, hoa hồng, giá cam kết, từng đợt cấp, SIM đã bán, tài chính, tài khoản và hoạt động gần đây.
5. Công ty cấu hình tỷ lệ hoa hồng tại trang theo dõi đại lý. Hoa hồng mỗi SIM được tính bằng giá bán × tỷ lệ %.
6. Công ty ghi nhận đặt cọc/phí vận hành trong mục Tài chính. Có thể xuất CSV tương thích Excel.

## Ghi chú phạm vi và bảo mật
- Truy vấn SIM/khách hàng/đợt/báo cáo được giới hạn theo `agency_id` ở phía máy chủ; không dựa vào việc ẩn giao diện.
- Đây là MVP khởi đầu, chưa phải bản production. Trước khi đưa lên Internet cần bổ sung HTTPS, CSRF protection, giới hạn đăng nhập, quy trình đổi/reset mật khẩu, sao lưu tự động, quản lý phiên và kiểm thử bảo mật độc lập.
- Dữ liệu khách hàng/CCCD là dữ liệu cá nhân. Chỉ thu thập trường cần thiết, giới hạn người truy cập, quy định thời hạn lưu trữ và tuân thủ pháp luật bảo vệ dữ liệu cá nhân.
- Xuất báo cáo hiện dùng CSV UTF-8 BOM để Excel mở tiếng Việt tốt; có thể nâng cấp thành XLSX ở giai đoạn tiếp theo.
- Trường hoa hồng đang tính theo tỷ lệ phần trăm doanh thu SIM. Nếu thỏa thuận thực tế là chia 2/3 hoa hồng nhà mạng trả, cần bổ sung số hoa hồng nhà mạng theo từng SIM/kỳ và quy tắc chia riêng; không nên mặc định đó là 66,67% giá bán SIM.

## Chạy production tham khảo
Cài dependencies rồi chạy:
```bash
waitress-serve --host=0.0.0.0 --port=5000 app:app
```
Đặt biến môi trường `SECRET_KEY` đủ mạnh và `SIM_DB` trỏ tới nơi lưu DB bền vững. Nên đặt sau reverse proxy có HTTPS.
