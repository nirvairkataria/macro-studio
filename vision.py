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
from dataclasses import dataclass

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
    x: int = 0          # top-left, physical desktop coordinates
    y: int = 0
    w: int = 0
    h: int = 0
    confidence: float = 0.0
    scale: float = 1.0
    elapsed_ms: float = 0.0
    shape: str = "rect"
    threshold: float = 0.8
    note: str = ""

    @property
    def cx(self) -> int:
        return int(self.x + self.w / 2)

    @property
    def cy(self) -> int:
        return int(self.y + self.h / 2)

    def summary(self) -> str:
        state = "FOUND" if self.found else "not found"
        s = (f"{state}: conf {self.confidence * 100:.1f}% (need {self.threshold * 100:.0f}%) "
             f"scale {self.scale:.2f}x")
        if self.found:
            s += f" at ({self.x}, {self.y}, {self.w}x{self.h})"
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


def _resize(img, w, h, nearest=False):
    if nearest:
        interp = cv2.INTER_NEAREST
    else:
        interp = cv2.INTER_AREA if w < img.shape[1] else cv2.INTER_LINEAR
    return cv2.resize(img, (max(1, int(w)), max(1, int(h))), interpolation=interp)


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


def _sweep(hay, tpl, mask, scales, method, f, stop_event, keep=3):
    """Match every scale on `hay` (already resized by f). Returns best `keep` (conf, loc, scale)."""
    Hc, Wc = hay.shape[:2]
    th, tw = tpl.shape[:2]
    found = []
    for s in scales:
        if stop_event is not None and stop_event.is_set():
            break
        tws, ths = int(round(tw * s * f)), int(round(th * s * f))
        if tws < 3 or ths < 3 or tws > Wc or ths > Hc:
            continue
        t2 = _resize(tpl, tws, ths) if (tws, ths) != (tw, th) else tpl
        m2 = None
        if mask is not None:
            m2 = _resize(mask, tws, ths, nearest=True) if (tws, ths) != (tw, th) else mask
            if not m2.any():
                continue
        conf, loc = _match(hay, t2, m2, method)
        found.append((conf, loc, s))
        if conf >= 0.995:
            break   # essentially perfect - stop sweeping
    found.sort(key=lambda r: -r[0])
    return found[:keep]


def match_template(hay: np.ndarray, tpl: np.ndarray, mask, scales: list[float], method="ccoeff",
                   grayscale=False, fast=True, threshold=0.8, stop_event=None):
    """
    Multi-scale (optionally masked) template match.
    Returns (confidence, (x, y), scale, (w, h)) in haystack pixel coordinates.

    fast=True: coarse pass in grayscale on a down-scaled screenshot (pyramid level
    chosen so the smallest template stays >= ~18 px), keep the 3 best candidates,
    then refine each one at full resolution / full colour in a small ROI.
    """
    def prep(img):
        return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img

    hay_m = prep(hay) if grayscale else hay
    tpl_m = prep(tpl) if grayscale else tpl
    H, W = hay_m.shape[:2]
    th, tw = tpl_m.shape[:2]
    if not fast or len(scales) == 1 and H * W < 400_000:
        best = _sweep(hay_m, tpl_m, mask, scales, method, 1.0, stop_event, keep=1)
        if not best:
            return (-1.0, (0, 0), 1.0, (tw, th))
        c, loc, s = best[0]
        return (c, loc, s, (int(round(tw * s)), int(round(th * s))))

    smallest = min(th, tw) * min(scales)
    f = float(min(1.0, max(0.25, 18.0 / max(smallest, 1e-6))))
    if H * W * f * f < 150_000:
        f = min(1.0, float(np.sqrt(150_000 / (H * W))))   # don't shrink tiny regions further
    hay_c = prep(hay)
    tpl_c = prep(tpl)
    if f < 1.0:
        hay_c = _resize(hay_c, W * f, H * f)
    cands = _sweep(hay_c, tpl_c, mask, scales, method, f, stop_event, keep=3)
    if not cands:
        return (-1.0, (0, 0), 1.0, (tw, th))

    step = abs(scales[1] - scales[0]) if len(scales) > 1 else 0.05
    step = step or 0.05
    lo, hi = min(scales) - 1e-6, max(scales) + 1e-6
    best = (-1.0, (0, 0), cands[0][2], (tw, th))
    for _c, loc, s0 in cands:
        x0, y0 = int(loc[0] / f), int(loc[1] / f)
        for s in sorted({s for s in (s0 - step / 2, s0, s0 + step / 2) if lo <= s <= hi}):
            tws, ths = int(round(tw * s)), int(round(th * s))
            margin = int(max(6, 2.5 / f + 0.08 * max(tws, ths)))
            rx0, ry0 = max(0, x0 - margin), max(0, y0 - margin)
            rx1, ry1 = min(W, x0 + tws + margin), min(H, y0 + ths + margin)
            roi = hay_m[ry0:ry1, rx0:rx1]
            if tws < 3 or ths < 3 or tws > roi.shape[1] or ths > roi.shape[0]:
                continue
            t2 = _resize(tpl_m, tws, ths) if (tws, ths) != (tw, th) else tpl_m
            m2 = _resize(mask, tws, ths, nearest=True) if mask is not None and (tws, ths) != (tw, th) else mask
            if m2 is not None and not m2.any():
                continue
            conf, l2 = _match(roi, t2, m2, method)
            if conf > best[0]:
                best = (conf, (l2[0] + rx0, l2[1] + ry0), s, (tws, ths))
        if best[0] >= 0.995:
            break
    return best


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


