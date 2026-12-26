"""Fast, DPI-aware Roblox window capture module using mss.

Reuses one mss instance per thread, matches the exact window title "Roblox",
tracks client area (excluding title bar and DWM resize shadows), and warns
when dimensions deviate from config/window_profile.json.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple, Union

import cv2
import mss
import numpy as np
import pygetwindow as gw

NormROI = Union[Dict[str, float], Sequence[float]]

_USER32_CACHE: Any = None
_DPI_INITIALIZED = False


def ensure_dpi_aware() -> None:
    """Enable Windows DPI awareness once before querying coordinates or capturing."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED:
        return
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    _DPI_INITIALIZED = True


def _get_isolated_user32() -> Any:
    """Return a private WinDLL('user32') instance without mutating ctypes.windll.user32.

    pygetwindow uses its own RECT structure with ctypes.windll.user32.GetWindowRect,
    so changing argtypes on the shared singleton causes ctypes.ArgumentError.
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
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    _USER32_CACHE = user32
    return user32


def normalize_roi(norm_roi: NormROI) -> Tuple[float, float, float, float]:
    """Convert dict {'x','y','w','h'} or 4-sequence into validated floats."""
    if isinstance(norm_roi, dict):
        x = float(norm_roi["x"])
        y = float(norm_roi["y"])
        w = float(norm_roi["w"])
        h = float(norm_roi["h"])
    elif len(norm_roi) == 4:
        x, y, w, h = (float(v) for v in norm_roi)
    else:
        raise ValueError(f"ROI không hợp lệ: {norm_roi!r}")

    if w <= 0.0 or h <= 0.0:
        raise ValueError(f"Kích thước ROI phải > 0: {norm_roi!r}")
    return x, y, w, h


class RobloxCapture:
    """Thread-safe mss capture helper bound to the exact 'Roblox' client viewport."""

    def __init__(self, settings: Dict[str, Any], project_root: Path) -> None:
        ensure_dpi_aware()
        self.project_root = Path(project_root)
        self.settings = settings
        self.window_title = str(settings.get("window_title", "Roblox"))

        cap_cfg = settings.get("capture", {})
        self.size_tolerance_px = int(cap_cfg.get("size_tolerance_px", 2))
        self.warn_interval_s = float(cap_cfg.get("warn_interval_s", 5.0))

        profile_raw = settings.get("window_profile_path", "config/window_profile.json")
        self.profile_path = Path(profile_raw) if Path(profile_raw).is_absolute() else self.project_root / profile_raw
        self.profile: Optional[Dict[str, Any]] = self._load_profile()

        self._user32 = _get_isolated_user32() if sys.platform == "win32" else None
        self._hwnd: Optional[int] = None
        self._last_warn_t = 0.0
        self._last_missing_warn_t = 0.0
        self.size_mismatch = False
        self.last_mismatch_message: Optional[str] = None

        # mss GDI device contexts are thread-affine on Windows.
        self._tls = threading.local()
        self._sct_lock = threading.Lock()
        self._sct_instances: list[Any] = []

    def _load_profile(self) -> Optional[Dict[str, Any]]:
        if not self.profile_path.exists():
            print(
                f"[CẢNH BÁO] Chưa tìm thấy {self.profile_path.name}. "
                "Không thể đối chiếu kích thước cửa sổ chuẩn."
            )
            return None
        try:
            with self.profile_path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            print(f"[CẢNH BÁO] Không đọc được {self.profile_path}: {exc}")
            return None

    def _get_sct(self) -> Any:
        sct = getattr(self._tls, "sct", None)
        if sct is None:
            sct = mss.mss()
            self._tls.sct = sct
            with self._sct_lock:
                self._sct_instances.append(sct)
        return sct

    def close(self) -> None:
        with self._sct_lock:
            for sct in self._sct_instances:
                try:
                    sct.close()
                except Exception:
                    pass
            self._sct_instances.clear()
        if hasattr(self._tls, "sct"):
            delattr(self._tls, "sct")

    def __enter__(self) -> "RobloxCapture":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _query_hwnd_client_rect(self, hwnd_int: int) -> Optional[Dict[str, int]]:
        if self._user32 is None:
            return None
        hwnd = wintypes.HWND(hwnd_int)
        if not self._user32.IsWindow(hwnd):
            return None
        if not self._user32.IsWindowVisible(hwnd):
            return None
        if self._user32.IsIconic(hwnd):
            return None

        client_rc = wintypes.RECT()
        pt = wintypes.POINT(0, 0)
        if not self._user32.GetClientRect(hwnd, ctypes.byref(client_rc)):
            return None
        if not self._user32.ClientToScreen(hwnd, ctypes.byref(pt)):
            return None

        cw = int(client_rc.right - client_rc.left)
        ch = int(client_rc.bottom - client_rc.top)
        if cw <= 0 or ch <= 0:
            return None
        return {"left": int(pt.x), "top": int(pt.y), "width": cw, "height": ch}

    def find_window_rect(self, warn_if_missing: bool = False) -> Optional[Dict[str, int]]:
        """Locate the exact 'Roblox' client area (fast-path via cached HWND)."""
        if self._user32 is None:
            return None

        if self._hwnd is not None:
            rect = self._query_hwnd_client_rect(self._hwnd)
            if rect is not None:
                self._check_size_against_profile(rect)
                return rect
            self._hwnd = None

        candidates = [w for w in gw.getWindowsWithTitle(self.window_title) if w.title == self.window_title]
        best_hwnd: Optional[int] = None
        best_rect: Optional[Dict[str, int]] = None
        best_area = 0

        for win in candidates:
            hwnd_int = int(win._hWnd)
            rect = self._query_hwnd_client_rect(hwnd_int)
            if rect is None:
                continue
            area = rect["width"] * rect["height"]
            if area > best_area:
                best_area = area
                best_hwnd = hwnd_int
                best_rect = rect

        if best_hwnd is None or best_rect is None:
            if warn_if_missing:
                now = time.monotonic()
                if now - self._last_missing_warn_t >= self.warn_interval_s:
                    self._last_missing_warn_t = now
                    print(
                        f"[CẢNH BÁO] Không tìm thấy cửa sổ '{self.window_title}' đang hiển thị "
                        "(có thể đã đóng hoặc thu nhỏ)."
                    )
            return None

        self._hwnd = best_hwnd
        self._check_size_against_profile(best_rect)
        return best_rect

    def _check_size_against_profile(self, rect: Dict[str, int]) -> None:
        if not self.profile:
            self.size_mismatch = False
            self.last_mismatch_message = None
            return
        pc = self.profile.get("client", {})
        pw = int(pc.get("width", 0))
        ph = int(pc.get("height", 0))
        if pw <= 0 or ph <= 0:
            return

        dw = abs(rect["width"] - pw)
        dh = abs(rect["height"] - ph)
        if dw > self.size_tolerance_px or dh > self.size_tolerance_px:
            self.size_mismatch = True
            msg = (
                f"Kích thước cửa sổ '{self.window_title}' lệch chuẩn: "
                f"profile={pw}x{ph}, hiện tại={rect['width']}x{rect['height']} "
                f"(sai số cho phép ±{self.size_tolerance_px}px)."
            )
            self.last_mismatch_message = msg
            now = time.monotonic()
            if now - self._last_warn_t >= self.warn_interval_s:
                self._last_warn_t = now
                print(f"[CẢNH BÁO] {msg}")
        else:
            self.size_mismatch = False
            self.last_mismatch_message = None

    def is_foreground(self) -> bool:
        """Return True if the tracked Roblox window currently has foreground focus."""
        if self._user32 is None:
            return False
        if self._hwnd is None:
            if self.find_window_rect(warn_if_missing=False) is None:
                return False
        fg = self._user32.GetForegroundWindow()
        return bool(fg) and int(fg) == int(self._hwnd)

    def get_client_rect(self) -> Optional[Dict[str, int]]:
        return self.find_window_rect(warn_if_missing=False)

    def roi_to_screen_rect(
        self,
        norm_roi: NormROI,
        client_rect: Optional[Dict[str, int]] = None,
    ) -> Optional[Tuple[Dict[str, int], Dict[str, int]]]:
        """Convert normalized ROI (0.0 -> 1.0) to clamped mss region + relative meta."""
        base = client_rect if client_rect is not None else self.find_window_rect(warn_if_missing=False)
        if base is None:
            return None

        nx, ny, nw, nh = normalize_roi(norm_roi)
        cw, ch = base["width"], base["height"]

        rx = max(0, min(cw - 1, int(round(nx * cw))))
        ry = max(0, min(ch - 1, int(round(ny * ch))))
        rx2 = max(rx + 1, min(cw, int(round((nx + nw) * cw))))
        ry2 = max(ry + 1, min(ch, int(round((ny + nh) * ch))))
        rw = rx2 - rx
        rh = ry2 - ry

        screen_region = {
            "left": base["left"] + rx,
            "top": base["top"] + ry,
            "width": rw,
            "height": rh,
        }
        meta = {
            "client_x": rx,
            "client_y": ry,
            "width": rw,
            "height": rh,
            "client_w": cw,
            "client_h": ch,
            "screen_left": screen_region["left"],
            "screen_top": screen_region["top"],
        }
        return screen_region, meta

    def norm_to_screen(self, norm_x: float, norm_y: float) -> Optional[Tuple[int, int, Dict[str, int]]]:
        """Convert normalized client coordinate (0.0 -> 1.0) to physical screen (x, y)."""
        rect = self.find_window_rect(warn_if_missing=True)
        if rect is None:
            return None
        cw, ch = rect["width"], rect["height"]
        clamped_x = max(0.0, min(1.0, float(norm_x)))
        clamped_y = max(0.0, min(1.0, float(norm_y)))
        px = max(0, min(cw - 1, int(round(clamped_x * (cw - 1)))))
        py = max(0, min(ch - 1, int(round(clamped_y * (ch - 1)))))
        return rect["left"] + px, rect["top"] + py, rect

    def grab_client(self) -> Optional[np.ndarray]:
        """Grab full Roblox client area as a contiguous BGR image."""
        rect = self.find_window_rect(warn_if_missing=False)
        if rect is None:
            return None
        try:
            shot = self._get_sct().grab(rect)
            return cv2.cvtColor(np.asarray(shot, dtype=np.uint8), cv2.COLOR_BGRA2BGR)
        except Exception:
            self._hwnd = None
            return None

    def grab_roi_with_meta(
        self,
        norm_roi: NormROI,
        client_rect: Optional[Dict[str, int]] = None,
    ) -> Optional[Tuple[np.ndarray, Dict[str, int]]]:
        """Grab a normalized ROI (0.0 -> 1.0) returning (BGR image, geometry meta)."""
        conv = self.roi_to_screen_rect(norm_roi, client_rect=client_rect)
        if conv is None:
            return None
        screen_region, meta = conv
        try:
            shot = self._get_sct().grab(screen_region)
            frame_bgr = cv2.cvtColor(np.asarray(shot, dtype=np.uint8), cv2.COLOR_BGRA2BGR)
            return frame_bgr, meta
        except Exception:
            self._hwnd = None
            return None

    def grab_roi(
        self,
        norm_roi: NormROI,
        client_rect: Optional[Dict[str, int]] = None,
    ) -> Optional[np.ndarray]:
        """Grab a normalized ROI (0.0 -> 1.0) from the Roblox client window as BGR."""
        result = self.grab_roi_with_meta(norm_roi, client_rect=client_rect)
        return None if result is None else result[0]
