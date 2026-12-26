"""Global hotkey manager for ON/OFF toggle and clean exit.

Uses keyboard.add_hotkey() (never polls is_pressed()), applies monotonic debounce,
coordinates state via threading.Event, starts PAUSED (OFF) by default, and plays
winsound.Beep feedback on a daemon thread.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

import keyboard


class HotkeyManager:
    """Manages global toggle (default F6) and exit (default F8) hotkeys."""

    def __init__(
        self,
        settings: Dict[str, Any],
        on_toggle: Optional[Callable[[bool], None]] = None,
        on_pause: Optional[Callable[[], None]] = None,
        on_exit: Optional[Callable[[], None]] = None,
    ) -> None:
        self.toggle_hotkey = str(settings.get("toggle_hotkey", "f6")).strip().lower()
        self.exit_hotkey = str(settings.get("exit_hotkey", "f8")).strip().lower()
        self.debounce_s = max(0.05, float(settings.get("hotkey_debounce_s", 0.3)))

        beep_cfg = settings.get("beep", {})
        self.beep_enabled = bool(beep_cfg.get("enabled", True))
        self.on_freq_hz = int(beep_cfg.get("on_freq_hz", 1000))
        self.on_duration_ms = int(beep_cfg.get("on_duration_ms", 120))
        self.off_freq_hz = int(beep_cfg.get("off_freq_hz", 500))
        self.off_duration_ms = int(beep_cfg.get("off_duration_ms", 150))

        self.on_toggle = on_toggle
        self.on_pause = on_pause
        self.on_exit = on_exit

        # Always start PAUSED (OFF) until user explicitly presses toggle_hotkey.
        self.running_event = threading.Event()
        self.exit_event = threading.Event()

        self._lock = threading.Lock()
        self._last_toggle_t = 0.0
        self._hooks: list[Any] = []
        self._started = False

    def _play_beep(self, freq_hz: int, duration_ms: int) -> None:
        if not self.beep_enabled or sys.platform != "win32":
            return

        def _worker() -> None:
            try:
                import winsound

                winsound.Beep(max(37, min(32767, int(freq_hz))), max(10, int(duration_ms)))
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_toggle(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self.exit_event.is_set():
                return
            if now - self._last_toggle_t < self.debounce_s:
                return
            self._last_toggle_t = now
            new_state = not self.running_event.is_set()
            if new_state:
                self.running_event.set()
            else:
                self.running_event.clear()

        if new_state:
            self._play_beep(self.on_freq_hz, self.on_duration_ms)
            print(f"[HOTKEY] [{self.toggle_hotkey.upper()}] -> ĐÃ BẬT (RUNNING)")
        else:
            self._play_beep(self.off_freq_hz, self.off_duration_ms)
            print(f"[HOTKEY] [{self.toggle_hotkey.upper()}] -> TẠM DỪNG (PAUSED)")
            if self.on_pause is not None:
                try:
                    self.on_pause()
                except Exception as exc:
                    print(f"[CẢNH BÁO] Lỗi callback on_pause: {exc}")

        if self.on_toggle is not None:
            try:
                self.on_toggle(new_state)
            except Exception as exc:
                print(f"[CẢNH BÁO] Lỗi callback on_toggle: {exc}")

    def _handle_exit(self) -> None:
        with self._lock:
            if self.exit_event.is_set():
                return
            self.running_event.clear()
            self.exit_event.set()

        self._play_beep(self.off_freq_hz, self.off_duration_ms)
        print(f"[HOTKEY] [{self.exit_hotkey.upper()}] -> ĐANG THOÁT AN TOÀN...")
        if self.on_pause is not None:
            try:
                self.on_pause()
            except Exception:
                pass
        if self.on_exit is not None:
            try:
                self.on_exit()
            except Exception:
                pass

    def pause(self, play_sound: bool = False, reason: str = "") -> None:
        """Force PAUSED (OFF) state and invoke on_pause callback."""
        with self._lock:
            was_running = self.running_event.is_set()
            self.running_event.clear()
        if was_running:
            if play_sound:
                self._play_beep(self.off_freq_hz, self.off_duration_ms)
            suffix = f" ({reason})" if reason else ""
            print(f"[TRẠNG THÁI] TẠM DỪNG (PAUSED){suffix}")
            if self.on_pause is not None:
                try:
                    self.on_pause()
                except Exception as exc:
                    print(f"[CẢNH BÁO] Lỗi callback on_pause: {exc}")

    def request_exit(self) -> None:
        self._handle_exit()

    def is_running(self) -> bool:
        return self.running_event.is_set() and not self.exit_event.is_set()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._hooks.append(keyboard.add_hotkey(self.toggle_hotkey, self._handle_toggle, suppress=False))
            self._hooks.append(keyboard.add_hotkey(self.exit_hotkey, self._handle_exit, suppress=False))
            self._started = True

    def stop(self) -> None:
        with self._lock:
            self.running_event.clear()
            for hook in self._hooks:
                try:
                    keyboard.remove_hotkey(hook)
                except Exception:
                    pass
            self._hooks.clear()
            self._started = False

    def __enter__(self) -> "HotkeyManager":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