def find_image(assets_dir: str, p: dict, screenshot=None, fast=True, stop_event=None) -> MatchResult:
    """High level image search for IF IMAGE / FIND IMAGE step params."""
    t0 = time.perf_counter()
    tpl_name = p.get("template", "")
    if not tpl_name:
        raise VisionError("No template image set")
    tpl, mask = template_cache.load(assets_dir, tpl_name)
    rx, ry, rw, rh = resolve_region(p)
    hay = screenshot if screenshot is not None else grab((rx, ry, rw, rh))
    threshold = tolerance_to_threshold(p.get("tolerance", 20))
    scales = scale_list(p.get("scale_min", 1), p.get("scale_max", 1), p.get("scale_step", 0.05))
    conf, (x, y), scale, (w, h) = match_template(
        hay, tpl, mask, scales, p.get("method", "ccoeff"), bool(p.get("grayscale")), fast, threshold, stop_event)
    res = MatchResult(found=conf >= threshold, x=rx + int(x), y=ry + int(y), w=int(w), h=int(h),
                      confidence=max(0.0, conf), scale=scale, shape=p.get("shape", "rect"), threshold=threshold)
    if res.found and p.get("color_check") and w > 0 and h > 0:
        ok, diff, limit = color_check(hay, int(x), int(y), int(w), int(h), tpl, mask, p.get("tolerance", 20))
        if not ok:
            res.found = False
            res.note = f"(colour check failed: Δ{diff:.0f} > {limit:.0f})"
    res.elapsed_ms = (time.perf_counter() - t0) * 1000
    return res


# --------------------------------------------------------------------------- #
#  Auto-find: scan everything, rank candidates, suggest a tolerance
# --------------------------------------------------------------------------- #
@dataclass
class Candidate:
    x: int
    y: int
    w: int
    h: int
    confidence: float
    scale: float
    color_ok: bool = True

    @property
    def rect(self):
        return self.x, self.y, self.w, self.h


@dataclass
class AutoFindReport:
    candidates: list            # best first, distinct locations
    best: Candidate | None
    runner_up: Candidate | None
    suggested_tolerance: int | None
    verdict: str                # "great" | "ok" | "ambiguous" | "weak" | "none"
    message: str
    elapsed_ms: float = 0.0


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


