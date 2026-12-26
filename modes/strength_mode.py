"""Mode 1 (strength): detect circular hand_x2 bonus button and click once.

Scans `rois.strength_roi` every ~0.12-0.18s (configurable via settings.json),
clicks once when `hand_x2 >= threshold`, waits `post_click_cooldown_s`, logs
timestamp/score/coordinates to console and logs/strength_mode.log, and supports
optional anti-AFK (default: press Space once after 12 minutes idle while ON).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.capture import RobloxCapture, ensure_dpi_aware
from core.hotkey_manager import HotkeyManager
from core.input_driver import InputDriver
from core.matcher import TemplateMatcher


def _timestamp_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _interruptible_sleep(duration_s: float, exit_event: threading.Event) -> None:
    """Wait up to duration_s while waking immediately on exit_event."""
    if duration_s <= 0.0:
        return
    exit_event.wait(timeout=duration_s)


class StrengthMode:
    """Automation controller for Mode 1 (`strength`)."""

    TEMPLATE_NAME = "hand_x2"
    ROI_NAME = "strength_roi"

    def __init__(
        self,
        capture: RobloxCapture,
        input_driver: InputDriver,
        matcher: TemplateMatcher,
        settings: Dict[str, Any],
        project_root: Path = PROJECT_ROOT,
        log_path: Optional[Path] = None,
    ) -> None:
        self.capture = capture
        self.input_driver = input_driver
        self.matcher = matcher
        self.settings = settings
        self.project_root = Path(project_root)

        mode_cfg = settings.get("modes", {}).get("strength", {})
        self.scan_interval_s = max(0.05, float(mode_cfg.get("scan_interval_s", 0.15)))
        self.post_click_cooldown_s = max(0.1, float(mode_cfg.get("post_click_cooldown_s", 0.4)))
        self.status_log_interval_s = max(0.0, float(mode_cfg.get("status_log_interval_s", 1.5)))

        afk_cfg = settings.get("anti_afk", {})
        self.anti_afk_enabled = bool(afk_cfg.get("enabled", True))
        self.anti_afk_idle_s = max(5.0, float(afk_cfg.get("idle_seconds", 720.0)))
        self.anti_afk_key = str(afk_cfg.get("key", "space")).strip().lower()
        self.anti_afk_hold_ms = int(afk_cfg.get("key_hold_ms", 60))

        self.strength_roi = settings.get("rois", {}).get(self.ROI_NAME)
        self.log_path = log_path or (self.project_root / "logs" / "strength_mode.log")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        self._state_lock = threading.Lock()
        self._cooldown_until_t = 0.0
        self._next_scan_t = 0.0
        self._last_action_t: Optional[float] = None
        self._was_running = False
        self._last_fg_warn_t = 0.0
        self._last_size_warn_t = 0.0
        self._last_status_log_t = 0.0

        self.click_count = 0
        self.anti_afk_count = 0
        self.last_score: Optional[float] = None

    def _write_log(self, line: str) -> None:
        entry = f"{_timestamp_str()} | {line}"
        print(entry)
        try:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(entry + "\n")
        except Exception as exc:
            print(f"[CẢNH BÁO] Không ghi được log {self.log_path}: {exc}")

    def validate_setup(self) -> bool:
        """Check template/ROI presence and print helpful warnings without blocking."""
        ok = True
        if not self.matcher.has_template(self.TEMPLATE_NAME):
            print(f"[LỖI] Chưa nạp được template '{self.TEMPLATE_NAME}'. Kiểm tra assets/templates/ và settings.json.")
            ok = False
        if not isinstance(self.strength_roi, dict):
            print(f"[LỖI] Chưa hiệu chuẩn 'rois.{self.ROI_NAME}' trong config/settings.json.")
            ok = False
            return ok

        profile = self.capture.profile or {}
        pc = profile.get("client", {})
        cw = int(pc.get("width", 0))
        ch = int(pc.get("height", 0))
        if cw > 0 and ch > 0 and self.matcher.has_template(self.TEMPLATE_NAME):
            rw = int(round(float(self.strength_roi["w"]) * cw))
            rh = int(round(float(self.strength_roi["h"]) * ch))
            tpl = self.matcher._templates.get(self.TEMPLATE_NAME)
            if tpl is not None and tpl.variants:
                base_var = min(tpl.variants, key=lambda v: abs(v.scale - 1.0))
                if rw < base_var.orig_w or rh < base_var.orig_h:
                    print(
                        f"[CẢNH BÁO] ROI '{self.ROI_NAME}' ({rw}x{rh}px) nhỏ hơn mẫu "
                        f"'{self.TEMPLATE_NAME}' ({base_var.orig_w}x{base_var.orig_h}px ở scale={base_var.scale:.2f})."
                    )
                elif (rw - base_var.orig_w) < 20 or (rh - base_var.orig_h) < 20:
                    print(
                        f"[LƯU Ý] ROI '{self.ROI_NAME}' ({rw}x{rh}px) khá sát mẫu "
                        f"'{self.TEMPLATE_NAME}' ({base_var.orig_w}x{base_var.orig_h}px) — nếu nút xê dịch có thể bị hụt."
                    )
        return ok

    def reset_state(self) -> None:
        """Immediately reset cooldown and anti-AFK anchor (called when paused)."""
        with self._state_lock:
            self._cooldown_until_t = 0.0
            self._next_scan_t = 0.0
            self._last_action_t = None
            self._last_status_log_t = 0.0
            self._was_running = False

    def _run_anti_afk_if_due(self, now: float) -> bool:
        if not self.anti_afk_enabled or self._last_action_t is None:
            return False
        idle_s = now - self._last_action_t
        if idle_s < self.anti_afk_idle_s:
            return False

        mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
        sent = self.input_driver.press_key(
            self.anti_afk_key,
            hold_ms=self.anti_afk_hold_ms,
            label="anti_afk",
            check_foreground=True,
        )
        if sent:
            self.anti_afk_count += 1
            self._last_action_t = time.monotonic()
            self._cooldown_until_t = self._last_action_t + self.post_click_cooldown_s
            self._write_log(
                f"ANTI_AFK | {mode_tag} | key={self.anti_afk_key} | hold={self.anti_afk_hold_ms}ms | "
                f"idle={idle_s:.1f}s | count={self.anti_afk_count}"
            )
            return True
        return False

    def step(self, running_event: threading.Event, exit_event: threading.Event) -> float:
        """Run a single non-blocking step and return suggested sleep seconds."""
        if exit_event.is_set():
            return 0.0

        if not running_event.is_set():
            if self._was_running:
                self.reset_state()
            return 0.05

        now = time.monotonic()
        with self._state_lock:
            if not self._was_running:
                # Fresh resume -> anchor anti-AFK timer to now so we don't jump immediately.
                self._was_running = True
                self._last_action_t = now
                self._cooldown_until_t = 0.0
                self._next_scan_t = now

            if now < self._cooldown_until_t:
                return min(0.05, self._cooldown_until_t - now)
            if now < self._next_scan_t:
                return min(0.05, self._next_scan_t - now)

        if not isinstance(self.strength_roi, dict):
            return 0.25

        # In LIVE mode, never scan/click while user is focused on another window (Alt-Tab).
        if not self.input_driver.dry_run and not self.capture.is_foreground():
            if now - self._last_fg_warn_t >= 5.0:
                self._last_fg_warn_t = now
                print("[MODE 1] Đang tạm chờ vì cửa sổ Roblox không ở foreground (Alt-Tab / thu nhỏ).")
            return 0.2

        grabbed = self.capture.grab_roi_with_meta(self.strength_roi)
        if grabbed is None:
            if now - self._last_size_warn_t >= 5.0:
                self._last_size_warn_t = now
                print("[MODE 1] Chưa chụp được vùng strength_roi (Roblox đang ẩn hoặc thu nhỏ).")
            return 0.2

        roi_bgr, meta = grabbed
        if not running_event.is_set() or exit_event.is_set():
            return 0.05

        res = self.matcher.match(self.TEMPLATE_NAME, roi_bgr)
        if res is None:
            if now - self._last_size_warn_t >= 5.0:
                self._last_size_warn_t = now
                print(
                    f"[MODE 1] Không thể so khớp '{self.TEMPLATE_NAME}' trong '{self.ROI_NAME}' "
                    f"(ROI hiện tại {meta['width']}x{meta['height']}px)."
                )
            with self._state_lock:
                self._next_scan_t = time.monotonic() + self.scan_interval_s
            return self.scan_interval_s

        self.last_score = res.score
        if res.found and running_event.is_set():
            client_px = meta["client_x"] + res.center_x
            client_py = meta["client_y"] + res.center_y
            norm_x = client_px / float(max(1, meta["client_w"] - 1))
            norm_y = client_py / float(max(1, meta["client_h"] - 1))

            mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
            clicked = self.input_driver.safe_click(
                norm_x,
                norm_y,
                label=f"{self.TEMPLATE_NAME} score={res.score:.3f}",
                check_foreground=(not self.input_driver.dry_run),
            )
            after_t = time.monotonic()
            if clicked:
                self.click_count += 1
                with self._state_lock:
                    self._last_action_t = after_t
                    self._cooldown_until_t = after_t + self.post_click_cooldown_s
                    self._next_scan_t = self._cooldown_until_t
                self._write_log(
                    f"CLICK | {mode_tag} | score={res.score:.4f} | thr={res.threshold:.2f} | "
                    f"scale={res.scale:.2f} | norm=({norm_x:.4f},{norm_y:.4f}) | "
                    f"px=({client_px},{client_py}) | match={res.elapsed_ms:.1f}ms | count={self.click_count}"
                )
                return self.post_click_cooldown_s

            # Click skipped (paused, failsafe, or lost foreground) -> retry after scan interval.
            with self._state_lock:
                self._next_scan_t = after_t + self.scan_interval_s
            return self.scan_interval_s

        # No bonus button matched -> check anti-AFK if idle too long while ON.
        now_after = time.monotonic()
        if self.status_log_interval_s > 0.0 and (now_after - self._last_status_log_t) >= self.status_log_interval_s:
            self._last_status_log_t = now_after
            mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
            print(
                f"[MODE 1] RUNNING ({mode_tag}) | {self.TEMPLATE_NAME}={res.score:.3f}/{res.threshold:.2f} "
                f"(scale={res.scale:.2f}, roi={meta['width']}x{meta['height']}px, {res.elapsed_ms:.1f}ms) | "
                f"clicks={self.click_count}"
            )

        if running_event.is_set() and self._run_anti_afk_if_due(now_after):
            return self.post_click_cooldown_s

        with self._state_lock:
            self._next_scan_t = time.monotonic() + self.scan_interval_s
        return self.scan_interval_s

    def run_loop(self, running_event: threading.Event, exit_event: threading.Event) -> None:
        """Run Mode 1 loop until exit_event is set."""
        mode_tag = "DRY_RUN (chỉ giả lập)" if self.input_driver.dry_run else "LIVE (CLICK THẬT)"
        afk_info = f"BẬT ({self.anti_afk_idle_s:.0f}s -> '{self.anti_afk_key}')" if self.anti_afk_enabled else "TẮT"
        print(
            f"[MODE 1] Đã sẵn sàng | Chế độ={mode_tag} | Quét={self.scan_interval_s:.2f}s | "
            f"Cooldown={self.post_click_cooldown_s:.2f}s | Anti-AFK={afk_info}"
        )
        print(f"[MODE 1] File log: {self.log_path}")

        try:
            while not exit_event.is_set():
                wait_s = self.step(running_event, exit_event)
                _interruptible_sleep(wait_s, exit_event)
        except KeyboardInterrupt:
            print("\n[MODE 1] Đã dừng bằng Ctrl+C.")
        finally:
            self.reset_state()


def _load_settings(project_root: Path) -> Dict[str, Any]:
    path = project_root / "config" / "settings.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ensure_dpi_aware()
    parser = argparse.ArgumentParser(description="Chạy độc lập Mode 1 (strength) để kiểm duyệt Phase 2")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="Ép chạy giả lập (không click/nhấn phím thật)")
    group.add_argument("--live", action="store_true", help="Bật click thật (ghi đè dry_run trong settings.json)")
    args = parser.parse_args()

    settings = _load_settings(PROJECT_ROOT)
    dry_run_override: Optional[bool] = None
    if args.dry_run:
        dry_run_override = True
    elif args.live:
        dry_run_override = False

    effective_dry_run = bool(settings.get("dry_run", True)) if dry_run_override is None else dry_run_override
    print("\n=== Mode 1: Strength (Phase 2) ===")
    if not effective_dry_run:
        print("[CẢNH BÁO] Đang ở chế độ LIVE — sẽ gửi CLICK và phím thật vào Roblox khi bật F6!")
    else:
        print("[AN TOÀN] Đang ở chế độ DRY_RUN — chỉ ghi log, không gửi input thật.")

    matcher = TemplateMatcher(settings, PROJECT_ROOT, names=[StrengthMode.TEMPLATE_NAME])
    with RobloxCapture(settings, PROJECT_ROOT) as capture:
        mode_holder: Dict[str, Optional[StrengthMode]] = {"mode": None}

        def _on_pause() -> None:
            if mode_holder["mode"] is not None:
                mode_holder["mode"].reset_state()

        with HotkeyManager(settings, on_pause=_on_pause) as hotkeys:
            driver = InputDriver(capture, settings, hotkeys.running_event, dry_run_override=dry_run_override)
            mode = StrengthMode(capture, driver, matcher, settings, PROJECT_ROOT)
            mode_holder["mode"] = mode
            if not mode.validate_setup():
                return 1

            print(
                f"Trạng thái ban đầu: PAUSED (OFF) | "
                f"Nhấn [{hotkeys.toggle_hotkey.upper()}] để BẬT/TẮT | "
                f"Nhấn [{hotkeys.exit_hotkey.upper()}] để thoát."
            )
            mode.run_loop(hotkeys.running_event, hotkeys.exit_event)

    print("[OK] Đã thoát Mode 1 an toàn.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
