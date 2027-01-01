"""Normalized [0, 1000] coordinate primitives and crop-zoom remapping.

Provides scale-invariant coordinate representations (:class:`NormPoint`,
:class:`NormBox`) and :func:`plan_zoom_crop` for high-DPI desktop grounding
without requiring external vision or geometry dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

NORM_MAX = 1000.0


def _clamp_norm(val: float) -> float:
    if val < 0.0:
        return 0.0
    if val > NORM_MAX:
        return NORM_MAX
    return float(val)


def _clamp_int(val: int, lo: int, hi: int) -> int:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


@dataclass(frozen=True)
class NormPoint:
    """Point in normalized ``[0, 1000]`` screen space."""

    x: float
    y: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", _clamp_norm(float(self.x)))
        object.__setattr__(self, "y", _clamp_norm(float(self.y)))

    def to_pixels(self, width: int, height: int, scale: float = 1.0) -> Tuple[int, int]:
        """Convert normalized point to clamped physical pixel coordinates."""
        eff_scale = max(0.01, float(scale))
        phys_w = max(1, int(round(width * eff_scale)))
        phys_h = max(1, int(round(height * eff_scale)))
        px = _clamp_int(int(round((self.x / NORM_MAX) * phys_w)), 0, phys_w - 1)
        py = _clamp_int(int(round((self.y / NORM_MAX) * phys_h)), 0, phys_h - 1)
        return px, py

    @classmethod
    def from_pixels(
        cls,
        px: float,
        py: float,
        width: int,
        height: int,
        scale: float = 1.0,
    ) -> NormPoint:
        """Convert pixel coordinates back to clamped ``[0, 1000]`` space."""
        eff_scale = max(0.01, float(scale))
        phys_w = max(1.0, float(width) * eff_scale)
        phys_h = max(1.0, float(height) * eff_scale)
        return cls(
            x=(float(px) / phys_w) * NORM_MAX,
            y=(float(py) / phys_h) * NORM_MAX,
        )


@dataclass(frozen=True)
class NormBox:
    """Axis-aligned bounding box in normalized ``[0, 1000]`` screen space."""

    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        nx1 = _clamp_norm(float(self.x1))
        ny1 = _clamp_norm(float(self.y1))
        nx2 = _clamp_norm(float(self.x2))
        ny2 = _clamp_norm(float(self.y2))
        object.__setattr__(self, "x1", min(nx1, nx2))
        object.__setattr__(self, "y1", min(ny1, ny2))
        object.__setattr__(self, "x2", max(nx1, nx2))
        object.__setattr__(self, "y2", max(ny1, ny2))

    def center(self) -> NormPoint:
        return NormPoint(x=(self.x1 + self.x2) / 2.0, y=(self.y1 + self.y2) / 2.0)

    def to_pixels(self, width: int, height: int, scale: float = 1.0) -> Tuple[int, int, int, int]:
        """Convert normalized box to clamped ``(x1, y1, x2, y2)`` physical pixels."""
        eff_scale = max(0.01, float(scale))
        phys_w = max(1, int(round(width * eff_scale)))
        phys_h = max(1, int(round(height * eff_scale)))
        px1 = _clamp_int(int(round((self.x1 / NORM_MAX) * phys_w)), 0, phys_w)
        py1 = _clamp_int(int(round((self.y1 / NORM_MAX) * phys_h)), 0, phys_h)
        px2 = _clamp_int(int(round((self.x2 / NORM_MAX) * phys_w)), 0, phys_w)
        py2 = _clamp_int(int(round((self.y2 / NORM_MAX) * phys_h)), 0, phys_h)
        return px1, py1, max(px1, px2), max(py1, py2)

    @classmethod
    def from_pixels(
        cls,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        width: int,
        height: int,
        scale: float = 1.0,
    ) -> NormBox:
        """Convert pixel bounds back to clamped ``[0, 1000]`` space."""
        eff_scale = max(0.01, float(scale))
        phys_w = max(1.0, float(width) * eff_scale)
        phys_h = max(1.0, float(height) * eff_scale)
        return cls(
            x1=(float(x1) / phys_w) * NORM_MAX,
            y1=(float(y1) / phys_h) * NORM_MAX,
            x2=(float(x2) / phys_w) * NORM_MAX,
            y2=(float(y2) / phys_h) * NORM_MAX,
        )


@dataclass(frozen=True)
class ZoomCropPlan:
    """Native-resolution crop plan with full-frame coordinate remapping."""

    crop_box_px: Tuple[int, int, int, int]
    crop_norm_box: NormBox
    frame_size: Tuple[int, int]

    def remap_crop_point(self, crop_px_x: float, crop_px_y: float) -> NormPoint:
        """Map a pixel coordinate inside the cropped image to full-frame ``NormPoint``."""
        cx1, cy1, cx2, cy2 = self.crop_box_px
        cw = max(1, cx2 - cx1)
        ch = max(1, cy2 - cy1)
        clamped_x = max(0.0, min(float(crop_px_x), float(cw)))
        clamped_y = max(0.0, min(float(crop_px_y), float(ch)))
        fw, fh = max(1, self.frame_size[0]), max(1, self.frame_size[1])
        return NormPoint.from_pixels(cx1 + clamped_x, cy1 + clamped_y, fw, fh, scale=1.0)

    def remap_crop_norm_point(self, norm_pt: NormPoint) -> NormPoint:
        """Map a ``[0, 1000]`` point predicted on the crop back to full-frame ``NormPoint``."""
        span_x = self.crop_norm_box.x2 - self.crop_norm_box.x1
        span_y = self.crop_norm_box.y2 - self.crop_norm_box.y1
        return NormPoint(
            x=self.crop_norm_box.x1 + (norm_pt.x / NORM_MAX) * span_x,
            y=self.crop_norm_box.y1 + (norm_pt.y / NORM_MAX) * span_y,
        )


def plan_zoom_crop(
    target_box: NormBox,
    frame_size: Tuple[int, int],
    *,
    pad_ratio: float = 0.25,
    min_crop: int = 160,
) -> ZoomCropPlan:
    """Compute a padded native-resolution crop box and coordinate remap helper."""
    fw = max(1, int(frame_size[0]))
    fh = max(1, int(frame_size[1]))
    px1, py1, px2, py2 = target_box.to_pixels(fw, fh, scale=1.0)

    bw = max(1, px2 - px1)
    bh = max(1, py2 - py1)
    pad_x = int(round(bw * max(0.0, float(pad_ratio))))
    pad_y = int(round(bh * max(0.0, float(pad_ratio))))

    cx1 = max(0, px1 - pad_x)
    cy1 = max(0, py1 - pad_y)
    cx2 = min(fw, px2 + pad_x)
    cy2 = min(fh, py2 + pad_y)

    eff_min_w = min(fw, max(1, int(min_crop)))
    eff_min_h = min(fh, max(1, int(min_crop)))

    if (cx2 - cx1) < eff_min_w:
        need = eff_min_w - (cx2 - cx1)
        cx1 = max(0, cx1 - need // 2)
        cx2 = min(fw, cx1 + eff_min_w)
        cx1 = max(0, cx2 - eff_min_w)

    if (cy2 - cy1) < eff_min_h:
        need = eff_min_h - (cy2 - cy1)
        cy1 = max(0, cy1 - need // 2)
        cy2 = min(fh, cy1 + eff_min_h)
        cy1 = max(0, cy2 - eff_min_h)

    crop_norm = NormBox.from_pixels(cx1, cy1, cx2, cy2, fw, fh, scale=1.0)
    return ZoomCropPlan(
        crop_box_px=(cx1, cy1, cx2, cy2),
        crop_norm_box=crop_norm,
        frame_size=(fw, fh),
    )


__all__ = [
    "NORM_MAX",
    "NormBox",
    "NormPoint",
    "ZoomCropPlan",
    "plan_zoom_crop",
]