def suggest_tolerance(best: float, runner: float) -> tuple[int, str, str]:
    """Pick a threshold between the true hit and the best false hit, with a safety margin
    for lighting / animation changes. Returns (tolerance %, verdict, explanation)."""
    gap = best - runner
    if best < 0.6:
        tol = int(np.ceil((1 - best + 0.02) * 100))
        return (min(95, tol), "weak",
                f"Best spot only scores {best * 100:.0f}%. The image is probably not on screen, or the scale "
                "range / mask doesn't fit. Try a wider scale range, a different mask, or re-capture it.")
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
    Scan every scale of the step's range, keeping the strongest DISTINCT locations, then
    re-score them exactly (full resolution, the step's method/colour mode).

    progress(done, total, scale, best_candidate_or_None) is called after every scale;
    best_candidate is re-scored exactly each time it improves, so its confidence "climbs"
    towards the final value as the sweep goes on.
    """
    t0 = time.perf_counter()
    ox, oy = origin
    method = p.get("method", "ccoeff")
    gray = bool(p.get("grayscale"))
    scales = sorted(scale_list(p.get("scale_min", 1), p.get("scale_max", 1), p.get("scale_step", 0.05)))
    step = abs(scales[1] - scales[0]) if len(scales) > 1 else 0.05

    def prep(img):
        return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img

    hay_m = prep(hay) if gray else hay
    tpl_m = prep(tpl) if gray else tpl
    H, W = hay.shape[:2]
    th, tw = tpl.shape[:2]
    smallest = min(th, tw) * min(scales)
    f = float(min(1.0, max(0.25, 18.0 / max(smallest, 1e-6))))
    if H * W * f * f < 150_000:
        f = min(1.0, float(np.sqrt(150_000 / max(1, H * W))))
    hay_c = prep(hay)
    tpl_c = prep(tpl)
    if f < 1.0:
        hay_c = _resize(hay_c, W * f, H * f)

    def refine(cx, cy, s0):
        """Exact score near a coarse hit (full-res ROI, scale +- half a step)."""
        best = None
        for s in sorted({s for s in (s0 - step / 2, s0, s0 + step / 2) if s > 0}):
            tws, ths = int(round(tw * s)), int(round(th * s))
            margin = int(max(6, 2.5 / f + 0.08 * max(tws, ths)))
            rx0, ry0 = max(0, cx - margin), max(0, cy - margin)
            rx1, ry1 = min(W, cx + tws + margin), min(H, cy + ths + margin)
            roi = hay_m[ry0:ry1, rx0:rx1]
            if tws < 3 or ths < 3 or tws > roi.shape[1] or ths > roi.shape[0]:
                continue
            t2 = _resize(tpl_m, tws, ths) if (tws, ths) != (tw, th) else tpl_m
            m2 = _resize(mask, tws, ths, nearest=True) if mask is not None and (tws, ths) != (tw, th) else mask
            if m2 is not None and not m2.any():
                continue
            conf, (lx, ly) = _match(roi, t2, m2, method)
            if best is None or conf > best[0]:
                best = (conf, lx + rx0, ly + ry0, tws, ths, s)
        if best is None:
            return None
        conf, x, y, w, h, s = best
        ok = True
        if p.get("color_check"):
            ok = color_check(hay, x, y, w, h, tpl, mask, p.get("tolerance", 20))[0]
        return Candidate(ox + x, oy + y, w, h, max(0.0, conf), round(s, 3), ok)

    raw = []                   # (coarse_conf, x_full, y_full, w_full, h_full, scale)
    live_best: Candidate | None = None
    live_coarse = -1.0
    for i, s in enumerate(scales):
        if stop_event is not None and stop_event.is_set():
            break
        tws, ths = int(round(tw * s * f)), int(round(th * s * f))
        if 3 <= tws <= hay_c.shape[1] and 3 <= ths <= hay_c.shape[0]:
            t2 = _resize(tpl_c, tws, ths) if (tws, ths) != (tw, th) else tpl_c
            m2 = _resize(mask, tws, ths, nearest=True) if mask is not None and (tws, ths) != (tw, th) else mask
            if m2 is None or m2.any():
                cmap = _conf_map(hay_c, t2, m2, method)
                for conf, (x, y) in _peaks(cmap, 4, tws, ths):
                    raw.append((conf, int(x / f), int(y / f), int(round(tw * s)), int(round(th * s)), s))
                    if conf > live_coarse:
                        live_coarse = conf
                        cand = refine(int(x / f), int(y / f), s)
                        if cand and (live_best is None or cand.confidence > live_best.confidence):
                            live_best = cand
        if progress:
            progress(i + 1, len(scales), s, live_best)

    # distinct coarse locations, strongest first -> exact re-score
    raw.sort(key=lambda r: -r[0])
    picked = []
    for r in raw:
        rect = (r[1], r[2], r[3], r[4])
        if not any(_same_place(rect, (q[1], q[2], q[3], q[4])) for q in picked):
            picked.append(r)
        if len(picked) >= k * 2:
            break
    cands = [c for c in (refine(r[1], r[2], r[5]) for r in picked) if c]
    if live_best:
        cands.append(live_best)
    cands.sort(key=lambda c: (c.color_ok, c.confidence), reverse=True)
    final = []
    for c in cands:
        if not any(_same_place(c.rect, d.rect) for d in final):
            final.append(c)
    final = final[:k]

    best = final[0] if final else None
    runner = final[1] if len(final) > 1 else None
    if best is None:
        rep = AutoFindReport([], None, None, None, "none", "Nothing could be scanned – the template is larger "
                             "than the search region at every scale.")
    else:
        tol, verdict, msg = suggest_tolerance(best.confidence, runner.confidence if runner else 0.0)
        if not best.color_ok:
            msg += " (Its average colour differs – strict colour check would reject it.)"
        rep = AutoFindReport(final, best, runner, tol, verdict, msg)
    rep.elapsed_ms = (time.perf_counter() - t0) * 1000
    return rep


# --------------------------------------------------------------------------- #
#  OCR (optional)
# --------------------------------------------------------------------------- #
_easyocr_reader = None


def ocr_region(rect, engine: str = "auto", tesseract_cmd: str = "") -> str:
    img = grab(rect)
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    errors = []
    if engine in ("auto", "tesseract"):
        try:
            import pytesseract
            cmd = tesseract_cmd or ""
            if not cmd and sys.platform == "win32":
                for c in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                          r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"):
                    if os.path.exists(c):
                        cmd = c
                        break
            if cmd:
                pytesseract.pytesseract.tesseract_cmd = cmd
            # upscale small text a bit - tesseract likes ~30px glyphs
            if rgb.shape[0] < 400:
                rgb2 = cv2.resize(rgb, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            else:
                rgb2 = rgb
            return pytesseract.image_to_string(rgb2)
        except Exception as e:  # ImportError / TesseractNotFoundError
            errors.append(f"tesseract: {e}")
    if engine in ("auto", "easyocr"):
        try:
            global _easyocr_reader
            import easyocr
            if _easyocr_reader is None:
                _easyocr_reader = easyocr.Reader(["en"], gpu=False, verbose=False)
            return " ".join(_easyocr_reader.readtext(rgb, detail=0))
        except Exception as e:
            errors.append(f"easyocr: {e}")
    raise VisionError("No OCR engine available. Install Tesseract + `pip install pytesseract` "
                      "or `pip install easyocr`. (" + "; ".join(errors) + ")")
