# Roblox Dual-Mode Auto-Clicker (Windows / Python)

Ứng dụng CLI tự động hóa bên ngoài màn hình (chỉ chụp ảnh qua `mss` + gửi phím/chuột qua `pydirectinput`, không đọc/ghi bộ nhớ hay inject DLL) dành cho Roblox PC app.

## 2 chế độ hoạt động
- **Mode 1 (`strength`)**: Quét `strength_roi`, thấy nút tròn tím `hand_x2` thì click **1 lần** rồi nghỉ cooldown (`~0.4s`), hỗ trợ anti-AFK.
- **Mode 2 (`pet_roll`)**: FSM gồm `UNKNOWN` → `IDLE_THROW` (nhấn `E` hoặc click `throw_btn`) → `MINIGAME_TIMING` (bám vạch trắng trên thanh lực dọc + dự đoán vận tốc và nhấn **`Space`** vào `rainbow_zone`, không click chuột) → `ROLLING_FLIGHT` (click **1 lần** vào hộp quà `gift_2x` cỏ 4 lá) → tự quay về `IDLE_THROW`.

> Công cụ **không** đóng popup quảng cáo, **không** spam click nút bonus, và luôn khởi động ở trạng thái **PAUSED (OFF)** cùng `dry_run: true`.

## Cài đặt
```powershell
cd E:\code\code\ANOTHER\Tool_auto_roblox
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Chạy ứng dụng
```powershell
python main.py
```
Hoặc chạy thẳng chế độ bằng tham số:
```powershell
python main.py --mode strength --dry-run
python main.py --mode strength --live
python main.py --mode pet_roll --dry-run
python main.py --mode pet_roll --live
```

### Điều khiển toàn cục
- **`F6`** (`toggle_hotkey`): Bật / Tạm dừng (ON = tiếng beep cao, OFF = tiếng beep thấp). Khi tắt sẽ ngừng gửi input ngay và reset trạng thái FSM / buffer vận tốc.
- **`F8`** (`exit_hotkey`): Thoát ứng dụng an toàn.
- **`FAILSAFE`**: Kéo chuột về góc màn hình để dừng khẩn cấp.

## Hiệu chuẩn lại (`tools/calibrator.py`)
Chạy lại khi đổi màn hình, đổi độ phân giải DPI, hoặc chuyển giữa **Fullscreen** và **Windowed**:
```powershell
python tools/calibrator.py
```
Các bước chuẩn:
1. Mục **`[1]`**: Chốt kích thước cửa sổ Roblox chuẩn vào `config/window_profile.json`.
2. Mục **`[2]`** (nhấn `F7` khi đang ở Roblox) hoặc **`[3]`** (đếm ngược): Chụp snapshot sạch không bị VS Code che.
3. Mục **`[5]`**: Cắt template mới (`hand_x2`, `gift_2x`, `throw_btn`, `cancel_lbl`, `triple_throw_lbl`). Với 2 nút tròn (`hand_x2`, `gift_2x`), bật **circular inner mask** để bỏ 4 góc nền và vòng viền đếm ngược.
4. Mục **`[4]`**: Khoanh các ROI tỷ lệ `0.0 -> 1.0`:
   - `strength_roi`: vùng an toàn né `STOP` / `SHOP` / `x2 Strength` / popup quảng cáo.
   - `flight_roi`: vùng an toàn né `TRIPLE THROW` / `DETAILS`.
   - `bar_roi`: ôm trọn **toàn bộ thanh lực dọc** (nới nhẹ 2 bên mép cho vạch trắng nhô ra).
   - `rainbow_zone`: dải rainbow ở đỉnh thanh (phải nằm trọn bên trong `bar_roi`).
   - `throw_roi`, `cancel_roi`: phải lớn hơn kích thước ảnh mẫu tương ứng tối thiểu 20–30px mỗi chiều.
5. Mục **`[7]`** / **`[8]`**: Kiểm tra trạng thái và xem trước ROI đè lên snapshot.

*(Gợi ý kiểm tra nhanh `dry_run`: `python tools/test_core.py --snapshot` hoặc `python tools/test_core.py`.)*

## Ý nghĩa tham số chính trong `config/settings.json`

| Nhóm / Tham số | Ý nghĩa |
| --- | --- |
| `dry_run` | `true`: chỉ ghi log, không gửi click/phím thật. `false`: thao tác thật. |
| `toggle_hotkey` / `exit_hotkey` | Phím nóng toàn cục (`f6` bật/tắt, `f8` thoát). |
| `hotkey_debounce_s` | Chống nhấn đúp phím nóng (`0.3s`). |
| `capture.size_tolerance_px` | Sai số kích thước cửa sổ cho phép trước khi cảnh báo lệch chuẩn. |
| `input.failsafe` | Bật `pydirectinput.FAILSAFE` (đưa chuột về góc màn hình để dừng). |
| `input.click_hold_ms_min/max` | Thời gian giữ chuột trái mỗi lần click (`50–90ms`). |
| `anti_afk.enabled` / `idle_seconds` | Nhấn `space` nhẹ 1 lần sau `720s` (12 phút) không thao tác; chỉ chạy ở Mode 1 / `IDLE_THROW`. |
| `templates.<name>.threshold` | Ngưỡng điểm khớp (`0.0 -> 1.0`). Tăng nếu nhận nhầm, giảm nhẹ nếu bỏ sót. |
| `templates.<name>.scales` | Các tỷ lệ scale nhẹ (ví dụ `[0.95, 1.0, 1.05]`). |
| `templates.<name>.search_scale` | Tỷ lệ thu nhỏ khi quét ROI rộng (`0.5` giúp tăng tốc gấp ~6–8 lần mà vẫn giữ tọa độ click chính xác). |
| `modes.strength.scan_interval_s` | Chu kỳ quét Mode 1 (`~0.15s`). |
| `modes.pet_roll.throw_method` | `"key_e"` (mặc định, nhấn phím `e`) hoặc `"click"` (click `throw_btn`). |
| `modes.pet_roll.flight_scan_interval_s` | Chu kỳ quét `gift_2x` khi đang bay (`~0.12s`). |
| `modes.pet_roll.flight_timeout_s` | Timeout an toàn tự quay về `UNKNOWN` (`90s`). |
| `minigame.lead_time_ms` | Bù độ trễ trước khi nhấn `Space`. Vạch dừng quá cao → **tăng** (+5~10ms); quá thấp → **giảm** (-5~10ms). |
| `minigame.min_samples` / `sample_buffer_size` | Số mẫu hợp lệ đi lên liên tiếp trước khi tính vận tốc OLS. |
| `minigame.dedupe_static_frames` | Loại mẫu trùng khi tần số chụp (`~144 Hz`) cao hơn FPS game (`~60 Hz`) để tránh giật vận tốc. |
| `minigame.allow_blind_coast` | Cho phép ngoại suy ngắn qua vùng mù ngay trước đỉnh thanh lực (`blind_coast_max_s`). |
| `minigame.debug_recorder` | Xuất CSV + snapshot `trigger_*.png` / `gap_miss_*.png` vào `logs/minigame_debug/`. |

## Lưu ý khi treo dài hạn (30+ phút)
1. Khi đã căn chỉnh ổn định `lead_time_ms`, đặt `"debug_recorder": false` trong `config/settings.json` để tránh đầy thư mục `logs/minigame_debug/`.
2. Không kéo thay đổi kích thước cửa sổ Roblox sau khi chốt `window_profile.json` (nếu Alt-Tab hoặc thu nhỏ, tool sẽ tự tạm chờ và bỏ qua gửi input).
3. Nếu phím nóng `F6`/`F8` không ăn khi đang trong Roblox, hãy chạy PowerShell bằng quyền **Run as Administrator**.
4. Log hoạt động được lưu tại `logs/strength_mode.log` và `logs/pet_roll_mode.log`.
