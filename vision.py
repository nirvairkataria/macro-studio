"""
vision.py - screen capture + computer vision.

* mss based multi-monitor capture (all coordinates are PHYSICAL virtual-desktop
  pixels; main.py makes the process per-monitor DPI aware).
* Multi-scale, shape-masked OpenCV template matching with an optional
  coarse-to-fine (pyramid) speed-up.
* Pixel colour checks and optional OCR (pytesseract -> easyocr fallback).
"""
from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass, field

import cv2
import mss
import numpy as np

from models import mask_name_for

_local = threading.local()


class VisionError(Exception):
    pass


# --------------------------------------------------------------------------- #
#  Capture
# --------------------------------------------------------------------------- #
def _sct():
    """mss instances are not thread safe -> one per thread."""
    s = getattr(_local, "sct", None)
    if s is None:
        s = mss.mss()
        _local.sct = s
    return s


def monitors() -> list[dict]:
    """mss monitor list.  [0] = whole virtual desktop, [1..] = individual monitors."""
    return [dict(m) for m in _sct().monitors]


def virtual_rect() -> tuple[int, int, int, int]:
    m = _sct().monitors[0]
    return m["left"], m["top"], m["width"], m["height"]


def clip_rect(rect) -> tuple[int, int, int, int]:
    vx, vy, vw, vh = virtual_rect()
    x, y, w, h = [int(v) for v in rect]
    x0, y0 = max(x, vx), max(y, vy)
    x1, y1 = min(x + w, vx + vw), min(y + h, vy + vh)
    return x0, y0, max(0, x1 - x0), max(0, y1 - y0)


def grab(rect=None) -> np.ndarray:
    """Return a BGR uint8 image of rect=(x, y, w, h) (default: whole virtual desktop)."""
    rect = virtual_rect() if rect is None else clip_rect(rect)
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        raise VisionError(f"Search region {rect} is outside the screen")
    shot = _sct().grab({"left": x, "top": y, "width": w, "height": h})
    return np.ascontiguousarray(np.asarray(shot)[:, :, :3])


def resolve_region(p: dict) -> tuple[int, int, int, int]:
    mode = p.get("region_mode", "desktop")
    if mode == "monitor":
        mons = _sct().monitors
        idx = int(p.get("monitor", 1))
        if idx < 1 or idx >= len(mons):
            raise VisionError(f"Monitor {idx} does not exist (found {len(mons) - 1})")
        m = mons[idx]
        return m["left"], m["top"], m["width"], m["height"]
    if mode == "window":
        import windows
        try:
            return clip_rect(list(windows.rect(str(p.get("region_window", "")).strip())))
        except windows.WindowError as e:
            raise VisionError(str(e)) from e
    if mode == "region":
        r = [int(v) for v in p.get("region", [0, 0, 0, 0])]
        if r[2] <= 0 or r[3] <= 0:
            raise VisionError("Custom search region has zero size - draw it first")
        return clip_rect(r)
    return virtual_rect()


# --------------------------------------------------------------------------- #
#  Pixels / colours
# --------------------------------------------------------------------------- #
def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = str(h).strip().lstrip("#")
    if len(h) != 6:
        raise VisionError(f"Bad colour '{h}'")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def rgb_to_hex(rgb) -> str:
    return "#%02X%02X%02X" % tuple(int(v) for v in rgb[:3])


def get_pixel(x: int, y: int) -> tuple[int, int, int]:
    img = grab((x, y, 1, 1))
    b, g, r = img[0, 0]
    return int(r), int(g), int(b)


def color_matches(rgb, target_rgb, tolerance_pct: float) -> bool:
    limit = 255.0 * float(tolerance_pct) / 100.0
    return all(abs(int(a) - int(b)) <= limit for a, b in zip(rgb, target_rgb))


# --------------------------------------------------------------------------- #
#  Template IO / masks
# --------------------------------------------------------------------------- #
def imread(path: str, flags=cv2.IMREAD_UNCHANGED):
    """Unicode-path safe imread."""
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, flags)


def imwrite(path: str, img) -> None:
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise VisionError(f"Could not encode {path}")
    buf.tofile(path)


