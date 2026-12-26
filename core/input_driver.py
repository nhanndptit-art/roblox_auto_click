"""Safe input driver wrapping pydirectinput.

Respects dry_run and running_event flags, sets pydirectinput.FAILSAFE from config,
disables pydirectinput's hidden 0.1s PAUSE delay, applies 1px hover offset + ±2px
jitter + 50-90ms mouse hold, and always releases pressed buttons/keys on error or pause.
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any, Dict, Optional

import pydirectinput

from core.capture import RobloxCapture, ensure_dpi_aware


def _precise_hold(duration_s: float) -> None:
    """Sleep accurately for short key/button holds using time.perf_counter()."""
    if duration_s <= 0.0:
        return
    deadline = time.perf_counter() + duration_s
    if duration_s > 0.004:
        time.sleep(duration_s - 0.002)
    while time.perf_counter() < deadline:
        pass


class InputDriver:
    """Guarded external input sender for Roblox PC."""

    def __init__(
        self,
        capture: RobloxCapture,
        settings: Dict[str, Any],
        running_event: threading.Event,
        dry_run_override: Optional[bool] = None,
    ) -> None:
        ensure_dpi_aware()
        self.capture = capture
        self.running_event = running_event
        self._lock = threading.Lock()

        input_cfg = settings.get("input", {})
        self.failsafe = bool(input_cfg.get("failsafe", True))
        self.hover_offset_px = max(0, int(input_cfg.get("hover_offset_px", 1)))
        self.hover_delay_ms = max(0, float(input_cfg.get("hover_delay_ms", 25)))
        self.click_jitter_px = max(0, int(input_cfg.get("click_jitter_px", 2)))
        self.click_hold_ms_min = max(10, int(input_cfg.get("click_hold_ms_min", 50)))
        self.click_hold_ms_max = max(self.click_hold_ms_min, int(input_cfg.get("click_hold_ms_max", 90)))
        self.default_key_hold_ms = max(10, int(input_cfg.get("key_hold_ms", 60)))

        cfg_dry_run = bool(settings.get("dry_run", True))
        self.dry_run = cfg_dry_run if dry_run_override is None else bool(dry_run_override)

        pydirectinput.FAILSAFE = self.failsafe
        # Disable pydirectinput's default 0.1s sleep after every call so timing stays crisp.
        pydirectinput.PAUSE = 0.0

        self.failsafe_triggered = False
        self.last_action_time = time.monotonic()

    def set_dry_run(self, enabled: bool) -> None:
        self.dry_run = bool(enabled)

    def reset_idle_timer(self) -> None:
        self.last_action_time = time.monotonic()

    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_action_time

    def _clamp_to_client(self, x: int, y: int, rect: Dict[str, int]) -> tuple[int, int]:
        min_x = rect["left"]
        min_y = rect["top"]
        max_x = rect["left"] + max(0, rect["width"] - 1)
        max_y = rect["top"] + max(0, rect["height"] - 1)
        return max(min_x, min(max_x, x)), max(min_y, min(max_y, y))

    def safe_click(
        self,
        norm_x: float,
        norm_y: float,
        label: str = "",
        check_foreground: bool = True,
    ) -> bool:
        """Click once at normalized (0.0 -> 1.0) Roblox client coordinate."""
        if not self.running_event.is_set():
            return False

        mapped = self.capture.norm_to_screen(norm_x, norm_y)
        if mapped is None:
            return False
        base_x, base_y, rect = mapped

        jx = random.randint(-self.click_jitter_px, self.click_jitter_px) if self.click_jitter_px > 0 else 0
        jy = random.randint(-self.click_jitter_px, self.click_jitter_px) if self.click_jitter_px > 0 else 0
        tx, ty = self._clamp_to_client(base_x + jx, base_y + jy, rect)

        ox = self.hover_offset_px if tx + self.hover_offset_px < rect["left"] + rect["width"] else -self.hover_offset_px
        oy = self.hover_offset_px if ty + self.hover_offset_px < rect["top"] + rect["height"] else -self.hover_offset_px
        hx, hy = self._clamp_to_client(tx + ox, ty + oy, rect)

        hold_ms = random.randint(self.click_hold_ms_min, self.click_hold_ms_max)
        tag = f" [{label}]" if label else ""

        if self.dry_run:
            print(
                f"[DRY_RUN] Click{tag} norm=({norm_x:.4f}, {norm_y:.4f}) "
                f"screen=({tx}, {ty}) hover=({hx}, {hy}) jitter=({jx:+d},{jy:+d}) hold={hold_ms}ms"
            )
            self.last_action_time = time.monotonic()
            return True

        if check_foreground and not self.capture.is_foreground():
            print(f"[INPUT] Bỏ qua click{tag}: cửa sổ Roblox không ở foreground.")
            return False

        with self._lock:
            if not self.running_event.is_set():
                return False
            pressed = False
            try:
                pydirectinput.moveTo(hx, hy)
                if self.hover_delay_ms > 0.0:
                    _precise_hold(self.hover_delay_ms / 1000.0)
                if not self.running_event.is_set():
                    return False
                if check_foreground and not self.capture.is_foreground():
                    return False

                pydirectinput.moveTo(tx, ty)
                pydirectinput.mouseDown(button="left")
                pressed = True
                _precise_hold(hold_ms / 1000.0)
                self.last_action_time = time.monotonic()
                return True
            except pydirectinput.FailSafeException:
                self.failsafe_triggered = True
                self.running_event.clear()
                print("[FAILSAFE] Chuột đã đưa về góc màn hình. Đã dừng gửi input ngay!")
                return False
            finally:
                if pressed:
                    try:
                        pydirectinput.mouseUp(button="left")
                    except Exception:
                        pass

    def press_key(
        self,
        key: str,
        hold_ms: Optional[int] = None,
        label: str = "",
        check_foreground: bool = True,
    ) -> bool:
        """Press and release a keyboard key once, respecting dry_run and running_event."""
        if not self.running_event.is_set():
            return False

        norm_key = str(key).strip().lower()
        dur_ms = self.default_key_hold_ms if hold_ms is None else max(5, int(hold_ms))
        tag = f" [{label}]" if label else ""

        if self.dry_run:
            print(f"[DRY_RUN] Phím{tag} key='{norm_key}' hold={dur_ms}ms")
            self.last_action_time = time.monotonic()
            return True

        if check_foreground and not self.capture.is_foreground():
            print(f"[INPUT] Bỏ qua phím '{norm_key}'{tag}: cửa sổ Roblox không ở foreground.")
            return False

        with self._lock:
            if not self.running_event.is_set():
                return False
            pressed = False
            try:
                pydirectinput.keyDown(norm_key)
                pressed = True
                _precise_hold(dur_ms / 1000.0)
                self.last_action_time = time.monotonic()
                return True
            except pydirectinput.FailSafeException:
                self.failsafe_triggered = True
                self.running_event.clear()
                print("[FAILSAFE] Kích hoạt fail-safe khi gửi phím. Đã dừng gửi input ngay!")
                return False
            finally:
                if pressed:
                    try:
                        pydirectinput.keyUp(norm_key)
                    except Exception:
                        pass
