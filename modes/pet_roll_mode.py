"""Mode 2 (pet_roll) FSM skeleton.

States:
  - UNKNOWN        : safe recovery; passively detects throw_btn / cancel_lbl / gift_2x.
  - IDLE_THROW     : detects throw_btn -> presses E (or clicks) -> confirms cancel_lbl within 2s.
  - MINIGAME_TIMING: placeholder log for Phase 3 (user presses Space); Phase 4 plugs in bar_tracker.
  - ROLLING_FLIGHT : scans gift_2x in flight_roi -> clicks once + cooldown; checks throw_btn to return.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.capture import RobloxCapture, ensure_dpi_aware
from core.hotkey_manager import HotkeyManager
from core.input_driver import InputDriver
from core.matcher import MatchResult, TemplateMatcher


class RollState(str, Enum):
    UNKNOWN = "UNKNOWN"
    IDLE_THROW = "IDLE_THROW"
    MINIGAME_TIMING = "MINIGAME_TIMING"
    ROLLING_FLIGHT = "ROLLING_FLIGHT"


def _timestamp_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _interruptible_sleep(duration_s: float, exit_event: threading.Event) -> None:
    if duration_s <= 0.0:
        return
    exit_event.wait(timeout=duration_s)


MinigameHandler = Callable[["PetRollMode", threading.Event, threading.Event], RollState]


class PetRollMode:
    """Finite-state-machine controller for Mode 2 (`pet_roll`)."""

    TPL_THROW = "throw_btn"
    TPL_CANCEL = "cancel_lbl"
    TPL_GIFT = "gift_2x"

    ROI_THROW = "throw_roi"
    ROI_CANCEL = "cancel_roi"
    ROI_FLIGHT = "flight_roi"

    def __init__(
        self,
        capture: RobloxCapture,
        input_driver: InputDriver,
        matcher: TemplateMatcher,
        settings: Dict[str, Any],
        project_root: Path = PROJECT_ROOT,
        log_path: Optional[Path] = None,
        minigame_handler: Optional[MinigameHandler] = None,
        minigame_reset_cb: Optional[Callable[[], None]] = None,
    ) -> None:
        self.capture = capture
        self.input_driver = input_driver
        self.matcher = matcher
        self.settings = settings
        self.project_root = Path(project_root)

        cfg = settings.get("modes", {}).get("pet_roll", {})
        self.throw_method = str(cfg.get("throw_method", "key_e")).strip().lower()
        if self.throw_method not in ("key_e", "click"):
            print(f"[CẢNH BÁO] throw_method='{self.throw_method}' không hợp lệ, chuyển về 'key_e'.")
            self.throw_method = "key_e"
        self.throw_key = str(cfg.get("throw_key", "e")).strip().lower()
        self.throw_confirm_timeout_s = max(0.5, float(cfg.get("throw_confirm_timeout_s", 2.0)))
        self.throw_confirm_poll_s = max(0.03, float(cfg.get("throw_confirm_poll_s", 0.08)))
        self.throw_retry_cooldown_s = max(0.1, float(cfg.get("throw_retry_cooldown_s", 0.8)))
        self.cancel_gone_confirm_s = max(0.1, float(cfg.get("cancel_gone_confirm_s", 0.4)))
        self.minigame_placeholder_timeout_s = max(5.0, float(cfg.get("minigame_placeholder_timeout_s", 30.0)))
        self.flight_scan_interval_s = max(0.05, float(cfg.get("flight_scan_interval_s", 0.12)))
        self.flight_check_throw_interval_s = max(0.15, float(cfg.get("flight_check_throw_interval_s", 0.4)))
        self.post_click_cooldown_s = max(0.1, float(cfg.get("post_click_cooldown_s", 0.4)))
        self.flight_timeout_s = max(10.0, float(cfg.get("flight_timeout_s", 90.0)))
        self.unknown_retry_interval_s = max(0.1, float(cfg.get("unknown_retry_interval_s", 0.5)))
        self.status_log_interval_s = max(0.0, float(cfg.get("status_log_interval_s", 1.5)))

        afk_cfg = settings.get("anti_afk", {})
        self.anti_afk_enabled = bool(afk_cfg.get("enabled", True))
        self.anti_afk_idle_s = max(5.0, float(afk_cfg.get("idle_seconds", 720.0)))
        self.anti_afk_key = str(afk_cfg.get("key", "space")).strip().lower()
        self.anti_afk_hold_ms = int(afk_cfg.get("key_hold_ms", 60))

        rois = settings.get("rois", {})
        self.throw_roi = rois.get(self.ROI_THROW)
        self.cancel_roi = rois.get(self.ROI_CANCEL)
        self.flight_roi = rois.get(self.ROI_FLIGHT)

        self.minigame_handler = minigame_handler
        self.minigame_reset_cb = minigame_reset_cb

        self.log_path = log_path or (self.project_root / "logs" / "pet_roll_mode.log")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        self._state_lock = threading.Lock()
        self.state = RollState.UNKNOWN
        self._state_entered_t = time.monotonic()
        self._was_running = False
        self._cooldown_until_t = 0.0
        self._awaiting_throw_confirm = False
        self._throw_sent_t = 0.0
        self._cancel_missing_since_t: Optional[float] = None
        self._minigame_logged = False
        self._last_throw_check_t = 0.0
        self._last_status_log_t = 0.0
        self._last_fg_warn_t = 0.0
        self._last_action_t: Optional[float] = None

        self.throw_count = 0
        self.gift_click_count = 0
        self.roll_cycle_count = 0
        self.last_scores: Dict[str, Optional[float]] = {
            self.TPL_THROW: None,
            self.TPL_CANCEL: None,
            self.TPL_GIFT: None,
        }

    def _write_log(self, line: str) -> None:
        entry = f"{_timestamp_str()} | {line}"
        print(entry)
        try:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(entry + "\n")
        except Exception as exc:
            print(f"[CẢNH BÁO] Không ghi được log {self.log_path}: {exc}")

    def _set_state(self, new_state: RollState, reason: str = "") -> None:
        now = time.monotonic()
        old = self.state
        if new_state == old:
            return
        self.state = new_state
        self._state_entered_t = now
        self._awaiting_throw_confirm = False
        self._cancel_missing_since_t = None
        self._minigame_logged = False
        self._last_throw_check_t = 0.0
        if old == RollState.ROLLING_FLIGHT and new_state == RollState.IDLE_THROW:
            self.roll_cycle_count += 1
        suffix = f" ({reason})" if reason else ""
        self._write_log(f"STATE | {old.value} -> {new_state.value}{suffix}")

    def reset_state(self) -> None:
        """Reset FSM to safe UNKNOWN state and clear timers/buffers immediately."""
        with self._state_lock:
            self.state = RollState.UNKNOWN
            self._state_entered_t = time.monotonic()
            self._was_running = False
            self._cooldown_until_t = 0.0
            self._awaiting_throw_confirm = False
            self._throw_sent_t = 0.0
            self._cancel_missing_since_t = None
            self._minigame_logged = False
            self._last_throw_check_t = 0.0
            self._last_status_log_t = 0.0
            self._last_action_t = None
        if self.minigame_reset_cb is not None:
            try:
                self.minigame_reset_cb()
            except Exception as exc:
                print(f"[CẢNH BÁO] Lỗi reset minigame_reset_cb: {exc}")

    def validate_setup(self) -> bool:
        ok = True
        for tpl_name in (self.TPL_THROW, self.TPL_CANCEL, self.TPL_GIFT):
            if not self.matcher.has_template(tpl_name):
                print(f"[LỖI] Chưa nạp được template '{tpl_name}'. Kiểm tra assets/templates/ và settings.json.")
                ok = False

        profile = self.capture.profile or {}
        pc = profile.get("client", {})
        cw = int(pc.get("width", 0))
        ch = int(pc.get("height", 0))
        checks = [
            (self.ROI_THROW, self.throw_roi, self.TPL_THROW),
            (self.ROI_CANCEL, self.cancel_roi, self.TPL_CANCEL),
            (self.ROI_FLIGHT, self.flight_roi, self.TPL_GIFT),
        ]
        for roi_name, roi_cfg, tpl_name in checks:
            if not isinstance(roi_cfg, dict):
                print(f"[LỖI] Chưa hiệu chuẩn 'rois.{roi_name}' trong config/settings.json.")
                ok = False
                continue
            if cw > 0 and ch > 0 and self.matcher.has_template(tpl_name):
                rw = int(round(float(roi_cfg["w"]) * cw))
                rh = int(round(float(roi_cfg["h"]) * ch))
                tpl = self.matcher._templates.get(tpl_name)
                if tpl is not None and tpl.variants:
                    base_var = min(tpl.variants, key=lambda v: abs(v.scale - 1.0))
                    if rw < base_var.orig_w or rh < base_var.orig_h:
                        print(
                            f"[CẢNH BÁO] ROI '{roi_name}' ({rw}x{rh}px) nhỏ hơn mẫu '{tpl_name}' "
                            f"({base_var.orig_w}x{base_var.orig_h}px ở scale={base_var.scale:.2f}). "
                            "Sẽ không thể nhận diện mẫu này cho đến khi nới rộng ROI!"
                        )
        return ok

    def _scan_roi(
        self,
        tpl_name: str,
        norm_roi: Optional[Dict[str, float]],
    ) -> Tuple[Optional[MatchResult], Optional[Dict[str, int]]]:
        if not isinstance(norm_roi, dict):
            return None, None
        grabbed = self.capture.grab_roi_with_meta(norm_roi)
        if grabbed is None:
            return None, None
        roi_bgr, meta = grabbed
        res = self.matcher.match(tpl_name, roi_bgr)
        self.last_scores[tpl_name] = None if res is None else res.score
        return res, meta

    def _result_to_client_norm(self, res: MatchResult, meta: Dict[str, int]) -> Tuple[float, float, int, int]:
        client_px = meta["client_x"] + res.center_x
        client_py = meta["client_y"] + res.center_y
        norm_x = client_px / float(max(1, meta["client_w"] - 1))
        norm_y = client_py / float(max(1, meta["client_h"] - 1))
        return norm_x, norm_y, client_px, client_py

    def _maybe_log_status(self, now: float) -> None:
        if self.status_log_interval_s <= 0.0:
            return
        if now - self._last_status_log_t < self.status_log_interval_s:
            return
        self._last_status_log_t = now
        mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
        elapsed = now - self._state_entered_t

        def _fmt(name: str) -> str:
            val = self.last_scores.get(name)
            return "N/A" if val is None else f"{val:.3f}"

        print(
            f"[MODE 2] {self.state.value:<15} ({mode_tag}, {elapsed:4.1f}s) | "
            f"throw={_fmt(self.TPL_THROW)} cancel={_fmt(self.TPL_CANCEL)} gift={_fmt(self.TPL_GIFT)} | "
            f"throws={self.throw_count} gifts={self.gift_click_count} cycles={self.roll_cycle_count}"
        )

    def _maybe_anti_afk_idle(self, now: float) -> bool:
        """Anti-AFK is only allowed safely inside IDLE_THROW."""
        if not self.anti_afk_enabled or self._last_action_t is None:
            return False
        if self.state != RollState.IDLE_THROW:
            return False
        idle_s = now - self._last_action_t
        if idle_s < self.anti_afk_idle_s:
            return False
        mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
        if self.input_driver.press_key(self.anti_afk_key, hold_ms=self.anti_afk_hold_ms, label="anti_afk"):
            self._last_action_t = time.monotonic()
            self._write_log(f"ANTI_AFK | {mode_tag} | key={self.anti_afk_key} | idle={idle_s:.1f}s")
            return True
        return False

    def _step_unknown(self, now: float) -> float:
        throw_res, _ = self._scan_roi(self.TPL_THROW, self.throw_roi)
        if throw_res is not None and throw_res.found:
            self._set_state(RollState.IDLE_THROW, f"thấy throw_btn={throw_res.score:.3f}")
            return 0.05

        cancel_res, _ = self._scan_roi(self.TPL_CANCEL, self.cancel_roi)
        if cancel_res is not None and cancel_res.found:
            self._set_state(RollState.MINIGAME_TIMING, f"thấy cancel_lbl={cancel_res.score:.3f}")
            return 0.05

        gift_res, _ = self._scan_roi(self.TPL_GIFT, self.flight_roi)
        if gift_res is not None and gift_res.found:
            self._set_state(RollState.ROLLING_FLIGHT, f"thấy gift_2x={gift_res.score:.3f}")
            return 0.05

        self._maybe_log_status(now)
        return self.unknown_retry_interval_s

    def _step_idle_throw(self, now: float, running_event: threading.Event) -> float:
        if self._awaiting_throw_confirm:
            cancel_res, _ = self._scan_roi(self.TPL_CANCEL, self.cancel_roi)
            if cancel_res is not None and cancel_res.found:
                self._set_state(RollState.MINIGAME_TIMING, f"xác nhận cancel_lbl={cancel_res.score:.3f}")
                return 0.03

            if now - self._throw_sent_t >= self.throw_confirm_timeout_s:
                self._awaiting_throw_confirm = False
                self._cooldown_until_t = now + self.throw_retry_cooldown_s
                self._write_log(
                    f"THROW_UNCONFIRMED | Quá {self.throw_confirm_timeout_s:.1f}s chưa thấy cancel_lbl "
                    f"-> nghỉ {self.throw_retry_cooldown_s:.1f}s rồi thử lại"
                )
                return self.throw_retry_cooldown_s

            self._maybe_log_status(now)
            return self.throw_confirm_poll_s

        throw_res, meta = self._scan_roi(self.TPL_THROW, self.throw_roi)
        if throw_res is not None and throw_res.found and meta is not None and running_event.is_set():
            mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
            if self.throw_method == "click":
                norm_x, norm_y, px, py = self._result_to_client_norm(throw_res, meta)
                sent = self.input_driver.safe_click(
                    norm_x,
                    norm_y,
                    label=f"{self.TPL_THROW} score={throw_res.score:.3f}",
                    check_foreground=(not self.input_driver.dry_run),
                )
                action_info = f"method=click norm=({norm_x:.4f},{norm_y:.4f}) px=({px},{py})"
            else:
                sent = self.input_driver.press_key(
                    self.throw_key,
                    label=f"{self.TPL_THROW} score={throw_res.score:.3f}",
                    check_foreground=(not self.input_driver.dry_run),
                )
                action_info = f"method=key key='{self.throw_key}'"

            if sent:
                self.throw_count += 1
                t_sent = time.monotonic()
                self._last_action_t = t_sent
                self._awaiting_throw_confirm = True
                self._throw_sent_t = t_sent
                self._write_log(
                    f"THROW | {mode_tag} | score={throw_res.score:.4f} | {action_info} | count={self.throw_count}"
                )
                return self.throw_confirm_poll_s

        # Fallback: maybe user already entered minigame manually.
        cancel_res, _ = self._scan_roi(self.TPL_CANCEL, self.cancel_roi)
        if cancel_res is not None and cancel_res.found:
            self._set_state(RollState.MINIGAME_TIMING, f"thấy cancel_lbl={cancel_res.score:.3f}")
            return 0.03

        self._maybe_anti_afk_idle(now)
        self._maybe_log_status(now)
        return self.unknown_retry_interval_s

    def _step_minigame_timing(
        self,
        now: float,
        running_event: threading.Event,
        exit_event: threading.Event,
    ) -> float:
        if self.minigame_handler is not None:
            next_state = self.minigame_handler(self, running_event, exit_event)
            if not running_event.is_set() or exit_event.is_set():
                return 0.05
            if next_state != RollState.MINIGAME_TIMING:
                self._set_state(next_state, "minigame_handler hoàn tất")
            return 0.03

        # Phase 3 placeholder: do NOT click or send Space here; user presses Space manually.
        if not self._minigame_logged:
            self._minigame_logged = True
            self._write_log(
                "MINIGAME_PLACEHOLDER | Đang ở MINIGAME_TIMING (Phase 3 chưa gắn bar_tracker) — "
                "hãy tự nhấn Space trong Roblox để test chuyển sang ROLLING_FLIGHT."
            )

        if now - self._state_entered_t >= self.minigame_placeholder_timeout_s:
            self._set_state(RollState.UNKNOWN, f"quá timeout placeholder {self.minigame_placeholder_timeout_s:.0f}s")
            return self.unknown_retry_interval_s

        cancel_res, _ = self._scan_roi(self.TPL_CANCEL, self.cancel_roi)
        if cancel_res is not None and cancel_res.found:
            self._cancel_missing_since_t = None
            self._maybe_log_status(now)
            return 0.12

        # cancel_lbl disappeared -> wait brief confirm window, then check if cancelled back to IDLE_THROW or rolling.
        if self._cancel_missing_since_t is None:
            self._cancel_missing_since_t = now
            return 0.10

        if now - self._cancel_missing_since_t >= self.cancel_gone_confirm_s:
            throw_res, _ = self._scan_roi(self.TPL_THROW, self.throw_roi)
            if throw_res is not None and throw_res.found:
                self._set_state(RollState.IDLE_THROW, "cancel_lbl biến mất và thấy lại throw_btn")
            else:
                self._set_state(RollState.ROLLING_FLIGHT, "cancel_lbl biến mất -> bắt đầu theo dõi hộp quà")
            return 0.05

        self._maybe_log_status(now)
        return 0.10

    def _step_rolling_flight(self, now: float, running_event: threading.Event) -> float:
        if now - self._state_entered_t >= self.flight_timeout_s:
            self._set_state(RollState.UNKNOWN, f"timeout ROLLING_FLIGHT sau {self.flight_timeout_s:.0f}s")
            return self.unknown_retry_interval_s

        # 1. Check gift_2x in flight_roi.
        gift_res, meta = self._scan_roi(self.TPL_GIFT, self.flight_roi)
        if gift_res is not None and gift_res.found and meta is not None and running_event.is_set():
            norm_x, norm_y, px, py = self._result_to_client_norm(gift_res, meta)
            mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
            clicked = self.input_driver.safe_click(
                norm_x,
                norm_y,
                label=f"{self.TPL_GIFT} score={gift_res.score:.3f}",
                check_foreground=(not self.input_driver.dry_run),
            )
            after_t = time.monotonic()
            if clicked:
                self.gift_click_count += 1
                self._last_action_t = after_t
                self._cooldown_until_t = after_t + self.post_click_cooldown_s
                self._write_log(
                    f"GIFT_CLICK | {mode_tag} | score={gift_res.score:.4f} | thr={gift_res.threshold:.2f} | "
                    f"scale={gift_res.scale:.2f} | norm=({norm_x:.4f},{norm_y:.4f}) | "
                    f"px=({px},{py}) | match={gift_res.elapsed_ms:.1f}ms | count={self.gift_click_count}"
                )
                return self.post_click_cooldown_s

        # 2. Periodically check throw_btn (~0.4s) to detect automatic return to IDLE_THROW.
        now_after = time.monotonic()
        if now_after - self._last_throw_check_t >= self.flight_check_throw_interval_s:
            self._last_throw_check_t = now_after
            throw_res, _ = self._scan_roi(self.TPL_THROW, self.throw_roi)
            if throw_res is not None and throw_res.found:
                self._set_state(RollState.IDLE_THROW, f"thấy throw_btn={throw_res.score:.3f}")
                return 0.05

        self._maybe_log_status(now_after)
        return self.flight_scan_interval_s

    def step(self, running_event: threading.Event, exit_event: threading.Event) -> float:
        if exit_event.is_set():
            return 0.0

        if not running_event.is_set():
            if self._was_running:
                self.reset_state()
            return 0.05

        now = time.monotonic()
        if not self._was_running:
            self._was_running = True
            self._last_action_t = now
            self._state_entered_t = now
            self._cooldown_until_t = 0.0

        if now < self._cooldown_until_t:
            return min(0.05, self._cooldown_until_t - now)

        if not self.input_driver.dry_run and not self.capture.is_foreground():
            if now - self._last_fg_warn_t >= 5.0:
                self._last_fg_warn_t = now
                print("[MODE 2] Đang tạm chờ vì cửa sổ Roblox không ở foreground (Alt-Tab / thu nhỏ).")
            return 0.2

        if self.state == RollState.UNKNOWN:
            return self._step_unknown(now)
        if self.state == RollState.IDLE_THROW:
            return self._step_idle_throw(now, running_event)
        if self.state == RollState.MINIGAME_TIMING:
            return self._step_minigame_timing(now, running_event, exit_event)
        if self.state == RollState.ROLLING_FLIGHT:
            return self._step_rolling_flight(now, running_event)

        self._set_state(RollState.UNKNOWN, "trạng thái không xác định")
        return self.unknown_retry_interval_s

    def run_loop(self, running_event: threading.Event, exit_event: threading.Event) -> None:
        mode_tag = "DRY_RUN (chỉ giả lập)" if self.input_driver.dry_run else "LIVE (THAO TÁC THẬT)"
        mg_tag = "bar_tracker" if self.minigame_handler is not None else "placeholder (tự nhấn Space)"
        print(
            f"[MODE 2] Đã sẵn sàng | Chế độ={mode_tag} | throw={self.throw_method} ('{self.throw_key}') | "
            f"Minigame={mg_tag} | flight_timeout={self.flight_timeout_s:.0f}s"
        )
        print(f"[MODE 2] File log: {self.log_path}")

        try:
            while not exit_event.is_set():
                wait_s = self.step(running_event, exit_event)
                _interruptible_sleep(wait_s, exit_event)
        except KeyboardInterrupt:
            print("\n[MODE 2] Đã dừng bằng Ctrl+C.")
        finally:
            self.reset_state()


def _load_settings(project_root: Path) -> Dict[str, Any]:
    path = project_root / "config" / "settings.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ensure_dpi_aware()
    parser = argparse.ArgumentParser(description="Chạy Mode 2 (pet_roll) kèm BarTracker (Phase 4)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="Ép chạy giả lập (không gửi phím/click thật)")
    group.add_argument("--live", action="store_true", help="Chạy thật (ghi đè dry_run trong settings.json)")
    parser.add_argument(
        "--placeholder",
        action="store_true",
        help="Dùng chế độ placeholder Phase 3 (tự bấm Space) thay vì BarTracker",
    )
    args = parser.parse_args()

    settings = _load_settings(PROJECT_ROOT)
    dry_run_override: Optional[bool] = None
    if args.dry_run:
        dry_run_override = True
    elif args.live:
        dry_run_override = False

    effective_dry_run = bool(settings.get("dry_run", True)) if dry_run_override is None else dry_run_override
    print("\n=== Mode 2: Pet Roll + Bar Tracker (Phase 4) ===")
    if not effective_dry_run:
        if args.placeholder:
            print("[CẢNH BÁO] Đang ở LIVE (placeholder) — gửi E & click gift_2x, bạn tự nhấn Space.")
        else:
            print("[CẢNH BÁO] Đang ở LIVE — bot tự gửi E, tự nhấn Space đúng vùng rainbow & click gift_2x!")
    else:
        print("[AN TOÀN] Đang ở chế độ DRY_RUN — chỉ ghi log và CSV debug, không gửi input thật.")

    needed = [PetRollMode.TPL_THROW, PetRollMode.TPL_CANCEL, PetRollMode.TPL_GIFT]
    matcher = TemplateMatcher(settings, PROJECT_ROOT, names=needed)
    with RobloxCapture(settings, PROJECT_ROOT) as capture:
        mode_holder: Dict[str, Optional[PetRollMode]] = {"mode": None}

        def _on_pause() -> None:
            if mode_holder["mode"] is not None:
                mode_holder["mode"].reset_state()

        with HotkeyManager(settings, on_pause=_on_pause) as hotkeys:
            driver = InputDriver(capture, settings, hotkeys.running_event, dry_run_override=dry_run_override)
            tracker = None
            mg_handler = None
            mg_reset = None
            if not args.placeholder:
                from core.bar_tracker import BarTracker

                tracker = BarTracker(capture, driver, settings, PROJECT_ROOT)
                mg_handler = tracker.run_minigame
                mg_reset = tracker.reset

            mode = PetRollMode(
                capture,
                driver,
                matcher,
                settings,
                PROJECT_ROOT,
                minigame_handler=mg_handler,
                minigame_reset_cb=mg_reset,
            )
            mode_holder["mode"] = mode
            if not mode.validate_setup():
                return 1
            if tracker is not None and not tracker.validate_setup():
                print("[CẢNH BÁO] Hãy hiệu chuẩn lại bar_roi / rainbow_zone trước khi bật F6!")

            print(
                f"Trạng thái ban đầu: PAUSED (OFF) | "
                f"Nhấn [{hotkeys.toggle_hotkey.upper()}] để BẬT/TẮT | "
                f"Nhấn [{hotkeys.exit_hotkey.upper()}] để thoát."
            )
            mode.run_loop(hotkeys.running_event, hotkeys.exit_event)

    print("[OK] Đã thoát Mode 2 an toàn.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
