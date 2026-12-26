"""CLI entry point for Roblox Dual-Mode Auto-Clicker (Phase 5).

Integrates Mode 1 (`strength`) and Mode 2 (`pet_roll` + `BarTracker`), always starts
PAUSED (OFF) and honors `dry_run` from config/settings.json unless explicitly toggled
by the user in the menu or via --live / --dry-run flags.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

# Must be called before any GUI, window query, or screen capture APIs.
if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.bar_tracker import BarTracker
from core.capture import RobloxCapture, ensure_dpi_aware
from core.hotkey_manager import HotkeyManager
from core.input_driver import InputDriver
from core.matcher import TemplateMatcher
from modes.pet_roll_mode import PetRollMode
from modes.strength_mode import StrengthMode

SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.json"


def load_settings() -> Dict[str, Any]:
    with SETTINGS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    return f"{m}m{s:02d}s"


def print_window_status(settings: Dict[str, Any]) -> None:
    with RobloxCapture(settings, PROJECT_ROOT) as capture:
        profile = capture.profile
        if profile and isinstance(profile.get("client"), dict):
            pc = profile["client"]
            print(
                f"Cấu hình chuẩn : {pc.get('width')}x{pc.get('height')} "
                f"(chế độ={profile.get('mode')})"
            )
        else:
            print("Cấu hình chuẩn : CHƯA CÓ (hãy chạy python tools/calibrator.py)")

        rect = capture.find_window_rect(warn_if_missing=False)
        if rect is None:
            print(
                f"[CẢNH BÁO] Chưa tìm thấy cửa sổ '{capture.window_title}' đang hiển thị "
                "(đã đóng hoặc đang thu nhỏ)."
            )
        else:
            print(
                f"Roblox hiện tại: {rect['width']}x{rect['height']} "
                f"tại ({rect['left']}, {rect['top']})"
            )
            if capture.size_mismatch and capture.last_mismatch_message:
                print(f"[CẢNH BÁO] {capture.last_mismatch_message}")
                print("           Nên kéo lại đúng kích thước cũ hoặc chạy lại tools/calibrator.py.")
            else:
                print("Kích thước     : KHỚP chuẩn")


def print_controls_banner(
    mode_title: str,
    dry_run: bool,
    toggle_hotkey: str,
    exit_hotkey: str,
    failsafe: bool,
) -> None:
    mode_badge = "DRY_RUN (chỉ giả lập, KHÔNG gửi input)" if dry_run else "LIVE (GỬI INPUT THẬT)"
    print("\n" + "=" * 58)
    print(f"Chế độ chọn   : {mode_title}")
    print(f"Thực thi      : {mode_badge}")
    print("Trạng thái    : PAUSED (OFF) — sẵn sàng trong game rồi mới bấm bật")
    print(f"Bật / Tạm dừng: [{toggle_hotkey.upper()}] (có tiếng beep cao=ON, thấp=OFF)")
    print(f"Thoát hẳn     : [{exit_hotkey.upper()}] hoặc Ctrl+C")
    print(f"Fail-safe     : {'BẬT (kéo chuột về góc màn hình để dừng khẩn)' if failsafe else 'TẮT'}")
    print("=" * 58)


def run_mode(mode_key: str, settings: Dict[str, Any], dry_run: bool) -> int:
    start_t = time.monotonic()
    toggle_key = str(settings.get("toggle_hotkey", "f6")).upper()
    exit_key = str(settings.get("exit_hotkey", "f8")).upper()
    failsafe = bool(settings.get("input", {}).get("failsafe", True))

    if mode_key == "strength":
        mode_title = "Mode 1 - strength (nút tròn hand_x2)"
        needed_templates = [StrengthMode.TEMPLATE_NAME]
    elif mode_key == "pet_roll":
        mode_title = "Mode 2 - pet_roll (FSM + thanh lực Space + gift_2x)"
        needed_templates = [PetRollMode.TPL_THROW, PetRollMode.TPL_CANCEL, PetRollMode.TPL_GIFT]
    else:
        print(f"[LỖI] Mode không hợp lệ: {mode_key}")
        return 1

    print_window_status(settings)
    matcher = TemplateMatcher(settings, PROJECT_ROOT, names=needed_templates)

    with RobloxCapture(settings, PROJECT_ROOT) as capture:
        mode_holder: Dict[str, Any] = {"mode": None}

        def _on_pause() -> None:
            m = mode_holder["mode"]
            if m is not None:
                m.reset_state()

        def _on_toggle(is_on: bool) -> None:
            status = "RUNNING (ON)" if is_on else "PAUSED (OFF)"
            if is_on and capture.size_mismatch:
                print("[CẢNH BÁO] Kích thước cửa sổ Roblox đang lệch so với window_profile.json!")
            print(f"[TRẠNG THÁI] {mode_key} -> {status}")

        with HotkeyManager(settings, on_toggle=_on_toggle, on_pause=_on_pause) as hotkeys:
            driver = InputDriver(capture, settings, hotkeys.running_event, dry_run_override=dry_run)

            if mode_key == "strength":
                mode_obj: Any = StrengthMode(capture, driver, matcher, settings, PROJECT_ROOT)
                mode_holder["mode"] = mode_obj
                if not mode_obj.validate_setup():
                    return 1
            else:
                tracker = BarTracker(capture, driver, settings, PROJECT_ROOT)
                mode_obj = PetRollMode(
                    capture,
                    driver,
                    matcher,
                    settings,
                    PROJECT_ROOT,
                    minigame_handler=tracker.run_minigame,
                    minigame_reset_cb=tracker.reset,
                )
                mode_holder["mode"] = mode_obj
                if not mode_obj.validate_setup():
                    return 1
                if not tracker.validate_setup():
                    print("[CẢNH BÁO] Hãy kiểm tra lại bar_roi / rainbow_zone trước khi bật F6!")

            print_controls_banner(mode_title, dry_run, toggle_key, exit_key, failsafe)
            try:
                mode_obj.run_loop(hotkeys.running_event, hotkeys.exit_event)
            except KeyboardInterrupt:
                print("\n[INFO] Đã dừng bằng Ctrl+C.")
            finally:
                mode_obj.reset_state()

    elapsed = format_duration(time.monotonic() - start_t)
    print(f"\n=== Tóm tắt phiên ({mode_key}) | thời lượng={elapsed} ===")
    if mode_key == "strength":
        print(f"  - Tổng click hand_x2 : {mode_obj.click_count}")
        print(f"  - Anti-AFK đã gửi    : {mode_obj.anti_afk_count}")
        print(f"  - Log                : logs/strength_mode.log")
    else:
        print(f"  - Số lần ném (throw) : {mode_obj.throw_count}")
        print(f"  - Chu kỳ hoàn tất    : {mode_obj.roll_cycle_count}")
        print(f"  - Tổng click gift_2x : {mode_obj.gift_click_count}")
        print(f"  - Log                : logs/pet_roll_mode.log")
    print("=" * 48)
    return 0


def run_cli_menu(settings: Dict[str, Any], initial_dry_run: bool) -> int:
    dry_run = initial_dry_run
    toggle_key = str(settings.get("toggle_hotkey", "f6")).upper()
    exit_key = str(settings.get("exit_hotkey", "f8")).upper()

    while True:
        # Reload latest settings.json on return to menu so tuning edits apply cleanly.
        settings = load_settings()
        toggle_key = str(settings.get("toggle_hotkey", "f6")).upper()
        exit_key = str(settings.get("exit_hotkey", "f8")).upper()
        dry_label = "BẬT (an toàn, chỉ giả lập)" if dry_run else "TẮT (LIVE — gửi input thật!)"

        print("\n=== ROBLOX DUAL-MODE AUTO-CLICKER ===")
        print(f"Phím nóng : [{toggle_key}] Bật/Tạm dừng (mặc định PAUSED) | [{exit_key}] Thoát")
        print(f"dry_run   : {dry_label}")
        print("-" * 44)
        print("  1. Chạy Mode 1 (strength — nút tròn hand_x2)")
        print("  2. Chạy Mode 2 (pet_roll — FSM + thanh lực Space + gift_2x)")
        print("  3. Bật / Tắt dry_run cho phiên hiện tại")
        print("  4. Kiểm tra cửa sổ Roblox & kích thước chuẩn")
        print("  0. Thoát")
        choice = input("Chọn mục: ").strip()

        if choice == "1":
            run_mode("strength", settings, dry_run)
        elif choice == "2":
            run_mode("pet_roll", settings, dry_run)
        elif choice == "3":
            dry_run = not dry_run
            if not dry_run:
                print("[CẢNH BÁO] Đã TẮT dry_run -> phiên chạy kế tiếp sẽ gửi click/phím THẬT vào Roblox!")
            else:
                print("[AN TOÀN] Đã BẬT dry_run -> chỉ ghi log, không gửi input thật.")
        elif choice == "4":
            print()
            print_window_status(settings)
        elif choice == "0":
            print("Đã thoát.")
            return 0
        else:
            print("[CẢNH BÁO] Lựa chọn không hợp lệ.")


def main() -> int:
    ensure_dpi_aware()
    if not SETTINGS_PATH.exists():
        print(f"[LỖI] Không tìm thấy file cấu hình: {SETTINGS_PATH}")
        return 1

    parser = argparse.ArgumentParser(description="Roblox Dual-Mode Auto-Clicker (Windows / Python)")
    parser.add_argument("--mode", choices=["strength", "pet_roll"], default=None, help="Chạy thẳng Mode 1 hoặc Mode 2")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="Ép chạy giả lập (dry_run=True)")
    group.add_argument("--live", action="store_true", help="Chạy thật (dry_run=False)")
    args = parser.parse_args()

    settings = load_settings()
    effective_dry_run = bool(settings.get("dry_run", True))
    if args.dry_run:
        effective_dry_run = True
    elif args.live:
        effective_dry_run = False

    if args.mode is not None:
        return run_mode(args.mode, settings, effective_dry_run)
    return run_cli_menu(settings, effective_dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
