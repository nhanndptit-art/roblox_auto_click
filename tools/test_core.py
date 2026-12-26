"""Quick Gate-1 verification script for Phase 1 core modules (strictly dry_run).

Examples:
    python tools/test_core.py                     # Live console monitor + F6/F8 hotkey test
    python tools/test_core.py --preview           # Live with OpenCV bounding-box window
    python tools/test_core.py --snapshot          # Test on assets/raw/_last_snapshot.png
    python tools/test_core.py --snapshot --headless
    python tools/test_core.py --once --headless   # One live capture + match pass, then exit
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import cv2
import numpy as np

from core.capture import RobloxCapture
from core.hotkey_manager import HotkeyManager
from core.input_driver import InputDriver
from core.matcher import MatchResult, TemplateMatcher

# Maps each template to its preferred ROI in settings.json (None => full client frame).
TARGET_ROI_MAP: List[Tuple[str, Optional[str]]] = [
    ("hand_x2", "strength_roi"),
    ("gift_2x", "flight_roi"),
    ("throw_btn", "throw_roi"),
    ("cancel_lbl", "cancel_roi"),
    ("triple_throw_lbl", "flight_roi"),
]

ROI_COLORS = [
    (255, 220, 0),
    (0, 220, 255),
    (255, 140, 0),
    (255, 80, 255),
    (120, 255, 120),
]


def load_settings() -> Dict[str, Any]:
    path = PROJECT_ROOT / "config" / "settings.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _crop_norm_roi(img: np.ndarray, norm_roi: Optional[Dict[str, float]]) -> Tuple[np.ndarray, int, int, int, int]:
    h, w = img.shape[:2]
    if not isinstance(norm_roi, dict):
        return img, 0, 0, w, h
    x1 = max(0, min(w - 1, int(round(norm_roi["x"] * w))))
    y1 = max(0, min(h - 1, int(round(norm_roi["y"] * h))))
    x2 = max(x1 + 1, min(w, int(round((norm_roi["x"] + norm_roi["w"]) * w))))
    y2 = max(y1 + 1, min(h, int(round((norm_roi["y"] + norm_roi["h"]) * h))))
    return img[y1:y2, x1:x2], x1, y1, x2 - x1, y2 - y1


def match_targets_on_image(
    matcher: TemplateMatcher,
    settings: Dict[str, Any],
    full_img: np.ndarray,
) -> List[Tuple[str, Optional[str], Optional[MatchResult], Tuple[int, int, int, int]]]:
    rois = settings.get("rois", {})
    outputs: List[Tuple[str, Optional[str], Optional[MatchResult], Tuple[int, int, int, int]]] = []
    for tpl_name, roi_name in TARGET_ROI_MAP:
        norm_roi = rois.get(roi_name) if roi_name else None
        crop, ox, oy, rw, rh = _crop_norm_roi(full_img, norm_roi)
        res = matcher.match(tpl_name, crop)
        outputs.append((tpl_name, roi_name, res, (ox, oy, rw, rh)))
    return outputs


def draw_overlay(
    full_img: np.ndarray,
    results: List[Tuple[str, Optional[str], Optional[MatchResult], Tuple[int, int, int, int]]],
    status_line: str,
    warning_line: Optional[str] = None,
) -> np.ndarray:
    canvas = full_img.copy()
    drawn_rois: set[str] = set()

    for idx, (tpl_name, roi_name, res, (ox, oy, rw, rh)) in enumerate(results):
        roi_color = ROI_COLORS[idx % len(ROI_COLORS)]
        if roi_name and roi_name not in drawn_rois:
            drawn_rois.add(roi_name)
            cv2.rectangle(canvas, (ox, oy), (ox + rw, oy + rh), roi_color, 1)
            ly = oy - 6 if oy >= 18 else oy + 15
            cv2.putText(canvas, roi_name, (ox + 2, ly), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(canvas, roi_name, (ox + 2, ly), cv2.FONT_HERSHEY_SIMPLEX, 0.48, roi_color, 1, cv2.LINE_AA)

        if res is None:
            continue
        x1 = ox + res.x
        y1 = oy + res.y
        x2 = x1 + res.w
        y2 = y1 + res.h
        box_color = (0, 255, 0) if res.found else (0, 180, 255)
        thickness = 3 if res.found else 1
        cv2.rectangle(canvas, (x1, y1), (x2, y2), box_color, thickness)
        if res.found:
            cv2.drawMarker(
                canvas,
                (ox + res.center_x, oy + res.center_y),
                (0, 255, 0),
                cv2.MARKER_CROSS,
                14,
                2,
            )
        tag = f"{tpl_name}: {res.score:.3f} (thr {res.threshold:.2f}, s={res.scale:.2f})"
        ty = y1 - 8 if y1 >= 22 else y2 + 18
        cv2.putText(canvas, tag, (x1, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(canvas, tag, (x1, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.52, box_color, 1, cv2.LINE_AA)

    bar_h = 54 if warning_line else 30
    cv2.rectangle(canvas, (0, 0), (canvas.shape[1], bar_h), (20, 20, 20), -1)
    cv2.putText(canvas, status_line, (10, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (235, 255, 235), 1, cv2.LINE_AA)
    if warning_line:
        cv2.putText(canvas, warning_line, (10, 44), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 190, 255), 1, cv2.LINE_AA)
    return canvas


def format_results_line(
    results: List[Tuple[str, Optional[str], Optional[MatchResult], Tuple[int, int, int, int]]],
) -> str:
    parts: List[str] = []
    for tpl_name, _, res, _ in results:
        if res is None:
            parts.append(f"{tpl_name}=N/A")
        else:
            flag = "KHỚP" if res.found else "--"
            parts.append(f"{tpl_name}={res.score:.3f}[{flag}]")
    return " | ".join(parts)


def run_snapshot_test(settings: Dict[str, Any], headless: bool) -> int:
    snap_raw = settings.get("calibrator", {}).get("last_snapshot_path", "assets/raw/_last_snapshot.png")
    snap_path = Path(snap_raw) if Path(snap_raw).is_absolute() else PROJECT_ROOT / snap_raw
    if not snap_path.exists():
        print(f"[LỖI] Không tìm thấy ảnh snapshot: {snap_path}")
        return 1

    img = cv2.imread(str(snap_path), cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        print(f"[LỖI] Không đọc được ảnh snapshot: {snap_path}")
        return 1

    matcher = TemplateMatcher(settings, PROJECT_ROOT)
    print(f"\n=== Test matching trên snapshot ({img.shape[1]}x{img.shape[0]}) ===")
    print(f"Đã nạp templates: {', '.join(matcher.loaded_names())}")

    results = match_targets_on_image(matcher, settings, img)
    for tpl_name, roi_name, res, _ in results:
        roi_label = roi_name or "full"
        if res is None:
            print(f"  - {tpl_name:<18} roi={roi_label:<14} KHÔNG KHẢ DỤNG (thiếu file hoặc ROI nhỏ hơn mẫu)")
            continue
        status = "KHỚP" if res.found else "CHƯA KHỚP"
        mask_str = "mask=có" if res.used_mask else "mask=tắt"
        print(
            f"  - {tpl_name:<18} roi={roi_label:<14} điểm={res.score:.4f} ngưỡng={res.threshold:.2f} "
            f"scale={res.scale:.2f} {mask_str} ({res.elapsed_ms:.1f}ms) -> {status}"
        )

    out_path = PROJECT_ROOT / "logs" / "test_core_snapshot.png"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    annotated = draw_overlay(img, results, "SNAPSHOT DRY_RUN TEST | GREEN=MATCH, ORANGE=BELOW THRESHOLD")
    cv2.imwrite(str(out_path), annotated)
    print(f"\n[OK] Đã lưu ảnh kết quả có bounding box -> logs/test_core_snapshot.png")

    if not headless:
        h, w = annotated.shape[:2]
        scale = min(1.0, 1280.0 / max(1, w), 720.0 / max(1, h))
        disp = cv2.resize(annotated, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
        win_name = "Phase 1 Snapshot Test (press any key to close)"
        cv2.imshow(win_name, disp)
        cv2.waitKey(0)
        cv2.destroyWindow(win_name)
        cv2.waitKey(1)
    return 0


def run_live_test(settings: Dict[str, Any], show_preview: bool, preview_scale: float, once: bool, headless: bool) -> int:
    matcher = TemplateMatcher(settings, PROJECT_ROOT)
    print(f"\n=== Test Phase 1 Core (DRY_RUN bắt buộc = True) ===")
    print(f"Đã nạp templates: {', '.join(matcher.loaded_names())}")

    with RobloxCapture(settings, PROJECT_ROOT) as capture:
        rect = capture.find_window_rect(warn_if_missing=True)
        if rect is None:
            print("[LỖI] Không tìm thấy cửa sổ Roblox đang mở. Hãy mở Roblox trước.")
            return 1
        print(f"Cửa sổ Roblox: {rect['width']}x{rect['height']} tại ({rect['left']}, {rect['top']})")

        if once:
            frame = capture.grab_client()
            if frame is None:
                print("[LỖI] Không chụp được frame Roblox.")
                return 1
            results = match_targets_on_image(matcher, settings, frame)
            print("Kết quả:", format_results_line(results))
            out_path = PROJECT_ROOT / "logs" / "test_core_live.png"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            annotated = draw_overlay(
                frame,
                results,
                "LIVE ONCE DRY_RUN",
                "SIZE MISMATCH" if capture.size_mismatch else None,
            )
            cv2.imwrite(str(out_path), annotated)
            print("[OK] Đã lưu ảnh kiểm tra -> logs/test_core_live.png")
            if show_preview and not headless:
                disp = cv2.resize(
                    annotated,
                    (int(round(annotated.shape[1] * preview_scale)), int(round(annotated.shape[0] * preview_scale))),
                    interpolation=cv2.INTER_AREA,
                )
                cv2.imshow("Phase 1 Live Once", disp)
                cv2.waitKey(0)
                cv2.destroyAllWindows()
            return 0

        last_dry_log: Dict[str, float] = {}

        def _on_pause() -> None:
            last_dry_log.clear()
            print("[TEST_CORE] Đã nhận tín hiệu PAUSE -> reset bộ đếm dry_run.")

        with HotkeyManager(settings, on_pause=_on_pause) as hotkeys:
            # Always force dry_run=True in the Phase 1 test script.
            driver = InputDriver(capture, settings, hotkeys.running_event, dry_run_override=True)

            print(
                f"Trạng thái ban đầu: PAUSED (OFF) | "
                f"Nhấn [{hotkeys.toggle_hotkey.upper()}] để BẬT/TẮT (nghe tiếng beep cao/thấp) | "
                f"Nhấn [{hotkeys.exit_hotkey.upper()}] để thoát."
            )
            if show_preview:
                print(
                    "[LƯU Ý] Đang bật cửa sổ preview OpenCV: tránh đặt cửa sổ preview đè lên vùng "
                    "ROI trên Roblox kẻo mss chụp lại chính cửa sổ preview."
                )

            last_print_t = 0.0
            preview_opened = False
            win_name = "Phase 1 Core Dry-Run Preview (F6 Toggle | F8/Q Exit)"

            try:
                while not hotkeys.exit_event.is_set():
                    frame = capture.grab_client()
                    now = time.monotonic()
                    if frame is None:
                        time.sleep(0.2)
                        continue

                    results = match_targets_on_image(matcher, settings, frame)
                    fh, fw = frame.shape[:2]

                    if hotkeys.is_running():
                        for tpl_name, _, res, (ox, oy, _, _) in results:
                            if res is None or not res.found:
                                continue
                            # Rate-limit dry-run click logs per template so console stays readable.
                            if now - last_dry_log.get(tpl_name, 0.0) >= 1.0:
                                last_dry_log[tpl_name] = now
                                nx = (ox + res.center_x) / float(max(1, fw))
                                ny = (oy + res.center_y) / float(max(1, fh))
                                driver.safe_click(nx, ny, label=f"{tpl_name} score={res.score:.3f}")

                    if now - last_print_t >= 0.4:
                        last_print_t = now
                        state_vi = "RUNNING" if hotkeys.is_running() else "PAUSED "
                        print(f"[{state_vi}] {format_results_line(results)}")

                    if show_preview and not headless:
                        if preview_opened and cv2.getWindowProperty(win_name, cv2.WND_PROP_VISIBLE) < 1:
                            hotkeys.request_exit()
                            break
                        state_txt = "RUNNING (DRY_RUN)" if hotkeys.is_running() else "PAUSED (OFF)"
                        hud = f"STATE: {state_txt} | {hotkeys.toggle_hotkey.upper()}: Toggle | {hotkeys.exit_hotkey.upper()}/Q: Exit"
                        warn = "WARNING: Roblox window size mismatch vs window_profile.json" if capture.size_mismatch else None
                        annotated = draw_overlay(frame, results, hud, warn)
                        pw = max(320, int(round(fw * preview_scale)))
                        ph = max(180, int(round(fh * preview_scale)))
                        disp = cv2.resize(annotated, (pw, ph), interpolation=cv2.INTER_AREA)
                        cv2.imshow(win_name, disp)
                        preview_opened = True
                        key = cv2.waitKey(15) & 0xFF
                        if key in (ord("q"), ord("Q"), 27):
                            hotkeys.request_exit()
                            break
                    else:
                        time.sleep(0.08)
            except KeyboardInterrupt:
                print("\n[INFO] Đã dừng bằng Ctrl+C.")
            finally:
                if show_preview and not headless:
                    try:
                        cv2.destroyAllWindows()
                    except Exception:
                        pass

    print("[OK] Đã thoát test Phase 1 an toàn.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Test nhanh tầng Core (Phase 1) ở chế độ dry_run")
    parser.add_argument("--snapshot", action="store_true", help="Test trên ảnh assets/raw/_last_snapshot.png")
    parser.add_argument("--preview", action="store_true", help="Mở cửa sổ OpenCV vẽ bounding box khi test live")
    parser.add_argument("--preview-scale", type=float, default=0.5, help="Tỷ lệ thu nhỏ cửa sổ preview (mặc định 0.5)")
    parser.add_argument("--once", action="store_true", help="Chụp và quét 1 lần trên Roblox rồi thoát")
    parser.add_argument("--headless", action="store_true", help="Không mở cửa sổ OpenCV (chỉ in console và lưu ảnh)")
    args = parser.parse_args()

    settings = load_settings()
    if args.snapshot:
        return run_snapshot_test(settings, headless=args.headless)
    return run_live_test(
        settings,
        show_preview=args.preview,
        preview_scale=max(0.2, min(1.0, args.preview_scale)),
        once=args.once,
        headless=args.headless,
    )


if __name__ == "__main__":
    raise SystemExit(main())
