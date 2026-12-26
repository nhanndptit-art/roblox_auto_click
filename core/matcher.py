"""Masked template matcher with inf/nan sanitization and optional light multi-scale.

Preloads template images, binary circular masks, and resized scale variants from
config/settings.json so runtime matching avoids repeated disk I/O or resizing.
Note: Do NOT use this module inside the MINIGAME_TIMING bar tracker micro-loop.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

_SUPPORTED_METHODS = {
    "TM_CCOEFF_NORMED": cv2.TM_CCOEFF_NORMED,
    "TM_CCORR_NORMED": cv2.TM_CCORR_NORMED,
}


@dataclass(frozen=True)
class MatchResult:
    name: str
    found: bool
    score: float
    threshold: float
    scale: float
    x: int
    y: int
    w: int
    h: int
    center_x: int
    center_y: int
    used_mask: bool
    elapsed_ms: float


@dataclass
class _LoadedVariant:
    scale: float
    image: np.ndarray
    mask: Optional[np.ndarray]
    w: int
    h: int
    orig_w: int
    orig_h: int


@dataclass
class _LoadedTemplate:
    name: str
    threshold: float
    method_name: str
    method_code: int
    used_mask: bool
    search_scale: float
    variants: List[_LoadedVariant]


class TemplateMatcher:
    """OpenCV template matcher supporting binary masks and optional multi-scale."""

    def __init__(
        self,
        settings: Dict[str, Any],
        project_root: Path,
        names: Optional[Sequence[str]] = None,
    ) -> None:
        self.project_root = Path(project_root)
        self._templates: Dict[str, _LoadedTemplate] = {}
        self.load_from_settings(settings, names=names)

    def _resolve(self, raw_path: str) -> Path:
        p = Path(raw_path)
        return p if p.is_absolute() else self.project_root / p

    def load_from_settings(
        self,
        settings: Dict[str, Any],
        names: Optional[Sequence[str]] = None,
    ) -> None:
        self._templates.clear()
        tpl_configs = settings.get("templates", {})
        target_names = list(names) if names is not None else list(tpl_configs.keys())

        for name in target_names:
            cfg = tpl_configs.get(name)
            if not isinstance(cfg, dict):
                print(f"[CẢNH BÁO] Không tìm thấy cấu hình template '{name}' trong settings.json.")
                continue
            self._load_one(name, cfg)

    def _load_one(self, name: str, cfg: Dict[str, Any]) -> None:
        tpl_raw_path = cfg.get("template_path")
        if not tpl_raw_path:
            print(f"[CẢNH BÁO] Template '{name}' thiếu template_path.")
            return

        tpl_path = self._resolve(str(tpl_raw_path))
        if not tpl_path.exists():
            print(f"[CẢNH BÁO] Thiếu file ảnh template '{name}': {tpl_path}")
            return

        tpl_img = cv2.imread(str(tpl_path), cv2.IMREAD_COLOR)
        if tpl_img is None or tpl_img.size == 0:
            print(f"[CẢNH BÁO] Không đọc được template '{name}': {tpl_path}")
            return

        mask_img: Optional[np.ndarray] = None
        use_mask = bool(cfg.get("use_circle_mask", False))
        mask_raw_path = cfg.get("mask_path")
        if use_mask and mask_raw_path:
            mask_path = self._resolve(str(mask_raw_path))
            if not mask_path.exists():
                print(f"[CẢNH BÁO] Template '{name}' bật mask nhưng thiếu file: {mask_path}")
                return
            loaded_mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)
            if loaded_mask is None or loaded_mask.shape[:2] != tpl_img.shape[:2]:
                print(
                    f"[CẢNH BÁO] File mask của '{name}' không khớp kích thước template "
                    f"{tpl_img.shape[:2]}: {mask_path}"
                )
                return
            # Ensure strictly binary uint8 mask (0 or 255).
            mask_img = np.where(loaded_mask > 127, np.uint8(255), np.uint8(0))
            if int(np.count_nonzero(mask_img)) == 0:
                print(f"[CẢNH BÁO] Mask của '{name}' rỗng (không có pixel trắng).")
                return
        elif use_mask and not mask_raw_path:
            print(f"[CẢNH BÁO] Template '{name}' bật use_circle_mask nhưng mask_path là null.")

        method_name = str(cfg.get("method", "TM_CCOEFF_NORMED")).upper()
        if method_name not in _SUPPORTED_METHODS:
            print(f"[CẢNH BÁO] Method '{method_name}' của '{name}' không hợp lệ, dùng TM_CCOEFF_NORMED.")
            method_name = "TM_CCOEFF_NORMED"
        method_code = _SUPPORTED_METHODS[method_name]

        threshold = float(cfg.get("threshold", 0.80))
        search_scale = max(0.25, min(1.0, float(cfg.get("search_scale", 1.0))))
        raw_scales = cfg.get("scales", [1.0]) or [1.0]
        scales = [float(s) for s in raw_scales if float(s) > 0.1]
        if not scales:
            scales = [1.0]

        base_h, base_w = tpl_img.shape[:2]
        variants: List[_LoadedVariant] = []
        for s in scales:
            orig_w = max(4, int(round(base_w * s)))
            orig_h = max(4, int(round(base_h * s)))
            eff_s = s * search_scale
            if abs(eff_s - 1.0) < 1e-4:
                v_img = tpl_img
                v_mask = mask_img
            else:
                vw = max(4, int(round(base_w * eff_s)))
                vh = max(4, int(round(base_h * eff_s)))
                interp = cv2.INTER_AREA if eff_s < 1.0 else cv2.INTER_LINEAR
                v_img = cv2.resize(tpl_img, (vw, vh), interpolation=interp)
                if mask_img is not None:
                    resized_mask = cv2.resize(mask_img, (vw, vh), interpolation=cv2.INTER_NEAREST)
                    v_mask = np.where(resized_mask > 127, np.uint8(255), np.uint8(0))
                    if int(np.count_nonzero(v_mask)) == 0:
                        continue
                else:
                    v_mask = None
            vh, vw = v_img.shape[:2]
            variants.append(
                _LoadedVariant(scale=s, image=v_img, mask=v_mask, w=vw, h=vh, orig_w=orig_w, orig_h=orig_h)
            )

        if not variants:
            print(f"[CẢNH BÁO] Không tạo được biến thể hợp lệ nào cho template '{name}'.")
            return

        self._templates[name] = _LoadedTemplate(
            name=name,
            threshold=threshold,
            method_name=method_name,
            method_code=method_code,
            used_mask=mask_img is not None,
            search_scale=search_scale,
            variants=variants,
        )

    def has_template(self, name: str) -> bool:
        return name in self._templates

    def loaded_names(self) -> List[str]:
        return list(self._templates.keys())

    def get_threshold(self, name: str) -> Optional[float]:
        tpl = self._templates.get(name)
        return None if tpl is None else tpl.threshold

    def match(
        self,
        name: str,
        image_bgr: np.ndarray,
        threshold_override: Optional[float] = None,
    ) -> Optional[MatchResult]:
        """Match template `name` inside `image_bgr`.

        Returns the best MatchResult (even when found=False) for diagnostics,
        or None if the template is not loaded or `image_bgr` is smaller than all scales.
        """
        tpl = self._templates.get(name)
        if tpl is None or image_bgr is None or image_bgr.size == 0:
            return None

        t0 = time.perf_counter()
        ih, iw = image_bgr.shape[:2]
        threshold = tpl.threshold if threshold_override is None else float(threshold_override)

        ss = tpl.search_scale
        if abs(ss - 1.0) < 1e-4:
            haystack = image_bgr
            hh, hw = ih, iw
        else:
            hw = max(1, int(round(iw * ss)))
            hh = max(1, int(round(ih * ss)))
            haystack = cv2.resize(image_bgr, (hw, hh), interpolation=cv2.INTER_AREA)

        best_score = -1.0
        best_loc: Optional[Tuple[int, int]] = None
        best_variant: Optional[_LoadedVariant] = None

        for var in tpl.variants:
            if hh < var.h or hw < var.w:
                continue

            if var.mask is not None:
                res = cv2.matchTemplate(haystack, var.image, tpl.method_code, mask=var.mask)
            else:
                res = cv2.matchTemplate(haystack, var.image, tpl.method_code)

            # OpenCV can return inf/nan or huge values on flat patches when using a mask.
            # Convert non-finite values to -1.0 so zero-variance areas never cause false positives.
            res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
            res = np.where((res > 1.01) | (res < -1.01), -1.0, res)
            res = np.clip(res, -1.0, 1.0)

            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            score = float(max_val)
            if not math.isfinite(score):
                continue

            if best_variant is None or score > best_score:
                best_score = score
                best_loc = (int(max_loc[0]), int(max_loc[1]))
                best_variant = var

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if best_variant is None or best_loc is None:
            return None

        bx = max(0, min(iw - 1, int(round(best_loc[0] / ss))))
        by = max(0, min(ih - 1, int(round(best_loc[1] / ss))))
        bw = max(1, min(iw - bx, int(round(best_variant.orig_w))))
        bh = max(1, min(ih - by, int(round(best_variant.orig_h))))
        return MatchResult(
            name=name,
            found=(best_score >= threshold),
            score=best_score,
            threshold=threshold,
            scale=best_variant.scale,
            x=bx,
            y=by,
            w=bw,
            h=bh,
            center_x=bx + bw // 2,
            center_y=by + bh // 2,
            used_mask=tpl.used_mask,
            elapsed_ms=elapsed_ms,
        )
