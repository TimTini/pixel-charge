# pixel-charge

Điều khiển sạc Pixel 1 (Android 10) qua ADB và module relay trên ESP32-S3.

## Yêu cầu

- Pixel 1, Android 10
- macOS hoặc Linux
- Python 3.9, chỉ thư viện chuẩn
- USB debugging đã ủy quyền trên máy
- WiFi tin cậy, cô lập
- Cáp USB dữ liệu để bootstrap
- `adb` (đường dẫn tuyệt đối tới file thực thi)
- ESP32-S3 N16R8 DevKitC-1, Native USB Serial/JTAG
- PlatformIO
- Module relay tương thích 3.3 V, GPIO4 active-low (không dùng cuộn dây trần)

## An toàn

- Listener `adb tcpip 5555` cổ điển vẫn bật khi client ngắt kết nối. Không bao giờ phơi listener này ra ngoài.
- `work/adb-wifi.json` là dữ liệu riêng tư. Không chia sẻ, không đưa vào bản công khai.
- Chỉ chuyển mạch NO–COM trên đường 5 V USB VBUS đã kiểm chứng. Giữ mass chung và dữ liệu USB nguyên vẹn.
- ESP được cấp nguồn riêng.
- Ngắt nguồn trước khi đấu dây.
- Dùng đồng hồ đo để kiểm tra mạch trước khi gắn điện thoại.
- Không dùng PD. Không dùng nguồn lưới.

## Firmware

```bash
cd firmware
pio run
```

## Chạy

Đặt biến chung, rồi chạy:

```bash
python3 charge.py --port "$RELAY_PORT" --serial "$PIXEL_SERIAL" --adb-wifi --adb "$ADB"
```

- `RELAY_PORT`: cổng serial của ESP
- `PIXEL_SERIAL`: serial của Pixel
- `ADB`: đường dẫn tuyệt đối tới file thực thi `adb`

## Hành vi

- Cache và xác minh serial.
- Khôi phục USB lúc khởi động, rồi lại sau sự cố kéo dài 1800 giây.
- Poll mỗi 600 giây.
- Ngắt target ngay sau khi dùng.
- Bật sạc khi pin ≤ 10, tắt khi pin ≥ 80. Pin có thể vượt ngưỡng.
- Khi đang sạc, lệnh Serial ON được gia hạn mỗi 10 giây. Firmware giữ lease 45 giây.

## Kiểm thử

```bash
python3 -B -m unittest -q
```

## Tự khởi động trên macOS

Dùng bản sao của [mẫu LaunchDaemon](launchd/local.pixel-charge.plist.example). Thay các trường trong dấu gạch dưới bằng tài khoản chạy dịch vụ, thư mục nhà, thư mục dự án, đường dẫn adb, cổng serial và serial Pixel. Dùng đường dẫn tuyệt đối. Tạo thư mục `work/logs` cho tài khoản này và chạy thử thủ công trước khi cài. Dừng bản thủ công trước khi nạp dịch vụ.

Lưu bản đã điền tại `launchd/local.pixel-charge.plist`. Từ thư mục gốc dự án, chạy các lệnh sau cho lần cài đầu tiên.

```bash
plutil -lint launchd/local.pixel-charge.plist &&
sudo install -o root -g wheel -m 644 launchd/local.pixel-charge.plist /Library/LaunchDaemons/local.pixel-charge.plist &&
sudo launchctl bootstrap system /Library/LaunchDaemons/local.pixel-charge.plist
```

Dừng bằng `sudo launchctl bootout system/local.pixel-charge`. Khi Mac ngủ, script tạm ngừng và ESP32 tự ngắt sau khi hết thời hạn giữ relay.
