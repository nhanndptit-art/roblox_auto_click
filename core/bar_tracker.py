"""High-frequency power-bar tracker for Mode 2 MINIGAME_TIMING.

Design constraints:
- ZERO cv2.matchTemplate calls inside the hot tracking micro-loop.
- Grabs only the narrow vertical `bar_roi` via mss (~60-120+ Hz target).
- Detects the horizontal white marker with dark outline using HSV brightness/saturation
  thresholds, contiguous horizontal coverage across the bar body, and edge protrusion.
- Estimates smooth constant velocity v (px/s) via OLS regression (or median slope)
  using time.perf_counter() over `min_samples` consecutive valid upward samples (v < 0).
- Predicts y_pred = y_curr + v * (lead_time_ms / 1000.0) and sends keyboard Space
  (never mouse click) when crossing target inside `rainbow_zone`.
- Buffers CSV rows in memory (`t_ms,y_curr,v,y_pred,triggered,frame_ms`) and saves an
  annotated trigger snapshot after firing so disk I/O never stalls the micro-loop.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.capture import RobloxCapture, ensure_dpi_aware, normalize_roi
from core.hotkey_manager import HotkeyManager
from core.input_driver import InputDriver


def _estimate_velocity_ols(samples: List[Tuple[float, float]]) -> Optional[float]:
    n = len(samples)
    if n < 2:
        return None
    t0 = samples[0][0]
    ts = [s[0] - t0 for s in samples]
    ys = [s[1] for s in samples]
    t_mean = sum(ts) / n
    y_mean = sum(ys) / n
    denom = sum((t - t_mean) ** 2 for t in ts)
    if denom <= 1e-10:
        return None
    numer = sum((t - t_mean) * (y - y_mean) for t, y in zip(ts, ys))
    return numer / denom


def _estimate_velocity_median(samples: List[Tuple[float, float]]) -> Optional[float]:
    slopes: List[float] = []
    n = len(samples)
    for i in range(n):
        ti, yi = samples[i]
        for j in range(i + 1, n):
            dt = samples[j][0] - ti
            if dt > 1e-4:
                slopes.append((samples[j][1] - yi) / dt)
    if not slopes:
        return None
    slopes.sort()
    mid = len(slopes) // 2
    if len(slopes) % 2 == 1:
        return slopes[mid]
    return 0.5 * (slopes[mid - 1] + slopes[mid])


def _contiguous_bands(flags: np.ndarray) -> List[Tuple[int, int]]:
    """Return inclusive (y_start, y_end) intervals where boolean array flags is True."""
    if flags.size == 0:
        return []
    padded = np.empty(flags.size + 2, dtype=np.uint8)
    padded[0] = 0
    padded[1:-1] = flags.astype(np.uint8)
    padded[-1] = 0
    diffs = np.diff(padded.astype(np.int8))
    starts = np.nonzero(diffs == 1)[0]
    ends = np.nonzero(diffs == -1)[0] - 1
    return [(int(s), int(e)) for s, e in zip(starts, ends)]


class BarTracker:
    """Fast marker detector and predictive Space trigger for MINIGAME_TIMING."""

    def __init__(
        self,
        capture: RobloxCapture,
        input_driver: InputDriver,
        settings: Dict[str, Any],
        project_root: Path = PROJECT_ROOT,
    ) -> None:
        self.capture = capture
        self.input_driver = input_driver
        self.settings = settings
        self.project_root = Path(project_root)

        rois = settings.get("rois", {})
        self.bar_roi = rois.get("bar_roi")
        self.rainbow_zone = rois.get("rainbow_zone")

        mg = settings.get("modes", {}).get("pet_roll", {}).get("minigame", {})
        self.lead_time_ms = float(mg.get("lead_time_ms", 45.0))
        self.min_samples = max(2, int(mg.get("min_samples", 4)))
        self.sample_buffer_size = max(self.min_samples, int(mg.get("sample_buffer_size", 6)))
        self.dedupe_static_frames = bool(mg.get("dedupe_static_frames", True))
        self.min_sample_delta_px = max(0.0, float(mg.get("min_sample_delta_px", 0.5)))
        self.allow_blind_coast = bool(mg.get("allow_blind_coast", True))
        self.blind_coast_max_y_px = max(10.0, float(mg.get("blind_coast_max_y_px", 110.0)))
        self.blind_coast_max_s = max(0.01, float(mg.get("blind_coast_max_s", 0.085)))
        self.velocity_method = str(mg.get("velocity_method", "ols")).strip().lower()
        self.target_ratio = max(0.0, min(1.0, float(mg.get("target_ratio_in_rainbow", 0.5))))

        self.trigger_key = str(mg.get("trigger_key", "space")).strip().lower()
        self.trigger_key_hold_ms = max(10, int(mg.get("trigger_key_hold_ms", 50)))
        self.retry_timeout_s = max(1.0, float(mg.get("retry_timeout_s", 8.0)))
        self.confirm_exit_timeout_s = max(0.2, float(mg.get("confirm_exit_timeout_s", 1.5)))
        self.confirm_exit_poll_s = max(0.03, float(mg.get("confirm_exit_poll_s", 0.08)))
        self.minigame_max_duration_s = max(self.retry_timeout_s, float(mg.get("minigame_max_duration_s", 25.0)))

        self.min_upward_velocity_px_s = max(1.0, float(mg.get("min_upward_velocity_px_s", 20.0)))
        self.max_missed_frames = max(0, int(mg.get("max_missed_frames", 2)))
        self.max_sample_gap_s = max(0.03, float(mg.get("max_sample_gap_s", 0.15)))
        self.direction_jitter_px = max(0.2, float(mg.get("direction_jitter_px", 1.5)))

        self.marker_min_value = max(0, min(255, int(mg.get("marker_min_value", 215))))
        self.marker_max_saturation = max(0, min(255, int(mg.get("marker_max_saturation", 45))))
        self.marker_min_width_ratio = max(0.2, min(1.0, float(mg.get("marker_min_width_ratio", 0.55))))
        self.center_strip_margin_ratio = max(0.0, min(0.4, float(mg.get("center_strip_margin_ratio", 0.2))))
        self.marker_min_height_px = max(1, int(mg.get("marker_min_height_px", 2)))
        self.marker_max_height_px = max(self.marker_min_height_px, int(mg.get("marker_max_height_px", 48)))
        self.marker_require_protrusion = bool(mg.get("marker_require_protrusion", False))
        self.marker_require_dark_borders = bool(mg.get("marker_require_dark_borders", True))
        self.marker_border_max_value = max(0, min(255, int(mg.get("marker_border_max_value", 95))))

        self.debug_recorder = bool(mg.get("debug_recorder", True))
        raw_debug_dir = str(mg.get("debug_dir", "logs/minigame_debug"))
        self.debug_dir = Path(raw_debug_dir) if Path(raw_debug_dir).is_absolute() else self.project_root / raw_debug_dir

        self._lower_white = np.array([0, 0, self.marker_min_value], dtype=np.uint8)
        self._upper_white = np.array([180, self.marker_max_saturation, 255], dtype=np.uint8)

        self._lock = threading.Lock()
        self._samples: Deque[Tuple[float, float]] = deque(maxlen=self.sample_buffer_size)
        self._missed_frames = 0
        self._last_valid_vel: Optional[float] = None
        self._last_valid_t: float = 0.0
        self._last_valid_y: Optional[float] = None
        self._saved_gap_miss = False
        self._triggered = False
        self._last_trigger_mono = 0.0
        self._csv_rows: List[Tuple[str, str, str, str, int, str]] = []

    def reset(self) -> None:
        """Clear velocity sample buffer and trigger state immediately (safe on pause/stop)."""
        with self._lock:
            self._samples.clear()
            self._missed_frames = 0
            self._last_valid_vel = None
            self._last_valid_t = 0.0
            self._last_valid_y = None
            self._saved_gap_miss = False
            self._triggered = False
            self._last_trigger_mono = 0.0
            self._csv_rows.clear()

    def validate_setup(self) -> bool:
        ok = True
        if not isinstance(self.bar_roi, dict):
            print("[LỖI] Chưa hiệu chuẩn 'rois.bar_roi' trong config/settings.json.")
            ok = False
        if not isinstance(self.rainbow_zone, dict):
            print("[LỖI] Chưa hiệu chuẩn 'rois.rainbow_zone' trong config/settings.json.")
            ok = False
        if not ok:
            return False

        bx, by, bw, bh = normalize_roi(self.bar_roi)
        rx, ry, rw, rh = normalize_roi(self.rainbow_zone)
        bar_bottom = by + bh
        rb_bottom = ry + rh
        if ry < by - 0.005 or rb_bottom > bar_bottom + 0.005:
            print(
                f"[CẢNH BÁO] 'rainbow_zone' (y={ry:.4f}..{rb_bottom:.4f}) KHÔNG nằm trọn bên trong "
                f"'bar_roi' (y={by:.4f}..{bar_bottom:.4f})! "
                "Hãy dùng calibrator.py mục [4] khoanh lại 'bar_roi' ôm trọn thanh lực dọc!"
            )
            ok = False
        if bh < 0.15:
            print(
                f"[CẢNH BÁO] 'bar_roi' quá thấp (h={bh:.4f}). Thanh lực dọc thường chiếm h ≈ 0.45–0.55."
            )
        if rw > bw * 1.15:
            print(
                f"[CẢNH BÁO] 'rainbow_zone' (w={rw:.4f}) rộng hơn 'bar_roi' (w={bw:.4f})."
            )
        return ok

    def compute_rainbow_bounds(self, bar_height_px: int, client_h: int) -> Tuple[float, float, float]:
        """Return (ry_top, ry_bot, y_target) inside bar_roi pixel coordinates."""
        _, by, _, bh = normalize_roi(self.bar_roi)
        _, ry, _, rh = normalize_roi(self.rainbow_zone)
        bar_top_px = by * client_h
        ry_top = max(0.0, min(float(bar_height_px - 1), (ry * client_h) - bar_top_px))
        ry_bot = max(ry_top + 1.0, min(float(bar_height_px), ((ry + rh) * client_h) - bar_top_px))
        y_target = ry_top + self.target_ratio * (ry_bot - ry_top)
        return ry_top, ry_bot, y_target

    def detect_marker_y(self, bar_bgr: np.ndarray) -> Optional[float]:
        """Detect sub-pixel vertical center y_curr of the white horizontal marker bar.

        Uses HSV high-value / low-saturation thresholding + center-span coverage +
        edge protrusion scoring (no matchTemplate).
        """
        if bar_bgr is None or bar_bgr.size == 0:
            return None
        h, w = bar_bgr.shape[:2]
        if h < 4 or w < 6:
            return None

        hsv = cv2.cvtColor(bar_bgr, cv2.COLOR_BGR2HSV)
        white_mask = cv2.inRange(hsv, self._lower_white, self._upper_white)
        white_bool = white_mask > 0

        margin = int(round(w * self.center_strip_margin_ratio))
        cx1 = max(0, min(w - 2, margin))
        cx2 = max(cx1 + 1, min(w, w - margin))
        center_w = float(cx2 - cx1)

        center_counts = np.count_nonzero(white_bool[:, cx1:cx2], axis=1)
        center_ratios = center_counts / max(1.0, center_w)
        row_ok = center_ratios >= self.marker_min_width_ratio

        bands = _contiguous_bands(row_ok)
        if not bands:
            return None

        # Optional protrusion bands outside the central bar body (left & right strips).
        has_edges = cx1 >= 2 and (w - cx2) >= 2
        if has_edges:
            left_has = np.any(white_bool[:, :cx1], axis=1)
            right_has = np.any(white_bool[:, cx2:], axis=1)
            both_edges = left_has & right_has
        else:
            both_edges = None

        v_chan = hsv[:, :, 2]
        best_score = -1.0
        best_y: Optional[float] = None

        for y1, y2 in bands:
            band_h = y2 - y1 + 1
            if band_h < self.marker_min_height_px or band_h > self.marker_max_height_px:
                continue

            mean_fill = float(np.mean(center_ratios[y1 : y2 + 1]))
            protrusion_ratio = 0.0
            if both_edges is not None:
                protrusion_ratio = float(np.mean(both_edges[y1 : y2 + 1]))
                if self.marker_require_protrusion and protrusion_ratio < 0.25:
                    continue

            # Check for the marker's crisp black outline on top and bottom edges.
            # This rejects bright white sky/snow bands above or below the power bar.
            top_dark = False
            for dy in range(1, 4):
                yy = y1 - dy
                if yy < 0:
                    break
                if float(np.median(v_chan[yy, cx1:cx2])) <= float(self.marker_border_max_value):
                    top_dark = True
                    break
            bot_dark = False
            for dy in range(1, 4):
                yy = y2 + dy
                if yy >= h:
                    break
                if float(np.median(v_chan[yy, cx1:cx2])) <= float(self.marker_border_max_value):
                    bot_dark = True
                    break

            if self.marker_require_dark_borders and not (top_dark and bot_dark):
                continue

            border_ratio = 0.5 * (float(top_dark) + float(bot_dark))
            score = mean_fill + 0.35 * protrusion_ratio + 0.20 * border_ratio
            if score > best_score:
                best_score = score
                weights = center_counts[y1 : y2 + 1].astype(np.float64)
                ys = np.arange(y1, y2 + 1, dtype=np.float64)
                w_sum = float(np.sum(weights))
                best_y = float(np.sum(ys * weights) / w_sum) if w_sum > 0 else 0.5 * (y1 + y2)

        return best_y

    def _estimate_velocity(self) -> Optional[float]:
        pts = list(self._samples)
        if len(pts) < self.min_samples:
            return None
        if self.velocity_method == "median":
            return _estimate_velocity_median(pts)
        return _estimate_velocity_ols(pts)

    def _update_samples(self, t_perf: float, y_curr: Optional[float]) -> Optional[float]:
        """Update sample deque and return smooth velocity v (px/s) when valid."""
        if y_curr is None:
            self._missed_frames += 1
            if not self.allow_blind_coast and self._missed_frames > self.max_missed_frames:
                self._samples.clear()
                self._last_valid_vel = None
            elif self.allow_blind_coast and (t_perf - self._last_valid_t) > self.blind_coast_max_s:
                if self._missed_frames > self.max_missed_frames:
                    self._samples.clear()
                    self._last_valid_vel = None
            return None

        self._missed_frames = 0
        if self._samples:
            last_t, last_y = self._samples[-1]
            dt = t_perf - last_t
            if dt <= 0.0 or dt > self.max_sample_gap_s:
                self._samples.clear()
                self._last_valid_vel = None
            else:
                dy = y_curr - last_y
                # Clear buffer on downward rebound so velocity never blends up/down segments.
                if dy > self.direction_jitter_px:
                    self._samples.clear()
                    self._last_valid_vel = None
                elif self.dedupe_static_frames and abs(dy) < self.min_sample_delta_px:
                    # Game renders slower (~60Hz) than mss grabs (~144Hz); keep first timestamp
                    # of each distinct marker position to avoid staircase velocity spikes.
                    self._last_valid_t = t_perf
                    self._last_valid_y = y_curr
                    return self._last_valid_vel

        self._samples.append((t_perf, y_curr))
        self._last_valid_t = t_perf
        self._last_valid_y = y_curr

        if len(self._samples) < self.min_samples:
            return None

        # Ensure recent tail is genuinely moving upward (no flat bounce).
        recent = list(self._samples)[-self.min_samples :]
        for i in range(1, len(recent)):
            if recent[i][1] - recent[i - 1][1] > self.direction_jitter_px:
                self._last_valid_vel = None
                return None

        vel = self._estimate_velocity()
        self._last_valid_vel = vel
        return vel

    def _save_gap_miss_frame(self, bar_bgr: np.ndarray, run_tag: str, last_y: float, last_v: float) -> None:
        if not self.debug_recorder or self._saved_gap_miss:
            return
        self._saved_gap_miss = True
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            out_path = self.debug_dir / f"gap_miss_{run_tag}.png"
            scale = 2 if bar_bgr.shape[0] <= 600 else 1
            vis = cv2.resize(
                bar_bgr,
                (bar_bgr.shape[1] * scale, bar_bgr.shape[0] * scale),
                interpolation=cv2.INTER_NEAREST,
            )
            header = np.full((34, max(vis.shape[1], 360), 3), 20, dtype=np.uint8)
            if vis.shape[1] < header.shape[1]:
                pad = np.full((vis.shape[0], header.shape[1] - vis.shape[1], 3), 20, dtype=np.uint8)
                vis = np.hstack([vis, pad])
            cv2.putText(
                header,
                f"GAP MISS | prev_y={last_y:.1f} prev_v={last_v:.1f} px/s",
                (6, 22),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (0, 200, 255),
                1,
                cv2.LINE_AA,
            )
            cv2.imwrite(str(out_path), np.vstack([header, vis]))
        except Exception:
            pass

    def _save_debug_artifacts(
        self,
        bar_bgr: np.ndarray,
        run_tag: str,
        ry_top: float,
        ry_bot: float,
        y_target: float,
        y_curr: float,
        y_pred: float,
        velocity: float,
        fps: float,
        triggered: bool,
    ) -> None:
        if not self.debug_recorder:
            return
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            csv_path = self.debug_dir / f"run_{run_tag}.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["t_ms", "y_curr", "v", "y_pred", "triggered", "frame_ms"])
                writer.writerows(self._csv_rows)

            if triggered:
                # Upscale bar horizontally for crisp visual review of lead_time_ms.
                scale = 2 if bar_bgr.shape[0] <= 600 else 1
                vis = cv2.resize(
                    bar_bgr,
                    (bar_bgr.shape[1] * scale, bar_bgr.shape[0] * scale),
                    interpolation=cv2.INTER_NEAREST,
                )
                vw = vis.shape[1]
                cv2.rectangle(
                    vis,
                    (0, int(round(ry_top * scale))),
                    (vw - 1, int(round(ry_bot * scale))),
                    (255, 255, 0),
                    1,
                )
                cv2.line(vis, (0, int(round(y_target * scale))), (vw - 1, int(round(y_target * scale))), (0, 255, 0), 2)
                cv2.line(vis, (0, int(round(y_curr * scale))), (vw - 1, int(round(y_curr * scale))), (255, 220, 0), 2)
                cv2.line(vis, (0, int(round(y_pred * scale))), (vw - 1, int(round(y_pred * scale))), (0, 0, 255), 2)

                header = np.full((62, max(vw, 320), 3), 20, dtype=np.uint8)
                if vw < header.shape[1]:
                    pad = np.full((vis.shape[0], header.shape[1] - vw, 3), 20, dtype=np.uint8)
                    vis = np.hstack([vis, pad])
                cv2.putText(
                    header,
                    f"v={velocity:.1f} px/s | lead={self.lead_time_ms:.1f}ms | fps={fps:.1f}",
                    (6, 20),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.46,
                    (240, 240, 240),
                    1,
                    cv2.LINE_AA,
                )
                cv2.putText(
                    header,
                    f"y_curr={y_curr:.1f} (cyan) y_pred={y_pred:.1f} (red) tgt={y_target:.1f} (green)",
                    (6, 44),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.40,
                    (220, 245, 220),
                    1,
                    cv2.LINE_AA,
                )
                out_img = np.vstack([header, vis])
                img_path = self.debug_dir / f"trigger_{run_tag}.png"
                cv2.imwrite(str(img_path), out_img)
                print(f"[BAR_TRACKER] Đã lưu debug CSV & snapshot -> {img_path.parent.name}/{img_path.name}")
        except Exception as exc:
            print(f"[CẢNH BÁO] Lỗi ghi debug_recorder: {exc}")

    def run_minigame(
        self,
        mode: Any,
        running_event: threading.Event,
        exit_event: threading.Event,
    ) -> Any:
        """High-speed MINIGAME_TIMING loop plugged into PetRollMode.

        Returns the next RollState string/enum value (`ROLLING_FLIGHT`, `IDLE_THROW`, or `UNKNOWN`).
        """
        from modes.pet_roll_mode import RollState

        if not isinstance(self.bar_roi, dict) or not isinstance(self.rainbow_zone, dict):
            print("[BAR_TRACKER] Thiếu bar_roi hoặc rainbow_zone -> chuyển về UNKNOWN.")
            return RollState.UNKNOWN

        self.reset()
        run_tag = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        attempt = 0
        t_start_perf = time.perf_counter()
        t_start_mono = time.monotonic()
        frame_count = 0
        last_trigger_frame: Optional[np.ndarray] = None
        last_trigger_info: Optional[Tuple[float, float, float, float, float, float, float]] = None
        pending_gap_miss: Optional[Tuple[np.ndarray, float, float]] = None

        print(
            f"[BAR_TRACKER] Bắt đầu theo dõi thanh lực | lead={self.lead_time_ms:.1f}ms | "
            f"min_samples={self.min_samples} | key='{self.trigger_key}'"
        )

        # Resolve client rect once before entering the hot loop, refresh only if needed.
        client_rect = self.capture.find_window_rect(warn_if_missing=False)
        if client_rect is None:
            return RollState.UNKNOWN
        conv = self.capture.roi_to_screen_rect(self.bar_roi, client_rect=client_rect)
        if conv is None:
            return RollState.UNKNOWN
        screen_region, meta = conv
        sct = self.capture._get_sct()

        try:
            while running_event.is_set() and not exit_event.is_set():
                now_mono = time.monotonic()
                if now_mono - t_start_mono >= self.minigame_max_duration_s:
                    print(f"[BAR_TRACKER] Quá timeout tổng {self.minigame_max_duration_s:.0f}s -> về UNKNOWN.")
                    return RollState.UNKNOWN

                if not self.input_driver.dry_run and not self.capture.is_foreground():
                    print("[BAR_TRACKER] Mất foreground Roblox giữa minigame -> reset buffer.")
                    self.reset()
                    return RollState.UNKNOWN

                if not self._triggered:
                    t_frame_start = time.perf_counter()
                    try:
                        shot = sct.grab(screen_region)
                    except Exception:
                        print("[BAR_TRACKER] Lỗi chụp bar_roi tạm thời (có thể vừa thu nhỏ/đổi cửa sổ) -> reset.")
                        return RollState.UNKNOWN
                    bar_bgr = cv2.cvtColor(np.asarray(shot, dtype=np.uint8), cv2.COLOR_BGRA2BGR)
                    t_sample = time.perf_counter()
                    frame_ms = (t_sample - t_frame_start) * 1000.0
                    frame_count += 1

                    ry_top, ry_bot, y_target = self.compute_rainbow_bounds(bar_bgr.shape[0], meta["client_h"])
                    y_curr = self.detect_marker_y(bar_bgr)

                    # Snapshot previous upward state before _update_samples clears on miss.
                    prev_y = self._last_valid_y
                    prev_v = self._last_valid_vel
                    prev_t = self._last_valid_t
                    if (
                        self.debug_recorder
                        and pending_gap_miss is None
                        and y_curr is None
                        and prev_y is not None
                        and prev_v is not None
                        and prev_v < -self.min_upward_velocity_px_s
                        and prev_y <= self.blind_coast_max_y_px
                    ):
                        # Buffer in RAM so disk I/O never delays pressing Space.
                        pending_gap_miss = (bar_bgr.copy(), prev_y, prev_v)

                    vel = self._update_samples(t_sample, y_curr)
                    y_eval = y_curr
                    v_eval = vel
                    used_coast = False

                    if (
                        y_curr is None
                        and self.allow_blind_coast
                        and prev_y is not None
                        and prev_v is not None
                        and prev_v < -self.min_upward_velocity_px_s
                        and prev_y <= self.blind_coast_max_y_px
                        and 0.0 < (t_sample - prev_t) <= self.blind_coast_max_s
                    ):
                        y_eval = prev_y + prev_v * (t_sample - prev_t)
                        v_eval = prev_v
                        used_coast = True

                    y_pred: Optional[float] = None
                    fired_here = False
                    if (
                        y_eval is not None
                        and v_eval is not None
                        and v_eval < -self.min_upward_velocity_px_s
                    ):
                        y_pred = y_eval + v_eval * (self.lead_time_ms / 1000.0)
                        if y_pred <= y_target and y_eval >= ry_top:
                            if not running_event.is_set():
                                break
                            # Send Space ONCE (never click mouse inside MINIGAME_TIMING).
                            src_tag = "coast" if used_coast else "track"
                            sent = self.input_driver.press_key(
                                self.trigger_key,
                                hold_ms=self.trigger_key_hold_ms,
                                label=f"minigame {src_tag} v={v_eval:.0f}px/s y={y_eval:.1f}->{y_pred:.1f}",
                                check_foreground=(not self.input_driver.dry_run),
                            )
                            if sent:
                                attempt += 1
                                self._triggered = True
                                self._last_trigger_mono = time.monotonic()
                                fired_here = True
                                total_s = max(1e-4, t_sample - t_start_perf)
                                fps = frame_count / total_s
                                last_trigger_frame = bar_bgr.copy()
                                last_trigger_info = (ry_top, ry_bot, y_target, y_eval, y_pred, v_eval, fps)
                                mode_tag = "DRY_RUN" if self.input_driver.dry_run else "LIVE"
                                mode._write_log(
                                    f"MINIGAME_SPACE | {mode_tag} | src={src_tag} | v={v_eval:.1f}px/s | "
                                    f"y_curr={y_eval:.1f} | y_pred={y_pred:.1f} | target={y_target:.1f} "
                                    f"[{ry_top:.1f}..{ry_bot:.1f}] | lead={self.lead_time_ms:.1f}ms | fps={fps:.1f}"
                                )

                    if self.debug_recorder:
                        self._csv_rows.append(
                            (
                                f"{(t_sample - t_start_perf) * 1000.0:.2f}",
                                "" if y_eval is None else f"{y_eval:.2f}",
                                "" if v_eval is None else f"{v_eval:.2f}",
                                "" if y_pred is None else f"{y_pred:.2f}",
                                1 if fired_here else 0,
                                f"{frame_ms:.2f}",
                            )
                        )

                    if fired_here and last_trigger_frame is not None and last_trigger_info is not None:
                        if pending_gap_miss is not None:
                            self._save_gap_miss_frame(pending_gap_miss[0], run_tag, pending_gap_miss[1], pending_gap_miss[2])
                            pending_gap_miss = None
                        self._save_debug_artifacts(
                            last_trigger_frame,
                            f"{run_tag}_a{attempt}",
                            *last_trigger_info,
                            triggered=True,
                        )
                    continue

                # Triggered == True: wait calmly for exit out of minigame (no matchTemplate during tracking!).
                elapsed_after_trigger = now_mono - self._last_trigger_mono
                if elapsed_after_trigger >= self.confirm_exit_timeout_s:
                    cancel_res, _ = mode._scan_roi(mode.TPL_CANCEL, mode.cancel_roi)
                    if cancel_res is None or not cancel_res.found:
                        throw_res, _ = mode._scan_roi(mode.TPL_THROW, mode.throw_roi)
                        if throw_res is not None and throw_res.found:
                            return RollState.IDLE_THROW
                        return RollState.ROLLING_FLIGHT

                    if elapsed_after_trigger >= self.retry_timeout_s:
                        print(
                            f"[BAR_TRACKER] Sau {self.retry_timeout_s:.1f}s vẫn còn ở minigame "
                            "-> cho phép thử lại lượt đi lên kế tiếp."
                        )
                        self._triggered = False
                        self._samples.clear()
                        self._missed_frames = 0
                        continue

                # Check exit early once we've waited a short moment after pressing Space.
                if elapsed_after_trigger >= 0.25:
                    cancel_res, _ = mode._scan_roi(mode.TPL_CANCEL, mode.cancel_roi)
                    if cancel_res is not None and not cancel_res.found:
                        throw_res, _ = mode._scan_roi(mode.TPL_THROW, mode.throw_roi)
                        if throw_res is not None and throw_res.found:
                            return RollState.IDLE_THROW
                        return RollState.ROLLING_FLIGHT

                exit_event.wait(timeout=self.confirm_exit_poll_s)

            return RollState.UNKNOWN
        finally:
            if self.debug_recorder and pending_gap_miss is not None:
                self._save_gap_miss_frame(pending_gap_miss[0], run_tag, pending_gap_miss[1], pending_gap_miss[2])
                pending_gap_miss = None
            # Flush CSV even if stopped/paused before triggering.
            if self.debug_recorder and self._csv_rows and not self._triggered:
                self._save_debug_artifacts(
                    np.zeros((10, 10, 3), dtype=np.uint8),
                    run_tag,
                    0.0,
                    1.0,
                    0.5,
                    0.0,
                    0.0,
                    0.0,
                    0.0,
                    triggered=False,
                )
            self.reset()


def _load_settings(project_root: Path) -> Dict[str, Any]:
    path = project_root / "config" / "settings.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ensure_dpi_aware()
    parser = argparse.ArgumentParser(description="Test độc lập BarTracker (Phase 4)")
    parser.add_argument("--test-image", type=str, default=None, help="Kiểm tra detect_marker_y trên 1 ảnh snapshot đầy đủ")
    args = parser.parse_args()

    settings = _load_settings(PROJECT_ROOT)
    with RobloxCapture(settings, PROJECT_ROOT) as capture:
        ev = threading.Event()
        drv = InputDriver(capture, settings, ev, dry_run_override=True)
        tracker = BarTracker(capture, drv, settings, PROJECT_ROOT)
        tracker.validate_setup()

        if args.test_image:
            img = cv2.imread(args.test_image, cv2.IMREAD_COLOR)
            if img is None:
                print(f"[LỖI] Không đọc được ảnh: {args.test_image}")
                return 1
            h, w = img.shape[:2]
            bx, by, bw, bh = normalize_roi(tracker.bar_roi)
            x1, y1 = int(round(bx * w)), int(round(by * h))
            x2, y2 = int(round((bx + bw) * w)), int(round((by + bh) * h))
            crop = img[y1:y2, x1:x2]
            t0 = time.perf_counter()
            y_curr = tracker.detect_marker_y(crop)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            ry_top, ry_bot, y_target = tracker.compute_rainbow_bounds(crop.shape[0], h)
            print(
                f"bar_roi=({x1},{y1},{x2-x1}x{y2-y1}) | y_curr={y_curr} | "
                f"rainbow=[{ry_top:.1f}..{ry_bot:.1f}] target={y_target:.1f} | detect={dt_ms:.2f}ms"
            )
            return 0

        # Live FPS & detection probe (dry_run only, no keys sent).
        rect = capture.find_window_rect(warn_if_missing=True)
        if rect is None:
            print("[LỖI] Không tìm thấy cửa sổ Roblox.")
            return 1
        conv = capture.roi_to_screen_rect(tracker.bar_roi, client_rect=rect)
        if conv is None:
            return 1
        screen_region, meta = conv
        print("Đang đo tốc độ đọc bar_roi và phát hiện vạch trắng (Ctrl+C để dừng)...")
        sct = capture._get_sct()
        t_start = time.perf_counter()
        n = 0
        last_print = time.monotonic()
        try:
            while True:
                t0 = time.perf_counter()
                shot = sct.grab(screen_region)
                bar_bgr = cv2.cvtColor(np.asarray(shot, dtype=np.uint8), cv2.COLOR_BGRA2BGR)
                y_curr = tracker.detect_marker_y(bar_bgr)
                vel = tracker._update_samples(time.perf_counter(), y_curr)
                dt = (time.perf_counter() - t0) * 1000.0
                n += 1
                now = time.monotonic()
                if now - last_print >= 0.5:
                    last_print = now
                    fps = n / max(1e-4, time.perf_counter() - t_start)
                    y_s = "None" if y_curr is None else f"{y_curr:.1f}"
                    v_s = "None" if vel is None else f"{vel:.1f}px/s"
                    print(f"[PROBE] fps={fps:.1f} Hz | frame={dt:.2f}ms | y_curr={y_s} | v={v_s}")
        except KeyboardInterrupt:
            print("\n[OK] Đã dừng probe.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