def make_mask(shape: str, w: int, h: int, points=None):
    """Binary uint8 mask (255 = compare, 0 = ignore). None for rectangles."""
    if shape == "rect" or w <= 0 or h <= 0:
        return None
    mask = np.zeros((h, w), np.uint8)
    if shape == "ellipse":
        cv2.ellipse(mask, (w // 2, h // 2), (max(1, w // 2), max(1, h // 2)), 0, 0, 360, 255, -1)
    elif shape == "diamond":
        pts = np.array([[w // 2, 0], [w - 1, h // 2], [w // 2, h - 1], [0, h // 2]], np.int32)
        cv2.fillPoly(mask, [pts], 255)
    elif shape == "freeform" and points is not None and len(points) >= 3:
        pts = np.array([[int(round(px)), int(round(py))] for px, py in points], np.int32)
        cv2.fillPoly(mask, [pts], 255)
    else:
        return None
    return mask


def save_template(assets_dir: str, name: str, bgr: np.ndarray, mask) -> None:
    os.makedirs(assets_dir, exist_ok=True)
    imwrite(os.path.join(assets_dir, name), bgr)
    mpath = os.path.join(assets_dir, mask_name_for(name))
    if mask is not None:
        imwrite(mpath, mask)
    elif os.path.exists(mpath):
        os.remove(mpath)


def import_png(src: str):
    """Load an external image. Returns (bgr, mask|None). Alpha channel -> mask."""
    img = imread(src)
    if img is None:
        raise VisionError(f"Cannot read image {src}")
    mask = None
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.shape[2] == 4:
        alpha = img[:, :, 3]
        if alpha.min() < 250:
            mask = np.where(alpha > 127, 255, 0).astype(np.uint8)
        img = img[:, :, :3].copy()
    return img, mask


class _TemplateCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict = {}

    def load(self, assets_dir: str, name: str):
        path = os.path.join(assets_dir, name)
        mpath = os.path.join(assets_dir, mask_name_for(name))
        if not os.path.exists(path):
            raise VisionError(f"Template image not found: {name}")
        key = (path, os.path.getmtime(path), os.path.getmtime(mpath) if os.path.exists(mpath) else 0)
        with self._lock:
            hit = self._cache.get(path)
            if hit and hit[0] == key:
                return hit[1], hit[2]
        bgr, mask = import_png(path)
        if os.path.exists(mpath):
            m = imread(mpath, cv2.IMREAD_GRAYSCALE)
            if m is not None and m.shape[:2] == bgr.shape[:2]:
                mask = np.where(m > 127, 255, 0).astype(np.uint8)
        if mask is not None and mask.min() == 255:
            mask = None   # fully opaque -> unmasked (faster)
        with self._lock:
            self._cache[path] = (key, bgr, mask)
        return bgr, mask


template_cache = _TemplateCache()


# --------------------------------------------------------------------------- #
#  Template matching
# --------------------------------------------------------------------------- #
@dataclass
class MatchResult:
    found: bool = False
    x: int = 0          # bounding box of the match, physical desktop coordinates
    y: int = 0
    w: int = 0
    h: int = 0
    confidence: float = 0.0      # final score = min(overall similarity, detail similarity)
    scale: float = 1.0
    angle: float = 0.0
    elapsed_ms: float = 0.0
    shape: str = "rect"
    threshold: float = 0.8
    note: str = ""
    overall: float = 0.0
    detail: float | None = None
    mode: str = "template"
    center: tuple | None = None
    matched: str = ""            # text mode: the words that matched
    ocr_text: str = ""           # text mode: everything that was read
    near: list = field(default_factory=list)   # text mode: TextHit near misses (screen coordinates)
    color_ok: bool = True

    @property
    def cx(self) -> int:
        return int(self.center[0]) if self.center else int(self.x + self.w / 2)

    @property
    def cy(self) -> int:
        return int(self.center[1]) if self.center else int(self.y + self.h / 2)

    def summary(self) -> str:
        state = "FOUND" if self.found else "not found"
        if self.mode == "text":
            s = state
            if self.found:
                s += f" {self.matched!r} at ({self.cx}, {self.cy})  OCR conf {self.overall * 100:.0f}%"
            s += f"  [{self.elapsed_ms:.0f} ms]"
            return s + (f"  {self.note}" if self.note else "")
        s = (f"{state}: conf {self.confidence * 100:.1f}% (need {self.threshold * 100:.0f}%) "
             f"scale {self.scale:.2f}x")
        if abs(self.angle) >= 0.5:
            s += f" rot {self.angle:+.0f}°"
        if not self.found and self.detail is not None and self.overall - self.confidence > 0.05:
            s += f" [overall {self.overall * 100:.0f}% but details differ]"
        if self.found:
            s += f" at ({self.cx}, {self.cy})"
        s += f"  [{self.elapsed_ms:.0f} ms]"
        if self.note:
            s += f"  {self.note}"
        return s


def tolerance_to_threshold(tol: float) -> float:
    return float(min(0.999, max(0.05, 1.0 - float(tol) / 100.0)))


def scale_list(smin: float, smax: float, step: float) -> list[float]:
    smin, smax = float(smin), float(smax)
    if smax < smin:
        smin, smax = smax, smin
    step = max(0.01, float(step))
    n = int(round((smax - smin) / step))
    scales = [round(smin + i * step, 4) for i in range(n + 1)] if smax > smin else [smin]
    if scales[-1] < smax - 1e-6:
        scales.append(smax)
    # try 1.0 first (most common) then outwards - nice for early exit
    return sorted(scales, key=lambda s: abs(s - 1.0))


def angle_list(limit: float, step: float) -> list[float]:
    """Angles in [-limit, +limit] (degrees), 0 first then alternating outwards."""
    limit = float(min(180.0, max(0.0, limit)))
    if limit < 0.5:
        return [0.0]
    step = max(0.5, float(step))
    n = int(np.ceil(limit / step))
    out = [0.0]
    for i in range(1, n + 1):
        a = min(limit, i * step)
        out += [a, -a]
    if limit >= 180.0:      # +180 and -180 are the same orientation
        out = [a for a in out if a != -180.0]
    return list(dict.fromkeys(round(a, 2) for a in out))


def _resize(img, w, h, nearest=False):
    if nearest:
        interp = cv2.INTER_NEAREST
    else:
        interp = cv2.INTER_AREA if w < img.shape[1] else cv2.INTER_LINEAR
    return cv2.resize(img, (max(1, int(round(w))), max(1, int(round(h)))), interpolation=interp)


def _conf_map(hay, tpl, mask, method):
    """Confidence map in [0, 1] (higher is better) for every top-left position."""
    if method == "ccoeff" and float(tpl.std()) < 1.0:
        method = "sqdiff"      # flat template -> CCOEFF undefined
    if method == "sqdiff":
        res = cv2.matchTemplate(hay, tpl, cv2.TM_SQDIFF_NORMED, mask=mask) if mask is not None \
            else cv2.matchTemplate(hay, tpl, cv2.TM_SQDIFF_NORMED)
        res = np.nan_to_num(res, nan=1.0, posinf=1.0, neginf=1.0)
        conf = 1.0 - np.clip(res, 0.0, 1.0)
    else:
        res = cv2.matchTemplate(hay, tpl, cv2.TM_CCOEFF_NORMED, mask=mask) if mask is not None \
            else cv2.matchTemplate(hay, tpl, cv2.TM_CCOEFF_NORMED)
        res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
        res[res > 1.01] = 0.0   # masked CCOEFF can explode on flat areas
        conf = np.clip(res, 0.0, 1.0)
    return conf


def _match(hay, tpl, mask, method):
    """Return (best_confidence, (x, y)) where confidence is in [0, 1] (higher is better)."""
    _, maxv, _, maxloc = cv2.minMaxLoc(_conf_map(hay, tpl, mask, method))
    return float(maxv), maxloc


def _mean_color(img, mask):
    if mask is None:
        return img.reshape(-1, img.shape[2]).mean(axis=0)
    sel = mask > 0
    if not sel.any():
        return img.reshape(-1, img.shape[2]).mean(axis=0)
    return img[sel].mean(axis=0)


def _variant(tpl, mask, s, angle, f=1.0):
    """Template (+mask) scaled by s*f and rotated by `angle` degrees on an expanded canvas.
    Pixels outside the rotated template are masked out, so the background never counts."""
    th, tw = tpl.shape[:2]
    w2, h2 = int(round(tw * s * f)), int(round(th * s * f))
    if w2 < 3 or h2 < 3:
        return None, None
    t = _resize(tpl, w2, h2) if (w2, h2) != (tw, th) else tpl
    m = (_resize(mask, w2, h2, nearest=True) if (w2, h2) != (tw, th) else mask) if mask is not None else None
    if abs(angle) < 1e-6:
        return t, m
    if m is None:
        m = np.full((h2, w2), 255, np.uint8)
    rad = np.deg2rad(angle)
    c, sn = abs(np.cos(rad)), abs(np.sin(rad))
    nw, nh = int(np.ceil(h2 * sn + w2 * c)), int(np.ceil(h2 * c + w2 * sn))
    M = cv2.getRotationMatrix2D((w2 / 2, h2 / 2), angle, 1.0)
    M[0, 2] += nw / 2 - w2 / 2
    M[1, 2] += nh / 2 - h2 / 2
    t = cv2.warpAffine(t, M, (nw, nh), flags=cv2.INTER_LINEAR, borderValue=0)
    m = cv2.warpAffine(m, M, (nw, nh), flags=cv2.INTER_NEAREST, borderValue=0)
    if min(nw, nh) > 8:
        m = cv2.erode(m, np.ones((3, 3), np.uint8))   # drop interpolated edge pixels
    return t, m


def _similarity_H(tw, th, s, angle, cx, cy):
    """3x3 transform mapping template pixels -> screen pixels (scale, rotation, centre)."""
    M = cv2.getRotationMatrix2D((tw / 2, th / 2), angle, s)
    M[0, 2] += cx - tw / 2
    M[1, 2] += cy - th / 2
    return np.vstack([M, [0, 0, 1]])


# --------------------------------------------------------------------------- #
#  Verification: straighten the candidate back into the template frame and
#  score it (a) overall and (b) in detail, so look-alikes are rejected.
# --------------------------------------------------------------------------- #
def _gray(img):
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img


BAND_RATIO = 0.06


def detail_score(patch_gray, tpl_gray, mask) -> float | None:
    """1 = every local area matches, 0 (or less) = some area differs as much as the template's contrast.
    Gain/offset are fitted first (lighting changes are ignored); both images are lightly smoothed so
    resampling from scaling/rotation doesn't count, while different glyphs/details still do."""
    th, tw = tpl_gray.shape[:2]
    m = (mask > 0).astype(np.float32) if mask is not None else np.ones((th, tw), np.float32)
    # ignore a thin band along the outline: background showing through rounded corners, a hover glow,
    # anti-aliased or slightly cropped edges change there from one frame to the next without the
    # target being any different
    band = int(np.clip(round(min(th, tw) * BAND_RATIO), 1, 10)) if min(th, tw) >= 16 else 0
    if band:
        m = cv2.erode(np.pad(m, 1), np.ones((2 * band + 1, 2 * band + 1), np.uint8))[1:-1, 1:-1]
    sel = m > 0
    if sel.sum() < 30:
        return None
    sigma = 1.0 if min(th, tw) >= 24 else 0.7
    t32, p32 = tpl_gray.astype(np.float32), patch_gray.astype(np.float32)
    g_t0 = cv2.GaussianBlur(t32, (0, 0), sigma)
    contrast = float(g_t0[sel].std())
    if contrast < 6.0:
        return None          # flat template: nothing to compare in detail
    k = int(np.clip(round(min(th, tw) * 0.10), 5, 25))
    den = cv2.boxFilter(m, -1, (k, k), normalize=False)
    ones = np.ones(int(sel.sum()), np.float32)
    best = None
    # One of the two images may be softer (sub-pixel position, scaling, a blurry capture or video
    # compression). Bring the sharper one down to the softer one's level before comparing: that never
    # turns a different digit, letter or icon into the same one, but stops sharpness alone from counting.
    for st, sp in ((1.0, 1.0), (1.5, 1.0), (2.1, 1.0), (1.0, 1.5), (1.0, 2.1)):
        g_t = g_t0 if st == 1.0 else cv2.GaussianBlur(t32, (0, 0), sigma * st)
        g_p = cv2.GaussianBlur(p32, (0, 0), sigma * sp)
        coef, *_ = np.linalg.lstsq(np.vstack([g_p[sel], ones]).T, g_t[sel], rcond=None)
        if coef[0] <= 0:
            continue         # inverted contrast is not a match
        r = np.abs(g_p * coef[0] + coef[1] - g_t) * m
        local = cv2.boxFilter(r, -1, (k, k), normalize=False) / np.maximum(den, 1.0)
        local[den < 0.6 * k * k] = 0.0
        worst = float(local.max())
        best = worst if best is None else min(best, worst)
    if best is None:
        return 0.0
    return float(np.clip(1.0 - best / contrast, -1.0, 1.0))


def polish(hay, H, tpl, mask, perspective=False):
    """Sub-pixel alignment (ECC) of a candidate transform. The coarse search lands within a pixel or
    a few percent of scale; the detail check needs the two images on top of each other.
    Returns the polished 3x3 transform, or the original one if ECC fails or wanders off."""
    th, tw = tpl.shape[:2]
    if min(th, tw) < 8:
        return H
    rect = np.float32([[0, 0], [tw, 0], [tw, th], [0, th]])[None]
    corners = cv2.perspectiveTransform(rect, H)[0]
    pad = 4 + int(0.1 * max(tw, th))
    x0, y0 = np.floor(corners.min(axis=0)).astype(int) - pad
    x1, y1 = np.ceil(corners.max(axis=0)).astype(int) + pad
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(hay.shape[1], x1), min(hay.shape[0], y1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return H
    roi = _gray(hay[y0:y1, x0:x1]).astype(np.float32)
    shift = np.array([[1, 0, -x0], [0, 1, -y0], [0, 0, 1]], np.float64)
    W = shift @ H
    W /= W[2, 2]
    persp = perspective or abs(H[2, 0]) > 1e-9 or abs(H[2, 1]) > 1e-9
    motion = cv2.MOTION_HOMOGRAPHY if persp else cv2.MOTION_AFFINE
    warp = W.astype(np.float32) if persp else W[:2].astype(np.float32)
    tg = _gray(tpl).astype(np.float32)
    crit = (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 50, 1e-4)
    try:
        if mask is not None and hasattr(cv2, "findTransformECCWithMask"):
            tm = cv2.erode(mask, np.ones((3, 3), np.uint8)) if min(th, tw) >= 16 else mask
            _, warp = cv2.findTransformECCWithMask(tg, roi, tm, np.full(roi.shape, 255, np.uint8),
                                                   warp, motion, crit, 3)
        else:
            _, warp = cv2.findTransformECC(tg, roi, warp, motion, crit, None, 3)
    except cv2.error:
        return H
    W2 = warp.astype(np.float64) if persp else np.vstack([warp.astype(np.float64), [0, 0, 1]])
    H2 = np.linalg.inv(shift) @ W2
    moved = np.abs(cv2.perspectiveTransform(rect, H2)[0] - corners).max()
    limit = 0.35 if perspective else 0.12
    if not np.isfinite(moved) or moved > 3 + limit * max(tw, th) * np.sqrt(abs(np.linalg.det(H[:2, :2]))):
        return H
    return H2


def verify(hay, H, tpl, mask, p) -> dict:
    """Score the screen area that H (template->screen) points at."""
    th, tw = tpl.shape[:2]
    flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
    if abs(H[2, 0]) < 1e-12 and abs(H[2, 1]) < 1e-12:
        patch = cv2.warpAffine(hay, H[:2], (tw, th), flags=flags, borderValue=0)
        valid = cv2.warpAffine(np.full(hay.shape[:2], 255, np.uint8), H[:2], (tw, th),
                               flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP, borderValue=0)
    else:
        patch = cv2.warpPerspective(hay, H, (tw, th), flags=flags, borderValue=0)
        valid = cv2.warpPerspective(np.full(hay.shape[:2], 255, np.uint8), H, (tw, th),
                                    flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP, borderValue=0)
    m = valid if mask is None else cv2.bitwise_and(mask, valid)
    total = (th * tw) if mask is None else int((mask > 0).sum())
    if int((m > 0).sum()) < 0.7 * max(1, total):
        return {"overall": 0.0, "detail": None, "final": 0.0, "color_ok": False}   # mostly off-screen
    s = float(np.sqrt(abs(np.linalg.det(H[:2, :2]))))
    if s < 0.95 and min(th, tw) * s >= 6:
        # the target is shown smaller than it was captured, so the screen simply has less detail:
        # compare against the template as it looks at that size, not against detail that can't be there
        sw, sh = max(1, int(round(tw * s))), max(1, int(round(th * s)))
        tpl = cv2.resize(cv2.resize(tpl, (sw, sh), interpolation=cv2.INTER_AREA), (tw, th),
                         interpolation=cv2.INTER_LINEAR)
    gray = bool(p.get("grayscale"))
    a, b = (_gray(patch), _gray(tpl)) if gray else (patch, tpl)
    mm = None if (m > 0).all() else m
    overall, _ = _match(a, b, mm, p.get("method", "ccoeff"))
    det = detail_score(_gray(patch), _gray(tpl), m) if p.get("detail_check", True) else None
    # detail 1 -> no penalty; a look-alike with a different glyph (detail ~0.5) lands well below 80%
    final = overall if det is None else max(0.0, min(overall, 1.0 - 0.65 * (1.0 - det)))
    color_ok = True
    if p.get("color_check") and patch.ndim == 3:
        limit = max(8.0, 255.0 * float(p.get("tolerance", 20)) / 100.0 * 0.6)
        color_ok = float(np.abs(_mean_color(patch, m) - _mean_color(tpl, m)).max()) <= limit
    return {"overall": float(overall), "detail": det, "final": float(final), "color_ok": color_ok}


def color_check(hay, x, y, w, h, tpl, mask, tolerance):
    """Compare mean colour inside the mask. Returns (ok, diff, limit)."""
    patch = hay[y:y + h, x:x + w]
    limit = max(8.0, 255.0 * float(tolerance) / 100.0 * 0.6)
    if patch.shape[0] != h or patch.shape[1] != w or hay.ndim != 3:
        return True, 0.0, limit
    t2 = _resize(tpl, w, h)
    m2 = _resize(mask, w, h, nearest=True) if mask is not None else None
    diff = float(np.abs(_mean_color(patch, m2) - _mean_color(t2, m2)).max())
    return diff <= limit, diff, limit


# --------------------------------------------------------------------------- #
#  Candidates
# --------------------------------------------------------------------------- #
@dataclass
class Candidate:
    x: int                  # bounding box (absolute coordinates)
    y: int
    w: int
    h: int
    confidence: float       # final verified score
    scale: float
    color_ok: bool = True
    angle: float = 0.0
    overall: float = 0.0
    detail: float | None = None
    cx: float = 0.0
    cy: float = 0.0
    H: object = None        # template -> haystack transform (haystack coordinates)

    @property
    def rect(self):
        return self.x, self.y, self.w, self.h


def _peaks(conf, k, w, h):
    """Top-k peaks of a confidence map that are at least half a template apart."""
    cm = conf.copy()
    out = []
    for _ in range(k):
        _, mv, _, (x, y) = cv2.minMaxLoc(cm)
        if mv <= 0.0:
            break
        out.append((float(mv), (x, y)))
        cm[max(0, y - h // 2):y + h // 2 + 1, max(0, x - w // 2):x + w // 2 + 1] = 0.0
    return out


def _same_place(a, b) -> bool:
    ax, ay = a[0] + a[2] / 2, a[1] + a[3] / 2
    bx, by = b[0] + b[2] / 2, b[1] + b[3] / 2
    return abs(ax - bx) < 0.5 * max(a[2], b[2]) and abs(ay - by) < 0.5 * max(a[3], b[3])


def _candidate_from_H(hay, H, tpl, mask, p, origin, s, angle) -> Candidate:
    th, tw = tpl.shape[:2]
    v = verify(hay, H, tpl, mask, p)
    if v["overall"] > 0.45:     # roughly right: align precisely before judging the details
        H2 = polish(hay, H, tpl, mask)
        if H2 is not H:
            v2 = verify(hay, H2, tpl, mask, p)
            if v2["final"] > v["final"]:
                H, v = H2, v2
                lin = H[:2, :2]
                s = float(np.sqrt(abs(np.linalg.det(lin))))
                angle = float(np.degrees(np.arctan2(-lin[1, 0], lin[0, 0])))
    corners = cv2.perspectiveTransform(np.float32([[0, 0], [tw, 0], [tw, th], [0, th]])[None], H)[0]
    x0, y0 = corners.min(axis=0)
    x1, y1 = corners.max(axis=0)
    c = cv2.perspectiveTransform(np.float32([[[tw / 2, th / 2]]]), H)[0, 0]
    ox, oy = origin
    return Candidate(int(round(x0)) + ox, int(round(y0)) + oy, int(round(x1 - x0)), int(round(y1 - y0)),
                     v["final"], round(float(s), 3), v["color_ok"], round(float(angle), 1), v["overall"],
                     v["detail"], float(c[0]) + ox, float(c[1]) + oy, H)


def _rank(cands: list, k: int) -> list:
    cands = sorted(cands, key=lambda c: (c.color_ok, c.confidence), reverse=True)
    out = []
    for c in cands:
        if not any(_same_place(c.rect, d.rect) for d in out):
            out.append(c)
        if len(out) >= k:
            break
    return out


_pools: dict = {}


def _pool(n):
    from concurrent.futures import ThreadPoolExecutor
    if n not in _pools:
        _pools[n] = ThreadPoolExecutor(max_workers=n, thread_name_prefix="match")
    return _pools[n]


def _template_search(hay, origin, tpl, mask, p, fast=True, stop_event=None, progress=None, k=4,
                     exhaustive=False, prune=True):
    method = p.get("method", "ccoeff")
    gray = bool(p.get("grayscale"))
    threshold = tolerance_to_threshold(p.get("tolerance", 20))
    scales = sorted(scale_list(p.get("scale_min", 1), p.get("scale_max", 1), p.get("scale_step", 0.05)))
    sstep = abs(scales[1] - scales[0]) if len(scales) > 1 else 0.05
    H_, W_ = hay.shape[:2]
    th, tw = tpl.shape[:2]
    smallest = min(th, tw) * min(scales)
    if fast:
        f = float(min(1.0, max(0.2, (15.0 if float(p.get("rotation", 0) or 0) > 30 else 18.0) / max(smallest, 1e-6))))
        if H_ * W_ * f * f < 150_000:
            # small search area: keep more resolution - but no more than a ~48 px coarse template needs
            f = min(1.0, float(np.sqrt(150_000 / max(1, H_ * W_))), max(f, 48.0 / max(smallest, 1e-6)))
        hay_c, tpl_c = _gray(hay), _gray(tpl)
    else:
        f = 1.0
        hay_c, tpl_c = (_gray(hay), _gray(tpl)) if gray else (hay, tpl)
    if f < 1.0:
        hay_c = _resize(hay_c, W_ * f, H_ * f)
    hay_m, tpl_m = (_gray(hay), _gray(tpl)) if gray else (hay, tpl)

    # angle steps: coarse step moves the template's rim ~1.5 px at coarse resolution
    rot = float(p.get("rotation", 0) or 0)
    radius = 0.5 * np.hypot(tw, th) * float(np.median(scales))
    astep_c = float(np.clip(np.degrees(2.0 / max(radius * f, 1.0)), 2.0, 30.0))
    astep_f = float(np.clip(np.degrees(0.8 / max(radius, 1.0)), 0.5, astep_c / 2))
    angles = angle_list(rot, astep_c)
    if len(angles) > 1:
        # with rotation the search grid multiplies: coarse scale steps only need to move the
        # template's size ~1.5 px at coarse resolution (the refine pass looks in between)
        need = 1.5 / max(min(th, tw) * f, 1.0)
        if need > sstep * 1.4:
            n = max(1, int(round((scales[-1] - scales[0]) / need)))
            scales = sorted({round(scales[0] + i * (scales[-1] - scales[0]) / n, 4) for i in range(n + 1)})
            sstep = abs(scales[1] - scales[0]) if len(scales) > 1 else sstep
    combos = [(s, a) for a in angles for s in scales]
    if not exhaustive:
        # most targets are shown at (about) the captured size and upright: look there first, so the early exit
        # usually comes after one coarse pass instead of after the whole range
        combos.sort(key=lambda c: (abs(c[1]), abs(np.log(max(c[0], 1e-6)))))
    # Refining a coarse hit (full resolution, masked, verified) is what costs time. A spot whose coarse score
    # is far below the threshold can't refine into a match, so for a normal search it is skipped - a search
    # that finds nothing then takes a few ms instead of a few hundred. Exhaustive / analysis searches keep all.
    floor = -1.0 if (exhaustive or not prune) else min(threshold - 0.3, 0.5)

    def refine(x_c, y_c, w_c, h_c, s0, a0):
        """Full-res, fine scale/angle search around a coarse hit; returns verified Candidate."""
        cx, cy = (x_c + w_c / 2) / f, (y_c + h_c / 2) / f
        best = None
        ss = sorted({s for s in (s0 - sstep / 2, s0, s0 + sstep / 2) if s > 0}, key=lambda s: abs(s - s0))
        if len(angles) > 1:
            n = max(1, int(round(astep_c / 2 / astep_f)))
            aa = sorted({round(a0 + i * astep_f, 2) for i in range(-n, n + 1)})
            aa = [a for a in aa if abs(a) <= rot + 1e-6] or [a0]
        else:
            aa = [0.0]
        for s in ss:
            for a in aa:
                t2, m2 = _variant(tpl_m, mask, s, a)
                if t2 is None or (m2 is not None and not m2.any()):
                    continue
                vh, vw = t2.shape[:2]
                margin = int(max(6, 2.5 / f + 0.08 * max(vw, vh)))
                rx0, ry0 = max(0, int(cx - vw / 2) - margin), max(0, int(cy - vh / 2) - margin)
                rx1, ry1 = min(W_, int(cx + vw / 2) + margin), min(H_, int(cy + vh / 2) + margin)
                roi = hay_m[ry0:ry1, rx0:rx1]
                if vw > roi.shape[1] or vh > roi.shape[0]:
                    continue
                conf, (lx, ly) = _match(roi, t2, m2, method)
                if best is None or conf > best[0]:
                    best = (conf, rx0 + lx + vw / 2, ry0 + ly + vh / 2, s, a)
            if not exhaustive and best is not None and best[0] >= 0.97:
                break                       # (the coarse scale first) near-perfect already: skip the in-betweens
        if best is None:
            return None
        _, ccx, ccy, s, a = best
        return _candidate_from_H(hay, _similarity_H(tw, th, s, a, ccx, ccy), tpl, mask, p, origin, s, a)

    def coarse(combo):
        s, a = combo
        t2, m2 = _variant(tpl_c, mask, s, a, f)
        if t2 is None or t2.shape[1] > hay_c.shape[1] or t2.shape[0] > hay_c.shape[0] \
                or (m2 is not None and not m2.any()):
            return []
        vh, vw = t2.shape[:2]
        return [(conf, x, y, vw, vh, s, a) for conf, (x, y) in _peaks(_conf_map(hay_c, t2, m2, method), 3, vw, vh)]

    raw = []
    refined = set()                         # coarse hits already refined (never refine the same one twice)
    live_best, live_coarse = None, -1.0
    stop_early = False
    # matchTemplate releases the GIL: big grids (rotation) run on all cores, in small batches so
    # progress, early exit and Stop stay responsive
    workers = min(8, os.cpu_count() or 1) if len(combos) > 24 else 1
    pool = _pool(workers) if workers > 1 else None
    i = 0
    while i < len(combos) and not stop_early:
        if stop_event is not None and stop_event.is_set():
            break
        batch = combos[i:i + max(1, workers * 2)]
        results = list(pool.map(coarse, batch)) if pool else [coarse(c) for c in batch]
        for (s, a), peaks in zip(batch, results):
            i += 1
            for conf, x, y, vw, vh, _, _ in peaks:
                raw.append((conf, x, y, vw, vh, s, a))
                if conf > live_coarse + 0.005 and conf >= floor and not stop_early:
                    live_coarse = conf
                    refined.add((x, y, vw, vh, s, a))
                    cand = refine(x, y, vw, vh, s, a)
                    if cand and (live_best is None or cand.confidence > live_best.confidence):
                        live_best = cand
                    if not exhaustive and cand and cand.confidence >= max(threshold, 0.97) and cand.color_ok:
                        stop_early = True
            if progress:
                label = f"{s:.2f}x" + (f" · {a:+.0f}°" if len(angles) > 1 else "")
                progress(i, len(combos), label, live_best)
            if stop_early:
                break

    if stop_early and live_best is not None:
        return [live_best]                  # an excellent, colour-checked match: the others can't beat it
    raw.sort(key=lambda r: -r[0])
    picked = []
    for r in raw:
        if r[0] < floor:
            break                           # sorted: the rest are lower still
        rect = (r[1] / f, r[2] / f, r[3] / f, r[4] / f)
        if not any(_same_place(rect, (q[1] / f, q[2] / f, q[3] / f, q[4] / f)) for q in picked):
            picked.append(r)
        if len(picked) >= max(k, 4):
            break
    cands = [live_best] if live_best else []
    for r in picked:
        if tuple(r[1:]) in refined:
            continue
        c = refine(*r[1:])
        if c:
            cands.append(c)
    return _rank(cands, k)


def _sane_quad(H, ref_corners, tw, th, s) -> bool:
    """A perspective fit is believable if it stays a convex quad close to the similarity fit
    with no side squashed or stretched beyond ~2x."""
    q = cv2.perspectiveTransform(np.float32([[0, 0], [tw, 0], [tw, th], [0, th]])[None], H)[0]
    if not np.all(np.isfinite(q)) or not cv2.isContourConvex(q.astype(np.float32)):
        return False
    sides = np.linalg.norm(np.roll(q, -1, axis=0) - q, axis=1) / (np.array([tw, th, tw, th]) * s)
    if not np.all((sides > 0.5) & (sides < 2.0)):
        return False
    return float(np.abs(q - ref_corners).max()) <= 0.35 * max(tw, th) * s


_sift = None


def _feature_search(hay, origin, tpl, mask, p, k=2, stop_event=None, progress=None):
    """SIFT keypoints + RANSAC (similarity, or full perspective), then the same strict verification."""
    global _sift
    if _sift is None:
        _sift = cv2.SIFT_create(nfeatures=6000) if hasattr(cv2, "SIFT_create") else cv2.ORB_create(6000)
    det = _sift
    th, tw = tpl.shape[:2]
    up = float(min(4.0, max(1.0, 96.0 / max(1, min(th, tw)))))   # small icons: upsample for keypoints
    tpl_u = cv2.resize(_gray(tpl), None, fx=up, fy=up, interpolation=cv2.INTER_CUBIC) if up > 1 else _gray(tpl)
    m_u = None
    if mask is not None:
        m_u = cv2.resize(mask, (tpl_u.shape[1], tpl_u.shape[0]), interpolation=cv2.INTER_NEAREST)
        m_u = cv2.erode(m_u, np.ones((3, 3), np.uint8))
    kp_t, des_t = det.detectAndCompute(tpl_u, m_u)
    if des_t is None or len(kp_t) < 6:
        raise VisionError("This image has too little detail for Features mode - use Template mode "
                          "(with a rotation range) instead")
    if progress:
        progress(1, 3, "keypoints", None)
    kp_h, des_h = det.detectAndCompute(_gray(hay), None)
    if des_h is None or len(kp_h) < 6:
        return []
    norm = cv2.NORM_L2 if des_t.dtype == np.float32 else cv2.NORM_HAMMING
    knn = cv2.BFMatcher(norm).knnMatch(des_t, des_h, k=2)
    good = [m[0] for m in knn if len(m) == 2 and m[0].distance < 0.78 * m[1].distance]
    if progress:
        progress(2, 3, f"{len(good)} matches", None)
    src_all = np.float32([kp_t[m.queryIdx].pt for m in good]) / up
    dst_all = np.float32([kp_h[m.trainIdx].pt for m in good])
    smin, smax = float(p.get("scale_min", 1)), float(p.get("scale_max", 1))
    rot = float(p.get("rotation", 180) or 0)
    persp = bool(p.get("perspective"))
    rect = np.float32([[0, 0], [tw, 0], [tw, th], [0, th]])[None]
    cands = []
    alive = np.ones(len(good), bool)
    for _ in range(max(1, k) + 2):
        if stop_event is not None and stop_event.is_set():
            break
        idx = np.nonzero(alive)[0]
        if len(idx) < 4:
            break
        src, dst = src_all[idx], dst_all[idx]
        # 1) robust similarity (scale + rotation + position): few points are enough and it can't go wild
        A, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=4.0,
                                             maxIters=4000)
        if A is None or inl is None or int(inl.sum()) < 4:
            break
        inl = inl.ravel().astype(bool)
        H = np.vstack([A, [0, 0, 1]])
        s = float(np.sqrt(abs(np.linalg.det(H[:2, :2]))))
        a = float(np.degrees(np.arctan2(-H[1, 0], H[0, 0])))   # same sign convention as template mode
        corners = cv2.perspectiveTransform(rect, H)[0]
        sane = smin * 0.85 <= s <= smax * 1.15 and (rot >= 180 or abs(a) <= rot + 5)
        if sane:
            if persp:
                # 2) perspective: let ECC bend the similarity into a homography, within reason
                # the bent fit must still agree with at least as many keypoint matches as the
                # similarity did - otherwise ECC is just warping a look-alike into shape
                n_sim = int(inl.sum())
                starts = [H]
                if n_sim >= 6:
                    Hh, _ = cv2.findHomography(src[inl], dst[inl], 0)
                    if Hh is not None:
                        starts.append(Hh)
                for H0 in starts:
                    H2 = polish(hay, H0, tpl, mask, perspective=True)
                    if H2 is H or not _sane_quad(H2, corners, tw, th, s):
                        continue
                    err = np.linalg.norm(cv2.perspectiveTransform(src[None], H2)[0] - dst, axis=1)
                    if int((err < 5.0).sum()) >= n_sim:
                        H = H2
                        break
            cands.append(_candidate_from_H(hay, H, tpl, mask, p, origin, s, a))
        # remove these matches (and every match landing inside that area) and look for another instance
        poly = corners.reshape(-1, 1, 2).astype(np.float32)
        for j, gi in enumerate(idx):
            if inl[j] or cv2.pointPolygonTest(poly, (float(dst_all[gi][0]), float(dst_all[gi][1])), False) >= 0:
                alive[gi] = False
    if progress:
        progress(3, 3, "verified", cands[0] if cands else None)
    return _rank(cands, k)


def search(hay, origin, tpl, mask, p, fast=True, stop_event=None, progress=None, k=4, exhaustive=False,
           prune=True):
    """Ranked, verified candidates for an image step (best first, distinct locations)."""
    if p.get("match_mode", "template") == "features":
        return _feature_search(hay, origin, tpl, mask, p, k=k, stop_event=stop_event, progress=progress)
    return _template_search(hay, origin, tpl, mask, p, fast, stop_event, progress, k, exhaustive, prune)


def find_image(assets_dir: str, p: dict, screenshot=None, fast=True, stop_event=None, prune=True) -> MatchResult:
    """High level image search for IF IMAGE / FIND IMAGE step params: the image, then its extra looks
    (alt_templates, e.g. learned by training) on the same screenshot until one is found."""
    alts = [a for a in (p.get("alt_templates") or []) if a]
    if not alts:
        return _find_one_image(assets_dir, p, screenshot, fast, stop_event, prune)
    if screenshot is None:
        screenshot = grab(resolve_region(p))
    res = _find_one_image(assets_dir, p, screenshot, fast, stop_event, prune)
    if res.found:
        return res
    best = res
    for k, alt in enumerate(alts, 2):
        if stop_event is not None and stop_event.is_set():
            break
        q = dict(p, template=alt, alt_templates=[])
        try:
            r = _find_one_image(assets_dir, q, screenshot, fast, stop_event, prune)
        except VisionError:
            continue                       # a missing extra-look file must not break the step
        if r.found:
            r.note = (r.note + "  " if r.note else "") + f"(extra look #{k - 1}: {alt})"
            r.elapsed_ms += best.elapsed_ms
            return r
        if r.confidence > best.confidence:
            best = r
    return best


def _find_one_image(assets_dir: str, p: dict, screenshot=None, fast=True, stop_event=None,
                    prune=True) -> MatchResult:
    t0 = time.perf_counter()
    tpl_name = p.get("template", "")
    if not tpl_name:
        raise VisionError("No template image set")
    tpl, mask = template_cache.load(assets_dir, tpl_name)
    rx, ry, rw, rh = resolve_region(p)
    hay = screenshot if screenshot is not None else grab((rx, ry, rw, rh))
    threshold = tolerance_to_threshold(p.get("tolerance", 20))
    cands = search(hay, (rx, ry), tpl, mask, p, fast=fast, stop_event=stop_event, k=2, prune=prune)
    res = MatchResult(threshold=threshold, shape=p.get("shape", "rect"), mode=p.get("match_mode", "template"))
    if cands:
        c = cands[0]
        res.x, res.y, res.w, res.h = c.x, c.y, c.w, c.h
        res.confidence, res.scale, res.angle = c.confidence, c.scale, c.angle
        res.overall, res.detail, res.center = c.overall, c.detail, (c.cx, c.cy)
        res.found = c.confidence >= threshold and c.color_ok
        res.color_ok = c.color_ok
        if c.confidence >= threshold and not c.color_ok:
            res.note = "(colour check failed)"
        elif c.detail is not None and c.overall >= threshold > c.confidence:
            res.note = "(overall shape matches but details differ - look-alike rejected)"
    res.elapsed_ms = (time.perf_counter() - t0) * 1000
    return res


# --------------------------------------------------------------------------- #
#  Auto-find: scan everything, rank candidates, suggest a tolerance
# --------------------------------------------------------------------------- #
@dataclass
class AutoFindReport:
    candidates: list            # best first, distinct locations
    best: Candidate | None
    runner_up: Candidate | None
    suggested_tolerance: int | None
    verdict: str                # "great" | "ok" | "ambiguous" | "weak" | "none"
    message: str
    elapsed_ms: float = 0.0


def suggest_tolerance(best: float, runner: float) -> tuple[int, str, str]:
    """Pick a threshold between the true hit and the best false hit, with a safety margin
    for lighting / animation changes. Returns (tolerance %, verdict, explanation)."""
    gap = best - runner
    if best < 0.6:
        tol = int(np.ceil((1 - best + 0.02) * 100))
        return (min(95, tol), "weak",
                f"Best spot only scores {best * 100:.0f}%. The image is probably not on screen, or the scale "
                "range / rotation / mask doesn't fit. Try a wider range, a different mask, or re-capture it.")
    thr = runner + gap * 0.6
    thr = min(thr, best - 0.02)           # always accept the real target
    thr = max(thr, 0.5)
    tol = int(np.floor((1 - thr) * 100))
    tol = max(tol, int(np.ceil((1 - best + 0.01) * 100)), 1)
    if gap < 0.08:
        return (tol, "ambiguous",
                f"Another spot scores {runner * 100:.0f}% – almost as high as the target "
                f"({best * 100:.0f}%). Use a smaller search region, a mask, or a more distinctive capture, "
                "otherwise the macro may click the wrong thing.")
    if gap < 0.2:
        return (tol, "ok", f"Clear winner ({best * 100:.0f}%) but the next-best spot reaches "
                           f"{runner * 100:.0f}%. Suggested tolerance keeps a margin on both sides.")
    return (tol, "great", f"Strong, unique match: {best * 100:.0f}% vs {runner * 100:.0f}% for the next-best "
                          "spot. Safe to use a generous tolerance.")


def auto_find(hay: np.ndarray, origin: tuple[int, int], tpl: np.ndarray, mask, p: dict,
              progress=None, stop_event=None, k: int = 6) -> AutoFindReport:
    """
    Scan the step's whole scale/rotation range (or run feature matching), keep the strongest
    DISTINCT locations, verify each one, and suggest a tolerance.

    progress(done, total, label, best_candidate_or_None) is called after every scale/angle; the
    best candidate is verified each time it improves, so its confidence "climbs" during the scan.
    """
    t0 = time.perf_counter()
    final = search(hay, origin, tpl, mask, p, fast=True, stop_event=stop_event, progress=progress, k=k,
                   exhaustive=True)
    best = final[0] if final else None
    runner = final[1] if len(final) > 1 else None
    if best is None:
        rep = AutoFindReport([], None, None, None, "none", "Nothing matched - the template is larger than the "
                             "search region, or (Features mode) no consistent keypoints were found.")
    else:
        tol, verdict, msg = suggest_tolerance(best.confidence, runner.confidence if runner else 0.0)
        if not best.color_ok:
            msg += " (Its average colour differs – strict colour check would reject it.)"
        if best.detail is not None and best.overall >= 0.5 and best.overall - best.confidence > 0.05:
            msg += (f" Overall it scores {best.overall * 100:.0f}%, but some details differ, which "
                    "lowers its confidence.")
        rep = AutoFindReport(final, best, runner, tol, verdict, msg)
    rep.elapsed_ms = (time.perf_counter() - t0) * 1000
    return rep


# --------------------------------------------------------------------------- #
#  OCR (optional)
# --------------------------------------------------------------------------- #
_easyocr_reader = None


def find_tesseract_exe(tesseract_cmd: str = "") -> str:
    """Path of the Tesseract program: the configured one, the usual install folders, or PATH ("" if none)."""
    import shutil
    if tesseract_cmd and os.path.exists(tesseract_cmd):
        return tesseract_cmd
    cands = []
    if sys.platform == "win32":
        for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            if os.environ.get(env):
                cands.append(os.path.join(os.environ[env], "Tesseract-OCR", "tesseract.exe"))
        if os.environ.get("LOCALAPPDATA"):
            cands.append(os.path.join(os.environ["LOCALAPPDATA"], "Programs", "Tesseract-OCR", "tesseract.exe"))
        cands += [r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                  r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"]
    for c in cands:
        if os.path.exists(c):
            return c
    return shutil.which("tesseract") or ""


def tesseract_status(tesseract_cmd: str = "") -> tuple:
    """(ready, message) for the Settings dialog."""
    try:
        import pytesseract  # noqa: F401
    except Exception:
        return False, "pytesseract is not installed"
    exe = find_tesseract_exe(tesseract_cmd)
    if not exe:
        if tesseract_cmd:
            return False, f"Tesseract not found at {tesseract_cmd}"
        return False, "Tesseract OCR is not installed"
    try:
        import subprocess
        flags = 0x08000000 if sys.platform == "win32" else 0      # CREATE_NO_WINDOW
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10,
                             creationflags=flags)
        ver = (out.stdout or out.stderr).split("\n", 1)[0].strip()
    except Exception as e:
        return False, f"Tesseract at {exe} does not run ({e})"
    return True, f"{ver or 'Tesseract'}  ({exe})"


def _tesseract(tesseract_cmd: str = ""):
    import pytesseract
    cmd = find_tesseract_exe(tesseract_cmd) or tesseract_cmd
    if cmd:
        pytesseract.pytesseract.tesseract_cmd = cmd
    return pytesseract


def _easyocr():
    global _easyocr_reader
    import easyocr
    if _easyocr_reader is None:
        _easyocr_reader = easyocr.Reader(["en"], gpu=False, verbose=False)
    return _easyocr_reader


def ocr_region(rect, engine: str = "auto", tesseract_cmd: str = "") -> str:
    """All text in a screen rectangle as one string (used for $ocr_text)."""
    words = ocr_words(grab(rect), engine, tesseract_cmd)
    lines: dict = {}
    for w in words:
        lines.setdefault(w.line, []).append(w)
    return "\n".join(" ".join(x.text for x in sorted(ws, key=lambda w: w.x)) for _, ws in sorted(lines.items()))


@dataclass
class OcrWord:
    text: str
    conf: float          # 0..1
    x: int               # box in the image that was read (original pixels)
    y: int
    w: int
    h: int
    line: tuple          # words with the same key are on one line


def _ocr_variants(img):
    """Pre-processed versions to try, cheapest / most likely first. Game text is often light on a busy
    background with an outline, so an inverted and a thresholded copy help; small text gets upscaled."""
    g = _gray(img)
    out = [("gray", g, 1.0), ("inverted", 255 - g, 1.0)]
    if g.shape[0] * g.shape[1] <= 2_600_000:
        out.append(("gray 2x", cv2.resize(g, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC), 2.0))
    _, otsu = cv2.threshold(cv2.GaussianBlur(g, (3, 3), 0), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if otsu.mean() < 127:          # tesseract prefers dark text on a light page
        otsu = 255 - otsu
    out.append(("threshold", otsu, 1.0))
    return out


def ocr_words(img, engine: str = "auto", tesseract_cmd: str = "", variant=None) -> list:
    """Words with boxes. `variant` is (name, image, factor) from _ocr_variants (default: plain gray)."""
    name, im, fac = variant or ("gray", _gray(img), 1.0)
    errors = []
    if engine in ("auto", "tesseract"):
        try:
            pt = _tesseract(tesseract_cmd)
            d = pt.image_to_data(im, config="--psm 11", output_type=pt.Output.DICT)
            out = []
            for i, t in enumerate(d["text"]):
                t = (t or "").strip()
                if not t:
                    continue
                out.append(OcrWord(t, max(0.0, float(d["conf"][i])) / 100.0,
                                   int(d["left"][i] / fac), int(d["top"][i] / fac),
                                   max(1, int(d["width"][i] / fac)), max(1, int(d["height"][i] / fac)),
                                   (d["block_num"][i], d["par_num"][i], d["line_num"][i])))
            return out
        except Exception as e:  # ImportError / TesseractNotFoundError
            errors.append(f"tesseract: {e}")
    if engine in ("auto", "easyocr"):
        try:
            reader = _easyocr()
            rgb = cv2.cvtColor(im, cv2.COLOR_GRAY2RGB) if im.ndim == 2 else cv2.cvtColor(im, cv2.COLOR_BGR2RGB)
            out = []
            for n, (box, text, conf) in enumerate(reader.readtext(rgb)):
                xs, ys = [pt[0] for pt in box], [pt[1] for pt in box]
                x0, y0, x1, y1 = min(xs) / fac, min(ys) / fac, max(xs) / fac, max(ys) / fac
                parts = text.split()
                total = max(1, sum(len(p) for p in parts) + len(parts) - 1)
                cx = x0
                for part in parts:     # easyocr gives phrases: split the box by character count
                    pw = (x1 - x0) * len(part) / total
                    out.append(OcrWord(part, float(conf), int(cx), int(y0), max(1, int(pw)), max(1, int(y1 - y0)),
                                       (n,)))
                    cx += pw + (x1 - x0) / total
            return out
        except Exception as e:
            errors.append(f"easyocr: {e}")
    raise VisionError("No OCR engine available. Install Tesseract + `pip install pytesseract` "
                      "or `pip install easyocr`. (" + "; ".join(errors) + ")")


# --------------------------------------------------------------------------- #
#  Reading a value (number / text) from a small screen area
# --------------------------------------------------------------------------- #
def _digit_variants(img):
    """Binary versions of a small number for OCR: upscaled, thresholded per colour channel, dark on white.
    Game numbers are usually a coloured fill with a dark outline on a busy background, so several colour
    channels are tried and the readings vote."""
    h = img.shape[0]
    f = max(2.0, 90.0 / max(1, h))
    big = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    b, g, r = cv2.split(big)
    gray = cv2.cvtColor(big, cv2.COLOR_BGR2GRAY)
    rg = np.minimum(r, g)
    chans = [("green", g), ("gray", gray), ("min", np.minimum(rg, b)), ("warm", cv2.subtract(rg, b)),
             ("value", np.maximum(np.maximum(r, g), b)), ("blue", b), ("cool", cv2.subtract(b, rg))]
    for name, ch in chans:
        _, th = cv2.threshold(cv2.GaussianBlur(ch, (5, 5), 0), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        border = np.concatenate([th[0], th[-1], th[:, 0], th[:, -1]])
        if border.mean() < 127:          # the class touching the border is the background -> make it white
            th = 255 - th
        yield name, cv2.copyMakeBorder(th, 14, 14, 14, 14, cv2.BORDER_CONSTANT, value=255)


@dataclass
class ReadResult:
    ok: bool
    value: object = None          # int for numbers, str for text
    raw: str = ""
    votes: dict | None = None
    elapsed_ms: float = 0.0
    note: str = ""

    def summary(self) -> str:
        if self.ok:
            v = f"{self.value}" if isinstance(self.value, int) else f"\"{self.value}\""
            agree = f"  ({max(self.votes.values())}/{sum(self.votes.values())} readings agree)" if self.votes else ""
            return f"read {v}{agree}  [{self.elapsed_ms:.0f} ms]"
        return f"could not read it{(' - ' + self.note) if self.note else ''}  [{self.elapsed_ms:.0f} ms]"


def read_number(img, engine: str = "auto", tesseract_cmd: str = "", min_votes: int = 2) -> ReadResult:
    """Digits in a small image (e.g. an HP number). Several pre-processed copies are read and must agree:
    a wrong number is worse than none, so an unclear reading returns ok=False instead of a guess."""
    import collections
    t0 = time.perf_counter()
    votes: collections.Counter = collections.Counter()
    seen = []
    errors = []
    use_tess = engine in ("auto", "tesseract")
    pt = None
    if use_tess:
        try:
            pt = _tesseract(tesseract_cmd)
            pt.get_tesseract_version()
        except Exception as e:  # noqa: BLE001
            errors.append(f"tesseract: {e}")
            pt = None
    variants = list(_digit_variants(img))
    for k, (name, im) in enumerate(variants):
        txt = ""
        if pt is not None:
            cfg = "--psm 7 -c tessedit_char_whitelist=0123456789"
            txt = pt.image_to_string(im, config=cfg).strip()
            if not txt:
                txt = pt.image_to_string(im, config=cfg.replace("--psm 7", "--psm 8")).strip()
        elif engine in ("auto", "easyocr"):
            try:
                txt = " ".join(t for _, t, _ in _easyocr().readtext(cv2.cvtColor(im, cv2.COLOR_GRAY2RGB),
                                                                    allowlist="0123456789"))
            except Exception as e:  # noqa: BLE001
                errors.append(f"easyocr: {e}")
                break
        digits = "".join(c for c in txt if c.isdigit())
        seen.append((name, digits))
        if digits:
            votes[digits] += 1
        # early stop: the first three readings all agree
        if k == 2 and len(votes) == 1 and next(iter(votes.values())) == 3:
            break
    ms = (time.perf_counter() - t0) * 1000
    if not seen and errors:
        raise VisionError("No OCR engine available. Install Tesseract + `pip install pytesseract`. ("
                          + "; ".join(errors) + ")")
    raw = " / ".join(f"{n}:{d or '-'}" for n, d in seen)
    if not votes:
        return ReadResult(False, None, raw, {}, ms, "no digits found")
    ranked = sorted(votes.items(), key=lambda kv: (-kv[1], -len(kv[0])))
    best, n = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    if n < min_votes or n <= second:
        return ReadResult(False, None, raw, dict(votes), ms,
                          "readings disagree: " + ", ".join(f"{k}×{v}" for k, v in ranked[:4]))
    return ReadResult(True, int(best), raw, dict(votes), ms)


def read_text_value(img, engine: str = "auto", tesseract_cmd: str = "") -> ReadResult:
    t0 = time.perf_counter()
    words = []
    for v in _ocr_variants(img)[:3]:
        words = ocr_words(img, engine, tesseract_cmd, v)
        if words:
            break
    lines: dict = {}
    for w in words:
        lines.setdefault(w.line, []).append(w)
    text = " ".join(" ".join(x.text for x in sorted(ws, key=lambda w: w.x)) for _, ws in sorted(lines.items()))
    ms = (time.perf_counter() - t0) * 1000
    return ReadResult(bool(text), text, text, None, ms, "" if text else "no text found")


def read_value(p: dict, engine: str = "auto", tesseract_cmd: str = "", screenshot=None) -> ReadResult:
    """READ NUMBER / READ TEXT: OCR the step's region."""
    r = resolve_region(p)
    img = _mask_own(screenshot if screenshot is not None else grab(r), r[0], r[1])
    if img.size == 0:
        raise VisionError("The area to read is empty")
    if p.get("numbers", True):
        return read_number(img, engine, tesseract_cmd)
    return read_text_value(img, engine, tesseract_cmd)


_LOOKALIKE = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "!": "l", "5": "s", "8": "b"})
_EDGE_PUNCT = "\"'`.,:;!?()[]{}<>«»“”‘’*_-–—~"


def _norm_token(t: str, case: bool, lookalikes: bool) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKC", t).strip(_EDGE_PUNCT + " ")
    if not case or lookalikes:
        t = t.lower()
    if lookalikes:
        t = t.translate(_LOOKALIKE)
    return t


def _similarity(a: str, b: str) -> float:
    """1 - edit distance / longer length."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return 1.0 - prev[-1] / max(len(a), len(b))


@dataclass
class TextHit:
    text: str            # what was read
    similarity: float    # 0..1 against the wanted text
    conf: float          # OCR confidence 0..1
    x: int
    y: int
    w: int
    h: int


def match_text(words: list, wanted: str, case=False, whole_word=True, similarity=1.0, lookalikes=False):
    """Find `wanted` (one or more words) in OCR words. Returns (hits, near_misses), each in reading order.
    Whole-word matching means 'LOGAN' never matches inside 'SLOGAN' or 'LOGANS'; with similarity 100%
    a different word in the same font ('LOGIN', 'HOGAN') never matches either."""
    target = [_norm_token(t, case, lookalikes) for t in str(wanted).split()]
    target = [t for t in target if t]
    if not target:
        return [], []
    tgt = "".join(target)
    lines: dict = {}
    for w in words:
        lines.setdefault(w.line, []).append(w)
    hits, near = [], []
    for key in sorted(lines, key=lambda k: min(w.y for w in lines[k])):
        ws = sorted(lines[key], key=lambda w: w.x)
        toks = [_norm_token(w.text, case, lookalikes) for w in ws]
        for i in range(len(ws)):
            for j in range(i, min(len(ws), i + len(target) + 2)):
                span = ws[i:j + 1]
                comp = "".join(toks[i:j + 1])
                if not comp:
                    continue
                raw = " ".join(w.text for w in span)
                x0, y0 = min(w.x for w in span), min(w.y for w in span)
                x1, y1 = max(w.x + w.w for w in span), max(w.y + w.h for w in span)
                conf = float(np.mean([w.conf for w in span]))
                if whole_word:
                    sim = _similarity(comp, tgt)
                    box = (x0, y0, x1 - x0, y1 - y0)
                else:
                    pos = comp.find(tgt)
                    if pos >= 0 and i == j:     # inside one word: narrow the box to those characters
                        cw = (x1 - x0) / max(1, len(comp))
                        box = (int(x0 + pos * cw), y0, max(1, int(len(tgt) * cw)), y1 - y0)
                        sim = 1.0
                    elif pos >= 0:
                        box, sim = (x0, y0, x1 - x0, y1 - y0), 1.0
                    else:
                        box, sim = (x0, y0, x1 - x0, y1 - y0), _similarity(comp, tgt)
                hit = TextHit(raw, sim, conf, *box)
                if sim >= similarity - 1e-9:
                    hits.append(hit)
                elif sim >= 0.5 and j == i + len(target) - 1:
                    near.append(hit)
    # one hit per place (a 2-word span and its 1-word part can both match when similarity < 100%)
    out = []
    for h in sorted(hits, key=lambda h: (-h.similarity, -h.conf)):
        if not any(_same_place((h.x, h.y, h.w, h.h), (o.x, o.y, o.w, o.h)) for o in out):
            out.append(h)
    out.sort(key=lambda h: (round(h.y / max(8, h.h)), h.x))       # reading order
    near = [n for n in near if not any(_same_place((n.x, n.y, n.w, n.h), (o.x, o.y, o.w, o.h)) for o in out)]
    near.sort(key=lambda h: -h.similarity)
    return out, near


# --------------------------------------------------------------------------- #
#  Our own on-screen labels (match highlights) must never be read as screen text
# --------------------------------------------------------------------------- #
# A highlight's label says what was found ("Pass"). Windows is asked to keep our overlays out of screenshots, but
# that doesn't work on every PC, and a search right after a match could then read - and click - the label. So
# every highlight registers where its label is; text searches skip words there and READ blanks that spot.
_own_lock = threading.Lock()
_own_zones: dict = {}              # id -> (x, y, w, h, until)  physical px; until = perf_counter time or None
_own_next = [0]


def set_own_zone(zid, rect, seconds=None) -> int:
    """Register / move the label area of one of our overlays (zid None = new). seconds None = until removed."""
    with _own_lock:
        if zid is None:
            _own_next[0] += 1
            zid = _own_next[0]
        x, y, w, h = (int(v) for v in rect)
        _own_zones[zid] = (x, y, w, h, None if seconds is None else time.perf_counter() + float(seconds))
        return zid


def remove_own_zone(zid):
    with _own_lock:
        _own_zones.pop(zid, None)


def own_zones() -> list[tuple]:
    now = time.perf_counter()
    with _own_lock:
        for k in [k for k, z in _own_zones.items() if z[4] is not None and z[4] < now]:
            del _own_zones[k]
        return [z[:4] for z in _own_zones.values()]


def _drop_own(words, rx, ry):
    """Words whose centre is on one of our own labels (screen coords = word + region origin) are left out."""
    zones = own_zones()
    if not zones:
        return words
    out = []
    for w in words:
        cx, cy = rx + w.x + w.w / 2, ry + w.y + w.h / 2
        if not any(zx <= cx <= zx + zw and zy <= cy <= zy + zh for zx, zy, zw, zh in zones):
            out.append(w)
    return out


def _mask_own(img, rx, ry):
    """Blank our own labels out of a screenshot of the area at (rx, ry)."""
    zones = own_zones()
    if not zones or img is None or img.size == 0:
        return img
    h, w = img.shape[:2]
    out = None
    for zx, zy, zw, zh in zones:
        x0, y0 = max(0, zx - rx), max(0, zy - ry)
        x1, y1 = min(w, zx - rx + zw), min(h, zy - ry + zh)
        if x1 > x0 and y1 > y0:
            if out is None:
                out = img.copy()
                fill = np.median(img.reshape(-1, img.shape[2] if img.ndim == 3 else 1), axis=0).astype(img.dtype)
            out[y0:y1, x0:x1] = fill
    return img if out is None else out


def find_text(p: dict, engine: str = "auto", tesseract_cmd: str = "", screenshot=None,
              stop_event=None) -> MatchResult:
    """Locate text on screen (FIND TEXT / IF TEXT). Returns a MatchResult whose box is the text, so
    'click it' and CLICK MATCH work exactly like for images. mode='text', note lists look-alike
    words that were seen but NOT accepted."""
    t0 = time.perf_counter()
    wanted = str(p.get("text", "")).strip()
    if not wanted:
        raise VisionError("No text to look for")
    rx, ry, rw, rh = resolve_region(p)
    img = screenshot if screenshot is not None else grab((rx, ry, rw, rh))
    sim = max(0.5, min(1.0, float(p.get("similarity", 100)) / 100.0))
    opts = dict(case=bool(p.get("case")), whole_word=bool(p.get("whole_word", True)), similarity=sim,
                lookalikes=bool(p.get("lookalikes", False)))
    hits, near_all, read_text = [], [], []
    alt_used = None
    for variant in _ocr_variants(img):
        if stop_event is not None and stop_event.is_set():
            break
        words = _drop_own(ocr_words(img, engine, tesseract_cmd, variant), rx, ry)
        if not read_text:
            read_text = [w.text for w in words]
        min_conf = float(p.get("min_conf", 0) or 0) / 100.0
        usable = [w for w in words if w.conf >= min_conf]
        for k, want in enumerate([wanted] + [a for a in (p.get("alt_texts") or []) if str(a).strip()]):
            hits, near = match_text(usable, want, **opts)
            if k == 0:
                for n in near:
                    if not any(n.text == m.text for m in near_all):
                        near_all.append(n)
            if hits:
                if k:
                    near_all = []
                    alt_used = want
                break
        if hits:
            break
    res = MatchResult(threshold=sim, mode="text", shape="rect")
    res.ocr_text = " ".join(read_text)
    idx = max(1, int(p.get("occurrence", 1) or 1))
    notes = []
    if hits and idx <= len(hits):
        h = hits[idx - 1]
        res.found = True
        res.x, res.y, res.w, res.h = h.x + rx, h.y + ry, h.w, h.h
        res.confidence = h.similarity
        res.overall = h.conf
        res.matched = h.text
        if len(hits) > 1:
            notes.append(f"{len(hits)} places read as {wanted!r} – using #{idx} (top-left first)")
    elif hits:
        notes.append(f"only {len(hits)} match(es), occurrence #{idx} asked")
    res.near = [TextHit(n.text, n.similarity, n.conf, n.x + rx, n.y + ry, n.w, n.h) for n in near_all[:6]]
    if near_all:
        shown = ", ".join(f"{n.text!r} {n.similarity * 100:.0f}%" for n in near_all[:4])
        notes.append(f"ignored similar text: {shown}")
    if hits and alt_used is not None:
        notes.append(f"matched the extra spelling {alt_used!r}")
    res.note = "; ".join(notes)
    res.elapsed_ms = (time.perf_counter() - t0) * 1000
    return res


# --------------------------------------------------------------------------- #
#  READ ARROW: which way does the coloured arrow in this area point?
# --------------------------------------------------------------------------- #
ARROW_COLORS = ("yellow", "red", "green", "blue", "white")
ARROW_WORDS = ("left", "right", "up", "down")


def color_strength(img: np.ndarray, color: str) -> np.ndarray:
    """How strongly each pixel is the named colour (0 or less = not at all). Brightness-tolerant: a faded or
    darker arrow just scores lower, a different colour scores nothing."""
    b, g, r = (img[..., i].astype(np.int16) for i in range(3))
    if color == "red":
        return r - np.maximum(g, b) - np.abs(g - b) // 2
    if color == "green":
        return g - np.maximum(r, b) - np.abs(r - b) // 2
    if color == "blue":
        return b - np.maximum(r, g) - np.abs(r - g) // 2
    if color == "white":
        mx, mn = np.maximum(np.maximum(r, g), b), np.minimum(np.minimum(r, g), b)
        return mn - 2 * (mx - mn) - 60
    return np.minimum(r, g) - b - np.abs(r - g)            # yellow: red and green high and equal, blue low


@dataclass
class ArrowResult:
    found: bool
    direction: str = ""         # left / right / up / down ("" = none)
    strength: float = 0.0       # colour strength of the strongest pixels in the area
    clarity: float = 0.0        # how clearly one end is the tip (0..1)
    box: tuple | None = None    # the arrow's bounding box, screen coordinates
    elapsed_ms: float = 0.0
    note: str = ""

    def summary(self) -> str:
        if self.found:
            return f"arrow points {self.direction.upper()}  (colour {self.strength:.0f}, clear {self.clarity:.0%})  " \
                   f"[{self.elapsed_ms:.0f} ms]"
        return f"no arrow - {self.note}  [{self.elapsed_ms:.0f} ms]"


def read_arrow(p: dict, screenshot=None) -> ArrowResult:
    """Find the strongest blob of the colour in the region and tell which way it points: its long side gives
    left/right or up/down, and the narrow end (the tip) - not the flared tail - gives the way. Size-independent,
    needs no captured image, and other colours (e.g. green echo arrows when looking for yellow) never count."""
    t0 = time.perf_counter()
    rx, ry, rw, rh = resolve_region(p)
    img = screenshot if screenshot is not None else grab((rx, ry, rw, rh))
    res = ArrowResult(False)
    color = str(p.get("color", "yellow")).lower()
    min_strength = float(p.get("strength", 85))
    s = color_strength(img[..., :3], color)
    peak = float(np.percentile(s, 99.5)) if s.size else 0.0
    res.strength = max(0.0, peak)
    if peak < min_strength:
        res.note = f"nothing {color} enough (strongest {max(0.0, peak):.0f}, needs {min_strength:.0f})"
    else:
        m = (s > max(min_strength * 0.6, peak * 0.45)).astype(np.uint8)
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        n, lab, st, _ = cv2.connectedComponentsWithStats(m)
        best = None
        min_area = max(30, int(0.003 * img.shape[0] * img.shape[1]))
        for k in range(1, n):
            x, y, w, h, area = (int(v) for v in st[k])
            if area < min_area or area < 0.3 * w * h:       # specks, and hollow shapes like a ring around it
                continue
            if best is None or area > best[4]:
                best = (x, y, w, h, area, k)
        if best is None:
            res.note = f"{color} found, but no solid shape"
        else:
            x, y, w, h, area, k = best
            blob = lab[y:y + h, x:x + w] == k
            horiz = w >= h
            prof = (blob.sum(axis=0) if horiz else blob.sum(axis=1)).astype(np.float32)
            prof /= max(1.0, float(prof.max()))
            e = max(1, int(len(prof) * 0.12))
            a_end, b_end = float(prof[:e].mean()), float(prof[-e:].mean())
            res.clarity = abs(a_end - b_end)
            res.box = (rx + x, ry + y, w, h)
            if res.clarity < float(p.get("clarity", 8)) / 100.0:
                res.note = f"{color} shape found, but neither end is clearly a tip"
            else:
                first = a_end < b_end
                res.direction = ("left" if first else "right") if horiz else ("up" if first else "down")
                res.found = True
    res.elapsed_ms = (time.perf_counter() - t0) * 1000
    return res
