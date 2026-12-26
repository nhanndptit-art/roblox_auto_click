"""Interactive calibration tool for Roblox dual-mode auto-clicker.

Captures fresh snapshots of the exact "Roblox" window (without VS Code covering it),
saves window dimensions to config/window_profile.json, lets the user drag-select
normalized ROIs (0.0 -> 1.0) and template crops, and provides an interactive
circular inner mask editor to remove 4 background corners and countdown rings.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Must be called before any GUI, window query, or screen capture APIs.
if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.json"
DEFAULT_PROFILE_PATH = PROJECT_ROOT / "config" / "window_profile.json"

ROI_COLORS = [
    (0, 255, 0),
    (255, 190, 0),
    (0, 165, 255),
    (255, 0, 255),
    (0, 255, 255),
    (120, 255, 120),
    (255, 100, 100),
]


def load_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def rel_path_str(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def play_beep_async(freq_hz: int, duration_ms: int, enabled: bool = True) -> None:
    if not enabled or sys.platform != "win32":
        return

    def _beep() -> None:
        try:
            import winsound

            winsound.Beep(max(37, min(32767, int(freq_hz))), max(10, int(duration_ms)))
        except Exception:
            pass

    threading.Thread(target=_beep, daemon=True).start()


def require_deps(names: List[str]) -> Dict[str, Any]:
    loaded: Dict[str, Any] = {}
    missing: List[str] = []
    import_map = {
        "cv2": "opencv-python",
        "numpy": "numpy",
        "mss": "mss",
        "pygetwindow": "pygetwindow",
        "keyboard": "keyboard",
    }
    for name in names:
        try:
            loaded[name] = __import__(name)
        except ImportError:
            missing.append(import_map.get(name, name))
    if missing:
        print(f"[LỖI] Thiếu thư viện bắt buộc: {', '.join(missing)}")
        print("Hãy cài đặt bằng lệnh: pip install -r requirements.txt")
        raise RuntimeError(f"Thiếu thư viện: {', '.join(missing)}")
    return loaded


_USER32_CACHE: Any = None


def _setup_win32_api() -> Any:
    """Return an isolated WinDLL('user32') instance so ctypes.windll.user32 is not mutated.

    Mutating argtypes on the shared ctypes.windll.user32 singleton breaks pygetwindow,
    which passes its own RECT structure to GetWindowRect.
    """
    global _USER32_CACHE
    if _USER32_CACHE is not None:
        return _USER32_CACHE
    user32 = ctypes.WinDLL("user32")
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    _USER32_CACHE = user32
    return user32


def get_primary_screen_size() -> Tuple[int, int]:
    if sys.platform != "win32":
        return 1920, 1080
    user32 = _setup_win32_api()
    w = int(user32.GetSystemMetrics(0))
    h = int(user32.GetSystemMetrics(1))
    return max(640, w), max(480, h)


def find_exact_window(title: str) -> Optional[Dict[str, Any]]:
    """Find window with exact title match and return client + outer rects in physical pixels."""
    if sys.platform != "win32":
        print("[LỖI] Chỉ hỗ trợ phát hiện cửa sổ Roblox trên Windows.")
        return None

    deps = require_deps(["pygetwindow", "mss"])
    gw = deps["pygetwindow"]
    mss = deps["mss"]
    user32 = _setup_win32_api()

    candidates = [w for w in gw.getWindowsWithTitle(title) if w.title == title]
    if not candidates:
        return None

    valid_infos: List[Dict[str, Any]] = []
    for win in candidates:
        hwnd = wintypes.HWND(int(win._hWnd))
        if not user32.IsWindowVisible(hwnd):
            continue
        if user32.IsIconic(hwnd):
            continue

        client_rc = wintypes.RECT()
        pt = wintypes.POINT(0, 0)
        outer_rc = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(client_rc)):
            continue
        if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
            continue
        user32.GetWindowRect(hwnd, ctypes.byref(outer_rc))

        cw = int(client_rc.right - client_rc.left)
        ch = int(client_rc.bottom - client_rc.top)
        if cw <= 0 or ch <= 0:
            continue

        client_dict = {
            "left": int(pt.x),
            "top": int(pt.y),
            "width": cw,
            "height": ch,
        }
        outer_dict = {
            "left": int(outer_rc.left),
            "top": int(outer_rc.top),
            "width": int(outer_rc.right - outer_rc.left),
            "height": int(outer_rc.bottom - outer_rc.top),
        }

        valid_infos.append(
            {
                "title": win.title,
                "hwnd": int(win._hWnd),
                "client": client_dict,
                "window": outer_dict,
            }
        )

    if not valid_infos:
        print(f"[CẢNH BÁO] Tìm thấy cửa sổ '{title}', nhưng đang bị thu nhỏ hoặc ẩn.")
        return None

    if len(valid_infos) > 1:
        print(f"[CẢNH BÁO] Có {len(valid_infos)} cửa sổ tên '{title}'. Sẽ chọn cửa sổ có vùng nội dung lớn nhất.")
        valid_infos.sort(key=lambda i: i["client"]["width"] * i["client"]["height"], reverse=True)

    info = valid_infos[0]
    c = info["client"]
    cx = c["left"] + c["width"] // 2
    cy = c["top"] + c["height"] // 2

    matched_monitor = None
    with mss.mss() as sct:
        for mon in sct.monitors[1:]:
            if mon["left"] <= cx < mon["left"] + mon["width"] and mon["top"] <= cy < mon["top"] + mon["height"]:
                matched_monitor = {
                    "left": int(mon["left"]),
                    "top": int(mon["top"]),
                    "width": int(mon["width"]),
                    "height": int(mon["height"]),
                }
                break
        if matched_monitor is None and len(sct.monitors) > 1:
            mon = sct.monitors[1]
            matched_monitor = {
                "left": int(mon["left"]),
                "top": int(mon["top"]),
                "width": int(mon["width"]),
                "height": int(mon["height"]),
            }

    mode = "windowed"
    if matched_monitor is not None:
        if (
            abs(c["width"] - matched_monitor["width"]) <= 2
            and abs(c["height"] - matched_monitor["height"]) <= 2
            and abs(c["left"] - matched_monitor["left"]) <= 2
            and abs(c["top"] - matched_monitor["top"]) <= 2
        ):
            mode = "fullscreen"

    info["monitor"] = matched_monitor
    info["mode"] = mode
    info["dpi_aware"] = True
    return info


def get_profile_path(settings: Dict[str, Any]) -> Path:
    raw = settings.get("window_profile_path", "config/window_profile.json")
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


def get_snapshot_path(settings: Dict[str, Any]) -> Path:
    raw = settings.get("calibrator", {}).get("last_snapshot_path", "assets/raw/_last_snapshot.png")
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


def save_window_profile(settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    title = settings.get("window_title", "Roblox")
    info = find_exact_window(title)
    if info is None:
        print(f"[LỖI] Không tìm thấy cửa sổ đang mở (không thu nhỏ) có tên chính xác '{title}'.")
        return None

    profile = {
        "title": info["title"],
        "mode": info["mode"],
        "client": info["client"],
        "window": info["window"],
        "monitor": info["monitor"],
        "dpi_aware": info["dpi_aware"],
        "saved_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }
    profile_path = get_profile_path(settings)
    save_json(profile_path, profile)
    c = profile["client"]
    mode_vi = "Toàn màn hình (fullscreen)" if profile["mode"] == "fullscreen" else "Cửa sổ (windowed)"
    print(f"[OK] Đã lưu cấu hình cửa sổ -> {rel_path_str(profile_path)}")
    print(
        f"     Title='{profile['title']}' | Chế độ={mode_vi} | "
        f"Vùng game={c['width']}x{c['height']} tại ({c['left']}, {c['top']})"
    )
    return profile


def check_profile_mismatch(settings: Dict[str, Any], info: Dict[str, Any]) -> None:
    profile_path = get_profile_path(settings)
    if not profile_path.exists():
        print("[THÔNG TIN] Chưa có window_profile.json. Tự động lưu kích thước cửa sổ hiện tại.")
        profile = {
            "title": info["title"],
            "mode": info["mode"],
            "client": info["client"],
            "window": info["window"],
            "monitor": info["monitor"],
            "dpi_aware": info["dpi_aware"],
            "saved_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        }
        save_json(profile_path, profile)
        return

    tol = int(settings.get("capture", {}).get("size_tolerance_px", 2))
    profile = load_json(profile_path)
    pc = profile.get("client", {})
    cc = info["client"]
    if abs(int(pc.get("width", 0)) - cc["width"]) > tol or abs(int(pc.get("height", 0)) - cc["height"]) > tol:
        print(
            f"[CẢNH BÁO] Kích thước cửa sổ lệch so với window_profile.json: "
            f"đã lưu={pc.get('width')}x{pc.get('height')} ({profile.get('mode')}), "
            f"hiện tại={cc['width']}x{cc['height']} ({info['mode']})."
        )
        print("           Chọn mục [1] để cập nhật window_profile.json nếu bạn cố ý đổi chế độ/kích thước.")


def grab_roblox_snapshot(settings: Dict[str, Any], use_hotkey: bool) -> Optional[Path]:
    deps = require_deps(["mss", "numpy", "cv2", "keyboard"])
    mss = deps["mss"]
    np = deps["numpy"]
    cv2 = deps["cv2"]
    keyboard = deps["keyboard"]

    cal_cfg = settings.get("calibrator", {})
    beep_cfg = settings.get("beep", {})
    beep_on = bool(beep_cfg.get("enabled", True))
    on_freq = int(beep_cfg.get("on_freq_hz", 1000))
    off_freq = int(beep_cfg.get("off_freq_hz", 500))
    title = settings.get("window_title", "Roblox")

    if use_hotkey:
        hotkey = str(cal_cfg.get("snapshot_hotkey", "f7")).strip().lower()
        triggered = threading.Event()

        def _on_hotkey() -> None:
            triggered.set()

        print(f"\n[CHỜ] Hãy chuyển sang cửa sổ '{title}' (đảm bảo không bị che), rồi nhấn [{hotkey.upper()}].")
        print("      Nhấn Ctrl+C trong terminal này để hủy.")
        hook = keyboard.add_hotkey(hotkey, _on_hotkey, suppress=False)
        try:
            while not triggered.is_set():
                time.sleep(0.05)
        except KeyboardInterrupt:
            print("\n[ĐÃ HỦY] Đã hủy chụp ảnh màn hình.")
            return None
        finally:
            try:
                keyboard.remove_hotkey(hook)
            except Exception:
                pass
        # Small settle delay after hotkey press.
        time.sleep(0.08)
    else:
        countdown = max(1, int(cal_cfg.get("countdown_seconds", 3)))
        print(f"\n[ĐẾM NGƯỢC] Hãy chuyển sang cửa sổ '{title}' ngay. Sẽ chụp sau {countdown} giây...")
        for sec in range(countdown, 0, -1):
            print(f"  {sec}...")
            play_beep_async(off_freq, 60, beep_on)
            time.sleep(1.0)

    info = find_exact_window(title)
    if info is None:
        print(f"[LỖI] Không tìm thấy cửa sổ '{title}' hoặc đang bị thu nhỏ tại thời điểm chụp.")
        return None

    check_profile_mismatch(settings, info)
    region = info["client"]
    with mss.mss() as sct:
        raw = sct.grab(region)
        frame_bgra = np.array(raw, dtype=np.uint8)
        frame_bgr = cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2BGR)

    if frame_bgr.size == 0:
        print("[LỖI] Ảnh chụp bị rỗng.")
        return None

    snap_path = get_snapshot_path(settings)
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(snap_path), frame_bgr):
        print(f"[LỖI] Không thể lưu ảnh snapshot vào {snap_path}")
        return None

    play_beep_async(on_freq, 120, beep_on)
    h, w = frame_bgr.shape[:2]
    print(f"[OK] Đã lưu snapshot -> {rel_path_str(snap_path)} ({w}x{h}, chế độ={info['mode']})")
    return snap_path


def _compute_display_scale(
    img_w: int,
    img_h: int,
    max_screen_ratio: float,
    min_preview_px: int,
    allow_upscale: bool = False,
) -> float:
    scr_w, scr_h = get_primary_screen_size()
    max_w = max(400.0, scr_w * max_screen_ratio)
    max_h = max(300.0, scr_h * max_screen_ratio)
    fit_scale = min(max_w / max(1, img_w), max_h / max(1, img_h))
    if not allow_upscale:
        return min(1.0, fit_scale)
    min_scale = max(min_preview_px / max(1, img_w), min_preview_px / max(1, img_h))
    return min(fit_scale, max(1.0, min_scale))


def select_rect_from_image(
    image_bgr: Any,
    window_title: str,
    max_screen_ratio: float = 0.88,
    min_preview_px: int = 360,
    allow_upscale: bool = False,
    norm_offset: Tuple[int, int] = (0, 0),
    full_size: Optional[Tuple[int, int]] = None,
) -> Optional[Tuple[int, int, int, int]]:
    """Interactive drag selector returning (x, y, w, h) in image_bgr pixel coordinates."""
    deps = require_deps(["cv2"])
    cv2 = deps["cv2"]

    img_h, img_w = image_bgr.shape[:2]
    full_w, full_h = full_size if full_size is not None else (img_w, img_h)
    ox, oy = norm_offset

    scale = _compute_display_scale(img_w, img_h, max_screen_ratio, min_preview_px, allow_upscale)
    disp_w = max(1, int(round(img_w * scale)))
    disp_h = max(1, int(round(img_h * scale)))
    interp = cv2.INTER_NEAREST if scale > 1.05 else cv2.INTER_AREA
    base_disp = cv2.resize(image_bgr, (disp_w, disp_h), interpolation=interp)

    state: Dict[str, Any] = {
        "dragging": False,
        "start": None,
        "end": None,
        "cursor": (0, 0),
    }

    def _clamp_disp(x: int, y: int) -> Tuple[int, int]:
        return max(0, min(disp_w - 1, x)), max(0, min(disp_h - 1, y))

    def _disp_to_img_rect(p1: Tuple[int, int], p2: Tuple[int, int]) -> Tuple[int, int, int, int]:
        dx1, dx2 = sorted((p1[0], p2[0]))
        dy1, dy2 = sorted((p1[1], p2[1]))
        x1 = int(round(dx1 / scale))
        y1 = int(round(dy1 / scale))
        x2 = int(round((dx2 + 1) / scale))
        y2 = int(round((dy2 + 1) / scale))
        x1 = max(0, min(img_w - 1, x1))
        y1 = max(0, min(img_h - 1, y1))
        x2 = max(x1 + 1, min(img_w, x2))
        y2 = max(y1 + 1, min(img_h, y2))
        return x1, y1, x2 - x1, y2 - y1

    def _on_mouse(event: int, x: int, y: int, flags: int, param: Any) -> None:
        cx, cy = _clamp_disp(x, y)
        state["cursor"] = (cx, cy)
        if event == cv2.EVENT_LBUTTONDOWN:
            state["dragging"] = True
            state["start"] = (cx, cy)
            state["end"] = (cx, cy)
        elif event == cv2.EVENT_MOUSEMOVE and state["dragging"]:
            state["end"] = (cx, cy)
        elif event == cv2.EVENT_LBUTTONUP and state["dragging"]:
            state["dragging"] = False
            state["end"] = (cx, cy)

    cv2.namedWindow(window_title, cv2.WINDOW_AUTOSIZE)
    cv2.setMouseCallback(window_title, _on_mouse)

    selected: Optional[Tuple[int, int, int, int]] = None
    try:
        while True:
            canvas = base_disp.copy()
            cx, cy = state["cursor"]
            cv2.line(canvas, (cx, 0), (cx, disp_h - 1), (90, 90, 90), 1)
            cv2.line(canvas, (0, cy), (disp_w - 1, cy), (90, 90, 90), 1)

            banner = "Drag: select | ENTER/SPACE: confirm | R: reset | ESC/Q: cancel"
            if state["start"] is not None and state["end"] is not None:
                rx, ry, rw, rh = _disp_to_img_rect(state["start"], state["end"])
                nx = (ox + rx) / full_w
                ny = (oy + ry) / full_h
                nw = rw / full_w
                nh = rh / full_h
                dx1, dx2 = sorted((state["start"][0], state["end"][0]))
                dy1, dy2 = sorted((state["start"][1], state["end"][1]))
                dim = (canvas * 0.45).astype(canvas.dtype)
                dim[dy1 : dy2 + 1, dx1 : dx2 + 1] = canvas[dy1 : dy2 + 1, dx1 : dx2 + 1]
                canvas = dim
                cv2.rectangle(canvas, (dx1, dy1), (dx2, dy2), (0, 255, 0), 2)
                banner = (
                    f"px=({ox + rx},{oy + ry},{rw}x{rh})  "
                    f"norm=({nx:.4f},{ny:.4f},{nw:.4f},{nh:.4f}) | ENTER confirm | R reset | ESC cancel"
                )

            bar_h = 28
            cv2.rectangle(canvas, (0, 0), (disp_w, bar_h), (20, 20, 20), -1)
            cv2.putText(
                canvas,
                banner,
                (8, 19),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.48 if disp_w >= 860 else 0.38,
                (235, 255, 235),
                1,
                cv2.LINE_AA,
            )

            cv2.imshow(window_title, canvas)
            key = cv2.waitKey(20) & 0xFF
            if key in (13, 10, 32):  # ENTER or SPACE
                if state["start"] is not None and state["end"] is not None:
                    rx, ry, rw, rh = _disp_to_img_rect(state["start"], state["end"])
                    if rw >= 2 and rh >= 2:
                        selected = (rx, ry, rw, rh)
                        break
                    print("[CẢNH BÁO] Vùng chọn quá nhỏ (< 2px). Hãy kéo chọn vùng lớn hơn.")
            elif key in (ord("r"), ord("R")):
                state["start"] = None
                state["end"] = None
                state["dragging"] = False
            elif key in (27, ord("q"), ord("Q")):
                selected = None
                break
            if cv2.getWindowProperty(window_title, cv2.WND_PROP_VISIBLE) < 1:
                selected = None
                break
    finally:
        cv2.destroyWindow(window_title)
        cv2.waitKey(1)

    return selected


def build_circular_mask(
    width: int,
    height: int,
    center_x_pct: int,
    center_y_pct: int,
    outer_radius_pct: int,
    inner_radius_pct: int = 0,
) -> Any:
    deps = require_deps(["cv2", "numpy"])
    cv2 = deps["cv2"]
    np = deps["numpy"]

    mask = np.zeros((height, width), dtype=np.uint8)
    cx = int(round((center_x_pct / 100.0) * (width - 1)))
    cy = int(round((center_y_pct / 100.0) * (height - 1)))
    base_radius = min(width, height) / 2.0
    outer_r = max(1, int(round((outer_radius_pct / 100.0) * base_radius)))
    cv2.circle(mask, (cx, cy), outer_r, 255, thickness=-1)

    if inner_radius_pct > 0:
        inner_r = min(outer_r - 1, int(round((inner_radius_pct / 100.0) * base_radius)))
        if inner_r > 0:
            cv2.circle(mask, (cx, cy), inner_r, 0, thickness=-1)
    return mask


def edit_circular_mask(
    raw_bgr: Any,
    name: str,
    initial_params: Optional[Dict[str, int]] = None,
    default_outer_pct: int = 78,
) -> Optional[Tuple[Any, Any, Dict[str, int]]]:
    """OpenCV interactive circular mask editor with trackbars and live preview."""
    deps = require_deps(["cv2", "numpy"])
    cv2 = deps["cv2"]
    np = deps["numpy"]

    h, w = raw_bgr.shape[:2]
    init = initial_params or {}
    init_cx = max(0, min(100, int(init.get("center_x_pct", 50))))
    init_cy = max(0, min(100, int(init.get("center_y_pct", 50))))
    init_out = max(10, min(100, int(init.get("outer_radius_pct", default_outer_pct))))
    init_in = max(0, min(95, int(init.get("inner_radius_pct", 0))))

    panel_scale = max(1.0, min(420.0 / max(1, w), 420.0 / max(1, h)))
    pw = max(160, int(round(w * panel_scale)))
    ph = max(160, int(round(h * panel_scale)))

    win_name = f"Circular Mask Editor - {name} (ENTER/S save | ESC cancel)"
    cv2.namedWindow(win_name, cv2.WINDOW_AUTOSIZE)

    def _noop(_: int) -> None:
        pass

    cv2.createTrackbar("CenterX %", win_name, init_cx, 100, _noop)
    cv2.createTrackbar("CenterY %", win_name, init_cy, 100, _noop)
    cv2.createTrackbar("OuterR %", win_name, init_out, 100, _noop)
    cv2.createTrackbar("InnerR %", win_name, init_in, 95, _noop)
    cv2.createTrackbar("View 0/1/2", win_name, 0, 2, _noop)

    result: Optional[Tuple[Any, Any, Dict[str, int]]] = None
    first_frame = True
    try:
        while True:
            if not first_frame and cv2.getWindowProperty(win_name, cv2.WND_PROP_VISIBLE) < 1:
                result = None
                break

            cx_pct = max(0, min(100, cv2.getTrackbarPos("CenterX %", win_name)))
            cy_pct = max(0, min(100, cv2.getTrackbarPos("CenterY %", win_name)))
            out_pct = max(10, min(100, cv2.getTrackbarPos("OuterR %", win_name)))
            in_pct = max(0, min(95, cv2.getTrackbarPos("InnerR %", win_name)))
            view_mode = max(0, min(2, cv2.getTrackbarPos("View 0/1/2", win_name)))

            mask = build_circular_mask(w, h, cx_pct, cy_pct, out_pct, in_pct)
            masked_bgr = cv2.bitwise_and(raw_bgr, raw_bgr, mask=mask)

            raw_up = cv2.resize(raw_bgr, (pw, ph), interpolation=cv2.INTER_NEAREST)
            mask_rgb = cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR)
            mask_up = cv2.resize(mask_rgb, (pw, ph), interpolation=cv2.INTER_NEAREST)
            masked_up = cv2.resize(masked_bgr, (pw, ph), interpolation=cv2.INTER_NEAREST)

            # Build tinted overlay showing removed pixels in red.
            overlay = raw_bgr.copy()
            outside = mask == 0
            overlay[outside] = (
                overlay[outside] * 0.25 + np.array([0, 0, 180], dtype=np.float32) * 0.75
            ).astype(np.uint8)
            overlay_up = cv2.resize(overlay, (pw, ph), interpolation=cv2.INTER_NEAREST)

            # Draw green circle contour on overlay.
            contours, _ = cv2.findContours(mask_up[:, :, 0], cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
            cv2.drawContours(overlay_up, contours, -1, (0, 255, 0), 1)

            if view_mode == 0:
                canvas = np.hstack([overlay_up, mask_up, masked_up])
                labels = ["Overlay (red=masked out)", "Binary Mask", "Kept Template"]
                for idx, text in enumerate(labels):
                    cv2.rectangle(canvas, (idx * pw, 0), ((idx + 1) * pw, 24), (20, 20, 20), -1)
                    cv2.putText(
                        canvas,
                        text,
                        (idx * pw + 6, 17),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.45,
                        (235, 255, 235),
                        1,
                        cv2.LINE_AA,
                    )
            elif view_mode == 1:
                canvas = overlay_up
            else:
                canvas = masked_up

            kept_pct = 100.0 * float(np.count_nonzero(mask)) / float(max(1, mask.size))
            footer_h = 28
            footer = np.full((footer_h, canvas.shape[1], 3), 24, dtype=np.uint8)
            info = (
                f"kept={kept_pct:.1f}% | cx={cx_pct}% cy={cy_pct}% outerR={out_pct}% innerR={in_pct}% | "
                f"ENTER/S: save | ESC/Q: cancel"
            )
            cv2.putText(
                footer,
                info,
                (8, 19),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (230, 230, 230),
                1,
                cv2.LINE_AA,
            )
            canvas = np.vstack([canvas, footer])

            cv2.imshow(win_name, canvas)
            first_frame = False
            key = cv2.waitKey(30) & 0xFF
            if key in (13, 10, ord("s"), ord("S")):
                params = {
                    "center_x_pct": int(cx_pct),
                    "center_y_pct": int(cy_pct),
                    "outer_radius_pct": int(out_pct),
                    "inner_radius_pct": int(in_pct),
                }
                result = (masked_bgr, mask, params)
                break
            if key in (27, ord("q"), ord("Q")):
                result = None
                break
    finally:
        cv2.destroyWindow(win_name)
        cv2.waitKey(1)

    return result


def load_last_snapshot(settings: Dict[str, Any]) -> Optional[Tuple[Any, Path]]:
    deps = require_deps(["cv2"])
    cv2 = deps["cv2"]
    snap_path = get_snapshot_path(settings)
    if not snap_path.exists():
        print(f"[LỖI] Chưa có ảnh snapshot tại {rel_path_str(snap_path)}.")
        print("      Hãy chụp snapshot mới trước bằng mục [2] (phím F7) hoặc [3] (đếm ngược).")
        return None
    img = cv2.imread(str(snap_path), cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        print(f"[LỖI] Không thể đọc ảnh snapshot: {rel_path_str(snap_path)}")
        return None
    return img, snap_path


ITEM_HINTS_VI = {
    "strength_roi": "vùng quét hand_x2 (né STOP/SHOP/x2 Strength)",
    "flight_roi": "vùng quét gift_2x (né TRIPLE THROW/DETAILS)",
    "bar_roi": "vùng dọc hẹp quanh thanh lực minigame",
    "rainbow_zone": "dải mục tiêu rainbow ở đỉnh thanh lực",
    "throw_roi": "vùng quét nút throw_btn (tùy chọn)",
    "cancel_roi": "vùng quét nhãn cancel_lbl (tùy chọn)",
    "hand_x2": "nút tròn tím bàn tay trắng + x2 (nên bật circular mask)",
    "gift_2x": "nút tròn hộp quà 2x cỏ 4 lá (nên bật circular mask)",
    "throw_btn": "nút THROW ở trạng thái chờ ném",
    "cancel_lbl": "nhãn CANCEL khi đang ở minigame thanh lực",
    "triple_throw_lbl": "nhãn TRIPLE THROW (tham chiếu tránh bấm nhầm)",
}


def _choose_from_list(title: str, items: List[str], allow_custom: bool = True) -> Optional[str]:
    print(f"\n{title}")
    for idx, name in enumerate(items, start=1):
        hint = ITEM_HINTS_VI.get(name)
        if hint:
            print(f"  {idx}. {name:<18} - {hint}")
        else:
            print(f"  {idx}. {name}")
    if allow_custom:
        print("  C. Nhập tên tùy chỉnh (chỉ tiếng Anh không dấu)")
    print("  0. Hủy")
    raw = input("Chọn: ").strip()
    if raw == "0" or raw == "":
        return None
    if allow_custom and raw.lower() == "c":
        custom = input("Nhập tên định danh ASCII (chữ cái, số, dấu gạch dưới): ").strip()
        if not custom or not custom.replace("_", "").isalnum() or not custom.isascii():
            print("[LỖI] Tên chỉ được chứa chữ cái ASCII, chữ số hoặc dấu gạch dưới.")
            return None
        return custom
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(items):
            return items[idx - 1]
    print("[LỖI] Lựa chọn không hợp lệ.")
    return None


def action_select_roi(settings: Dict[str, Any]) -> None:
    loaded = load_last_snapshot(settings)
    if loaded is None:
        return
    snapshot, snap_path = loaded
    full_h, full_w = snapshot.shape[:2]

    cal_cfg = settings.get("calibrator", {})
    default_rois = list(cal_cfg.get("default_roi_names", []))
    roi_name = _choose_from_list("Chọn tên ROI cần hiệu chuẩn:", default_rois, allow_custom=True)
    if roi_name is None:
        return

    src_img = snapshot
    ox, oy = 0, 0
    allow_upscale = False

    # Offer zoomed view inside bar_roi when picking the small rainbow_zone.
    bar_roi = settings.get("rois", {}).get("bar_roi")
    if roi_name == "rainbow_zone" and isinstance(bar_roi, dict):
        ans = input("Phóng to vùng 'bar_roi' đã lưu để kéo chọn chính xác từng pixel? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes", "c", "co"):
            bx = max(0, int(round(bar_roi["x"] * full_w)))
            by = max(0, int(round(bar_roi["y"] * full_h)))
            bw = max(1, int(round(bar_roi["w"] * full_w)))
            bh = max(1, int(round(bar_roi["h"] * full_h)))
            pad_x = max(10, int(bw * 0.25))
            pad_y = max(10, int(bh * 0.05))
            x1 = max(0, bx - pad_x)
            y1 = max(0, by - pad_y)
            x2 = min(full_w, bx + bw + pad_x)
            y2 = min(full_h, by + bh + pad_y)
            src_img = snapshot[y1:y2, x1:x2]
            ox, oy = x1, y1
            allow_upscale = True

    rect = select_rect_from_image(
        src_img,
        window_title=f"Select ROI: {roi_name}",
        max_screen_ratio=float(cal_cfg.get("preview_max_screen_ratio", 0.88)),
        min_preview_px=int(cal_cfg.get("min_zoom_preview_px", 360)),
        allow_upscale=allow_upscale,
        norm_offset=(ox, oy),
        full_size=(full_w, full_h),
    )
    if rect is None:
        print("[ĐÃ HỦY] Đã hủy chọn ROI.")
        return

    rx, ry, rw, rh = rect
    abs_x = ox + rx
    abs_y = oy + ry
    norm_roi = {
        "x": round(abs_x / float(full_w), 6),
        "y": round(abs_y / float(full_h), 6),
        "w": round(rw / float(full_w), 6),
        "h": round(rh / float(full_h), 6),
    }
    settings.setdefault("rois", {})[roi_name] = norm_roi
    save_json(SETTINGS_PATH, settings)
    print(f"[OK] Đã lưu rois.{roi_name} từ {rel_path_str(snap_path)} ({full_w}x{full_h}):")
    print(f"     px=({abs_x}, {abs_y}, {rw}x{rh}) | norm={norm_roi}")


def action_crop_template(settings: Dict[str, Any]) -> None:
    deps = require_deps(["cv2"])
    cv2 = deps["cv2"]

    loaded = load_last_snapshot(settings)
    if loaded is None:
        return
    snapshot, snap_path = loaded

    cal_cfg = settings.get("calibrator", {})
    default_tpls = list(cal_cfg.get("default_template_names", []))
    circle_defaults = set(cal_cfg.get("default_circle_templates", ["hand_x2", "gift_2x"]))

    tpl_name = _choose_from_list("Chọn tên template cần cắt:", default_tpls, allow_custom=True)
    if tpl_name is None:
        return

    rect = select_rect_from_image(
        snapshot,
        window_title=f"Crop Template: {tpl_name}",
        max_screen_ratio=float(cal_cfg.get("preview_max_screen_ratio", 0.88)),
        min_preview_px=int(cal_cfg.get("min_zoom_preview_px", 360)),
        allow_upscale=False,
    )
    if rect is None:
        print("[ĐÃ HỦY] Đã hủy cắt template.")
        return

    rx, ry, rw, rh = rect
    crop_bgr = snapshot[ry : ry + rh, rx : rx + rw].copy()

    raw_path = PROJECT_ROOT / "assets" / "raw" / f"{tpl_name}.png"
    tpl_path = PROJECT_ROOT / "assets" / "templates" / f"{tpl_name}.png"
    mask_path = PROJECT_ROOT / "assets" / "templates" / f"{tpl_name}_mask.png"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    tpl_path.parent.mkdir(parents=True, exist_ok=True)

    cv2.imwrite(str(raw_path), crop_bgr)
    print(f"[OK] Đã lưu ảnh raw -> {rel_path_str(raw_path)} ({rw}x{rh}) từ {rel_path_str(snap_path)}")

    templates_cfg = settings.setdefault("templates", {})
    entry = dict(templates_cfg.get(tpl_name, {}))
    default_use_circle = bool(entry.get("use_circle_mask", tpl_name in circle_defaults))
    prompt = "Tạo mặt nạ tròn (circular mask) để bỏ 4 góc nền và vòng viền đếm ngược? "
    prompt += "[Y/n]: " if default_use_circle else "[y/N]: "
    ans = input(prompt).strip().lower()
    use_circle = default_use_circle if ans == "" else ans in ("y", "yes", "c", "co")

    default_outer_pct = int(round(float(cal_cfg.get("default_mask_radius_ratio", 0.78)) * 100))
    if use_circle:
        edited = edit_circular_mask(
            crop_bgr,
            name=tpl_name,
            initial_params=entry.get("mask_params"),
            default_outer_pct=default_outer_pct,
        )
        if edited is None:
            print("[ĐÃ HỦY] Đã hủy chỉnh mask. Ảnh raw vẫn được giữ trong assets/raw/.")
            return
        masked_bgr, mask, mask_params = edited
        cv2.imwrite(str(tpl_path), masked_bgr)
        cv2.imwrite(str(mask_path), mask)
        entry.update(
            {
                "raw_path": rel_path_str(raw_path),
                "template_path": rel_path_str(tpl_path),
                "mask_path": rel_path_str(mask_path),
                "use_circle_mask": True,
                "mask_params": mask_params,
            }
        )
        print(f"[OK] Đã lưu template đã cắt mask -> {rel_path_str(tpl_path)}")
        print(f"[OK] Đã lưu mask nhị phân        -> {rel_path_str(mask_path)}")
    else:
        cv2.imwrite(str(tpl_path), crop_bgr)
        if mask_path.exists():
            print(f"[THÔNG TIN] File mask cũ vẫn giữ tại {rel_path_str(mask_path)} (đã tắt trong settings.json).")
        entry.update(
            {
                "raw_path": rel_path_str(raw_path),
                "template_path": rel_path_str(tpl_path),
                "mask_path": None,
                "use_circle_mask": False,
            }
        )
        print(f"[OK] Đã lưu template -> {rel_path_str(tpl_path)} (không dùng mask)")

    entry.setdefault("threshold", 0.80)
    entry.setdefault("method", "TM_CCOEFF_NORMED")
    entry.setdefault("scales", [0.95, 1.0, 1.05] if use_circle else [1.0])
    templates_cfg[tpl_name] = entry
    save_json(SETTINGS_PATH, settings)
    print(f"[OK] Đã cập nhật config/settings.json -> templates.{tpl_name}")


def action_edit_existing_mask(settings: Dict[str, Any]) -> None:
    deps = require_deps(["cv2"])
    cv2 = deps["cv2"]

    raw_dir = PROJECT_ROOT / "assets" / "raw"
    snap_name = get_snapshot_path(settings).name
    raw_files = sorted(p.stem for p in raw_dir.glob("*.png") if p.name != snap_name)
    if not raw_files:
        print("[LỖI] Chưa có ảnh template raw nào trong assets/raw/. Hãy cắt template trước (mục [5]).")
        return

    tpl_name = _choose_from_list("Chọn ảnh raw có sẵn để chỉnh lại circular mask:", raw_files, allow_custom=False)
    if tpl_name is None:
        return

    raw_path = raw_dir / f"{tpl_name}.png"
    raw_bgr = cv2.imread(str(raw_path), cv2.IMREAD_COLOR)
    if raw_bgr is None or raw_bgr.size == 0:
        print(f"[LỖI] Không thể đọc file {rel_path_str(raw_path)}")
        return

    cal_cfg = settings.get("calibrator", {})
    default_outer_pct = int(round(float(cal_cfg.get("default_mask_radius_ratio", 0.78)) * 100))
    templates_cfg = settings.setdefault("templates", {})
    entry = dict(templates_cfg.get(tpl_name, {}))

    edited = edit_circular_mask(
        raw_bgr,
        name=tpl_name,
        initial_params=entry.get("mask_params"),
        default_outer_pct=default_outer_pct,
    )
    if edited is None:
        print("[ĐÃ HỦY] Đã hủy chỉnh mask.")
        return

    masked_bgr, mask, mask_params = edited
    tpl_path = PROJECT_ROOT / "assets" / "templates" / f"{tpl_name}.png"
    mask_path = PROJECT_ROOT / "assets" / "templates" / f"{tpl_name}_mask.png"
    tpl_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(tpl_path), masked_bgr)
    cv2.imwrite(str(mask_path), mask)

    entry.update(
        {
            "raw_path": rel_path_str(raw_path),
            "template_path": rel_path_str(tpl_path),
            "mask_path": rel_path_str(mask_path),
            "use_circle_mask": True,
            "mask_params": mask_params,
        }
    )
    entry.setdefault("threshold", 0.80)
    entry.setdefault("method", "TM_CCOEFF_NORMED")
    entry.setdefault("scales", [0.95, 1.0, 1.05])
    templates_cfg[tpl_name] = entry
    save_json(SETTINGS_PATH, settings)
    print(f"[OK] Đã cập nhật circular mask -> {rel_path_str(mask_path)} và settings.json")


def print_status(settings: Dict[str, Any]) -> None:
    print("\n=== Trạng thái hiệu chuẩn ===")
    profile_path = get_profile_path(settings)
    if profile_path.exists():
        profile = load_json(profile_path)
        c = profile.get("client", {})
        mode_vi = "fullscreen" if profile.get("mode") == "fullscreen" else "windowed"
        print(
            f"Cấu hình cửa sổ : CÓ | chế độ={mode_vi} | "
            f"vùng game={c.get('width')}x{c.get('height')} tại ({c.get('left')},{c.get('top')}) | "
            f"lưu lúc={profile.get('saved_at')}"
        )
    else:
        print(f"Cấu hình cửa sổ : CHƯA CÓ ({rel_path_str(profile_path)})")

    snap_path = get_snapshot_path(settings)
    if snap_path.exists():
        print(f"Ảnh chụp gần nhất: CÓ ({rel_path_str(snap_path)})")
    else:
        print(f"Ảnh chụp gần nhất: CHƯA CÓ ({rel_path_str(snap_path)})")

    print("\nCác vùng ROI (tỷ lệ 0.0 -> 1.0):")
    for name, roi in settings.get("rois", {}).items():
        if isinstance(roi, dict) and all(k in roi for k in ("x", "y", "w", "h")):
            print(
                f"  - {name:<18} ĐÃ LƯU  "
                f"x={roi['x']:.4f} y={roi['y']:.4f} w={roi['w']:.4f} h={roi['h']:.4f}"
            )
        else:
            print(f"  - {name:<18} CHƯA CÓ")

    print("\nCác ảnh mẫu (Templates):")
    for name, entry in settings.get("templates", {}).items():
        raw_ok = (PROJECT_ROOT / entry.get("raw_path", "")).exists() if entry.get("raw_path") else False
        tpl_ok = (PROJECT_ROOT / entry.get("template_path", "")).exists() if entry.get("template_path") else False
        use_mask = bool(entry.get("use_circle_mask", False))
        mask_rel = entry.get("mask_path")
        mask_ok = (PROJECT_ROOT / mask_rel).exists() if mask_rel else False
        mask_str = f"mask={'CÓ' if mask_ok else 'THIẾU'}" if use_mask else "mask=tắt"
        print(
            f"  - {name:<18} raw={'CÓ' if raw_ok else 'THIẾU':<5} "
            f"tpl={'CÓ' if tpl_ok else 'THIẾU':<5} {mask_str:<11} ngưỡng={entry.get('threshold')}"
        )
    print("=============================\n")


def action_preview_all_rois(settings: Dict[str, Any]) -> None:
    deps = require_deps(["cv2"])
    cv2 = deps["cv2"]

    loaded = load_last_snapshot(settings)
    if loaded is None:
        return
    snapshot, _ = loaded
    canvas = snapshot.copy()
    h, w = canvas.shape[:2]

    count = 0
    for idx, (name, roi) in enumerate(settings.get("rois", {}).items()):
        if not isinstance(roi, dict):
            continue
        x1 = max(0, min(w - 1, int(round(roi["x"] * w))))
        y1 = max(0, min(h - 1, int(round(roi["y"] * h))))
        x2 = max(x1 + 1, min(w, int(round((roi["x"] + roi["w"]) * w))))
        y2 = max(y1 + 1, min(h, int(round((roi["y"] + roi["h"]) * h))))
        color = ROI_COLORS[idx % len(ROI_COLORS)]
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
        label_y = y1 - 6 if y1 >= 18 else y1 + 16
        cv2.putText(canvas, name, (x1 + 2, label_y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(canvas, name, (x1 + 2, label_y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 1, cv2.LINE_AA)
        count += 1

    if count == 0:
        print("[THÔNG TIN] Chưa có vùng ROI nào được hiệu chuẩn.")
        return

    max_ratio = float(settings.get("calibrator", {}).get("preview_max_screen_ratio", 0.88))
    scale = _compute_display_scale(w, h, max_ratio, 360, allow_upscale=False)
    disp = cv2.resize(canvas, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
    win_name = "Calibrated ROIs Preview (press any key to close)"
    cv2.imshow(win_name, disp)
    cv2.waitKey(0)
    cv2.destroyWindow(win_name)
    cv2.waitKey(1)


def run_menu() -> int:
    if not SETTINGS_PATH.exists():
        print(f"[LỖI] Không tìm thấy file cấu hình: {SETTINGS_PATH}")
        return 1

    while True:
        settings = load_json(SETTINGS_PATH)
        cal_cfg = settings.get("calibrator", {})
        hotkey = str(cal_cfg.get("snapshot_hotkey", "f7")).upper()
        countdown = int(cal_cfg.get("countdown_seconds", 3))
        print("\n=== Công cụ hiệu chuẩn Roblox (Phase 0) ===")
        print("  1. Tìm & lưu kích thước cửa sổ Roblox (config/window_profile.json)")
        print(f"  2. Chụp ảnh màn hình mới bằng phím nóng [{hotkey}] (khuyến nghị)")
        print(f"  3. Chụp ảnh màn hình mới bằng đếm ngược ({countdown} giây)")
        print("  4. Chọn vùng ROI (lưu tỷ lệ 0.0 -> 1.0 vào config/settings.json)")
        print("  5. Cắt ảnh mẫu (template) + tùy chọn mặt nạ tròn (circular mask)")
        print("  6. Chỉnh lại circular mask cho ảnh có sẵn trong assets/raw/<name>.png")
        print("  7. Xem trạng thái hiệu chuẩn hiện tại")
        print("  8. Xem trước toàn bộ vùng ROI đã lưu trên ảnh chụp gần nhất")
        print("  0. Thoát")
        choice = input("Chọn mục: ").strip()

        try:
            if choice == "1":
                save_window_profile(settings)
            elif choice == "2":
                grab_roblox_snapshot(settings, use_hotkey=True)
            elif choice == "3":
                grab_roblox_snapshot(settings, use_hotkey=False)
            elif choice == "4":
                action_select_roi(settings)
            elif choice == "5":
                action_crop_template(settings)
            elif choice == "6":
                action_edit_existing_mask(settings)
            elif choice == "7":
                print_status(settings)
            elif choice == "8":
                action_preview_all_rois(settings)
            elif choice == "0":
                print("Đã thoát.")
                return 0
            else:
                print("[CẢNH BÁO] Lựa chọn không hợp lệ.")
        except RuntimeError as exc:
            print(f"[LỖI] {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Công cụ hiệu chuẩn Roblox (Phase 0)")
    parser.add_argument("--status", action="store_true", help="In trạng thái hiệu chuẩn rồi thoát.")
    args = parser.parse_args()

    if args.status:
        if not SETTINGS_PATH.exists():
            print(f"[LỖI] Không tìm thấy file cấu hình: {SETTINGS_PATH}")
            return 1
        print_status(load_json(SETTINGS_PATH))
        return 0
    return run_menu()


if __name__ == "__main__":
    raise SystemExit(main())
