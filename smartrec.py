"""
smartrec.py - Smart Record: screen snapshots around every recorded click, and the detection that turns a
recorded click into an image search or a text (OCR) search.

While recording, a background thread keeps the last ~2.5 s of screenshots of the monitor under the mouse.
When a button goes down, the frames from up to 2 s before the click are cropped around the click point and
kept with the click (plus one frame just after it). After recording, the review window offers each click as:
  * a plain click at the recorded spot (unchanged),
  * an image search: a box around the clicked thing, cut from one of the snapshots,
  * a text search: the words OCR reads under the click, with a suggested search area.

All coordinates are physical virtual-desktop pixels, like the rest of the app.
"""
from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

import vision

CROP = 420                       # snapshot size around the click (px, square, clipped to the monitor)
BUFFER_S = 2.6                   # seconds of screen history kept while recording
SNAP_OFFSETS = (2.0, 1.5, 1.0, 0.6, 0.3, 0.0)   # seconds before the click to offer a snapshot from
SAME_PX = 120                    # snapshots with fewer changed pixels than this count as identical
AFTER_S = 0.25                   # the "after click" snapshot: this long after the press (the screen reacts)


@dataclass
class Snap:
    label: str                   # "-1.5 s", "at click", "after click"
    dt: float                    # seconds relative to the click (negative = before)
    img: np.ndarray              # BGR crop
    rect: tuple                  # (x, y, w, h) of the crop on screen


@dataclass
class ClickShot:
    t: float                     # perf_counter time of the button press (matches the recorder's events)
    x: int
    y: int
    button: str
    mon_rect: tuple = (0, 0, 0, 0)
    snaps: list = field(default_factory=list)
    frame_png: bytes = b""       # PNG of the whole monitor just before the click (uniqueness check, previews)
    _frame: np.ndarray | None = None

    def frame(self) -> np.ndarray | None:
        if self._frame is None and self.frame_png:
            self._frame = cv2.imdecode(np.frombuffer(self.frame_png, np.uint8), cv2.IMREAD_COLOR)
        return self._frame


def _mon_rect_at(x: int, y: int) -> tuple:
    mons = vision.monitors()
    for m in mons[1:]:
        if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
            return m["left"], m["top"], m["width"], m["height"]
    m = mons[1] if len(mons) > 1 else mons[0]
    return m["left"], m["top"], m["width"], m["height"]


def crop_rect_around(x: int, y: int, mon: tuple, size: int = CROP) -> tuple:
    mx, my, mw, mh = mon
    w, h = min(size, mw), min(size, mh)
    x0 = min(max(mx, x - w // 2), mx + mw - w)
    y0 = min(max(my, y - h // 2), my + mh - h)
    return x0, y0, w, h


class SmartCapture:
    """Screen history for Smart Record. on_click() may be called from the input-hook thread: it only queues
    the click, so the hook returns at once (a slow hook delays the user's real click)."""

    def __init__(self, fps: float = 8.0, mouse_pos=None):
        self.interval = 1.0 / max(1.0, float(fps))
        self._pos = mouse_pos or self._pynput_pos
        self._buf: collections.deque = collections.deque()
        self._pending: list = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self.shots: list[ClickShot] = []
        self.errors: list[str] = []

    @staticmethod
    def _pynput_pos():
        from pynput.mouse import Controller
        return Controller().position

    # ---- control ----------------------------------------------------------
    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="smart-capture", daemon=True)
        self._thread.start()

    def stop(self) -> list[ClickShot]:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._thread = None
        self._flush(final=True)
        self._buf.clear()
        return self.shots

    def on_click(self, t: float, x: int, y: int, button: str):
        with self._lock:
            self._pending.append((t, int(x), int(y), button))
        self._wake.set()

    # ---- capture thread ---------------------------------------------------
    def _grab(self):
        try:
            x, y = self._pos()
            mon = _mon_rect_at(int(x), int(y))
            img = vision.grab(mon)
            return time.perf_counter(), mon, img
        except Exception as e:                      # screen locked, monitor unplugged ...
            if len(self.errors) < 5:
                self.errors.append(str(e))
            return None

    def _run(self):
        while not self._stop.is_set():
            fr = self._grab()
            if fr is not None:
                self._buf.append(fr)
                while self._buf and fr[0] - self._buf[0][0] > BUFFER_S:
                    self._buf.popleft()
            self._flush()
            self._wake.wait(self.interval)
            self._wake.clear()
            with self._lock:
                soon = [c[0] + AFTER_S - time.perf_counter() for c in self._pending]
            if soon and min(soon) > 0:            # a click is waiting for its "after" frame: grab right then
                time.sleep(min(min(soon), self.interval))

    def _flush(self, final=False):
        now = time.perf_counter()
        with self._lock:
            due = [c for c in self._pending if final or now - c[0] >= AFTER_S]
            self._pending = [c for c in self._pending if c not in due]
        if not due:
            return
        frames = list(self._buf)
        for t, x, y, btn in due:
            later = [f for f in frames if f[0] >= t + 0.1]
            self.shots.append(self._make_shot(t, x, y, btn, frames, later[0] if later else None))
        self.shots.sort(key=lambda s: s.t)

    def _make_shot(self, t, x, y, btn, frames, after) -> ClickShot:
        mon = _mon_rect_at(x, y)
        shot = ClickShot(t=t, x=x, y=y, button=btn, mon_rect=mon)
        before = [f for f in frames if f[0] <= t + 0.02 and f[1] == mon]
        cr = crop_rect_around(x, y, mon)
        ox, oy = cr[0] - mon[0], cr[1] - mon[1]

        def crop(img):
            return np.ascontiguousarray(img[oy:oy + cr[3], ox:ox + cr[2]])
        used = set()
        for off in SNAP_OFFSETS:
            if not before:
                break
            k = min(range(len(before)), key=lambda i: abs((t - before[i][0]) - off))
            if k in used or abs((t - before[k][0]) - off) > 0.45:
                continue
            used.add(k)
            dt = before[k][0] - t
            img = crop(before[k][2])
            if shot.snaps and _same(shot.snaps[-1].img, img):
                shot.snaps[-1] = Snap(_label(dt), dt, img, cr)      # keep the newest of identical ones
                continue
            shot.snaps.append(Snap(_label(dt), dt, img, cr))
        if before:
            ok, png = cv2.imencode(".png", before[-1][2], [cv2.IMWRITE_PNG_COMPRESSION, 1])
            if ok:
                shot.frame_png = png.tobytes()
        if after is not None and after[1] == mon:
            img = crop(after[2])
            if not shot.snaps or not _same(shot.snaps[-1].img, img):
                shot.snaps.append(Snap("after click", after[0] - t, img, cr))
        if shot.snaps and shot.snaps[-1].label != "after click":
            last = shot.snaps[-1]
            shot.snaps[-1] = Snap("at click", last.dt, last.img, last.rect)
        return shot


def _label(dt: float) -> str:
    return "at click" if dt > -0.15 else f"{dt:.1f} s"


def _same(a: np.ndarray, b: np.ndarray) -> bool:
    if a.shape != b.shape:
        return False
    d = cv2.absdiff(a, b).max(axis=2)
    return int(np.count_nonzero(d > 24)) < SAME_PX


def match_shot(shots: list[ClickShot], t: float, x: int, y: int, used: set) -> ClickShot | None:
    """The snapshot set recorded for a click step (same press time, same spot)."""
    best, bd = None, 0.25
    for i, s in enumerate(shots):
        if i in used:
            continue
        d = abs(s.t - t)
        if d < bd and abs(s.x - x) <= 8 and abs(s.y - y) <= 8:
            best, bd = i, d
    if best is None:
        return None
    used.add(best)
    return shots[best]


# --------------------------------------------------------------------------- #
#  Shape detection: what box around the click point is "the thing that was clicked"?
# --------------------------------------------------------------------------- #
def _iou(a, b) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    return inter / float(aw * ah + bw * bh - inter or 1)


def _clamp_rect(r, W, H):
    x, y, w, h = [int(v) for v in r]
    x, y = max(0, x), max(0, y)
    w, h = min(w, W - x), min(h, H - y)
    return x, y, max(1, w), max(1, h)


def shape_candidates(img: np.ndarray, cx: int, cy: int) -> list[tuple[str, tuple]]:
    """Boxes (in crop pixels) that could be the clicked element, best guess first.
    cx, cy = click point inside the crop."""
    H, W = img.shape[:2]
    out: list[tuple[str, tuple]] = []
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    lo, hi = 14, 0.85 * min(W, H)

    def ok(r):
        x, y, w, h = r
        return (lo <= w <= hi and lo <= h <= hi and x <= cx < x + w and y <= cy < y + h
                and w * h >= 300 and max(w, h) <= 6 * min(w, h))

    # 1) edges -> closed outlines around the click point (buttons, icons, cards)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    solid, loose = {}, {}
    for c in cnts:
        r = cv2.boundingRect(c)
        if not ok(r) or r[2] * r[3] < 900:
            continue
        # a closed outline (button, card, round icon) fills most of its box; a word's letters don't
        fill = cv2.contourArea(c) / float(r[2] * r[3])
        (solid if fill >= 0.7 else loose)[r] = fill
    # smallest solid outline first (the thing itself), then the next clearly bigger one (its frame / card)
    picked = []
    for r in sorted(solid, key=lambda r: r[2] * r[3]) + sorted(loose, key=lambda r: r[2] * r[3]):
        if not picked or all(_iou(r, q) < 0.6 for q in picked) and r[2] * r[3] > 1.8 * picked[-1][2] * picked[-1][3]:
            picked.append(r)
        if len(picked) == 2:
            break
    names = ["Detected shape", "Detected shape (bigger)"]
    for n, r in zip(names, picked):
        out.append((n, r))

    # 2) flat colour area under the click (plain buttons, tiles)
    try:
        mask = np.zeros((H + 2, W + 2), np.uint8)
        flags = 4 | cv2.FLOODFILL_MASK_ONLY | cv2.FLOODFILL_FIXED_RANGE | (255 << 8)
        cv2.floodFill(img.copy(), mask, (int(cx), int(cy)), (0, 0, 0), (14, 14, 14), (14, 14, 14), flags)
        ys, xs = np.nonzero(mask[1:-1, 1:-1])
        if len(xs):
            r = (int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1))
            if ok(r) and r[2] * r[3] >= 600:
                out.append(("Same-colour area", r))
    except cv2.error:
        pass

    # 3) plain sizes around the click point
    for n, s in (("Small box", 48), ("Medium box", 96), ("Large box", 160)):
        out.append((n, _clamp_rect((cx - s // 2, cy - s // 2, s, s), W, H)))

    # drop near-duplicates (keep the first = better guess)
    uniq: list[tuple[str, tuple]] = []
    for n, r in out:
        r = _clamp_rect(r, W, H)
        if all(_iou(r, u[1]) < 0.85 for u in uniq):
            uniq.append((n, r))
    return uniq


def uniqueness(frame: np.ndarray | None, tpl: np.ndarray, expect: tuple, thresh: float = 0.9) -> tuple[int, bool]:
    """How many places on the monitor frame look like `tpl` (score >= thresh), and whether the best one is the
    spot it was cut from (`expect` = top-left in frame pixels). (0, False) when it can't be checked."""
    if frame is None or tpl is None or tpl.shape[0] < 4 or tpl.shape[1] < 4:
        return 0, False
    if tpl.shape[0] > frame.shape[0] or tpl.shape[1] > frame.shape[1]:
        return 0, False
    f = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    t = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
    ex, ey = expect
    # half resolution is plenty to count look-alikes and keeps it quick on big screens. The template is cut
    # from the shrunk frame itself, so both are resampled the same way.
    if min(t.shape) >= 24:
        f = cv2.resize(f, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
        ex, ey = int(ex // 2), int(ey // 2)
        th2, tw2 = t.shape[0] // 2, t.shape[1] // 2
        t = f[ey:ey + th2, ex:ex + tw2]
        if t.shape[0] < 4 or t.shape[1] < 4:
            return 0, False
    res = cv2.matchTemplate(f, t, cv2.TM_CCOEFF_NORMED)
    res = np.nan_to_num(res, nan=0.0)
    _, best, _, bl = cv2.minMaxLoc(res)
    best_here = abs(bl[0] - ex) <= 3 and abs(bl[1] - ey) <= 3
    n = 0
    th, tw = t.shape[:2]
    work = res.copy()
    while n < 20:
        _, v, _, loc = cv2.minMaxLoc(work)
        if v < thresh:
            break
        n += 1
        x0, y0 = max(0, loc[0] - tw // 2), max(0, loc[1] - th // 2)
        work[y0:loc[1] + th // 2 + 1, x0:loc[0] + tw // 2 + 1] = -1
    return n, best_here and best >= thresh


# --------------------------------------------------------------------------- #
#  Text under the click
# --------------------------------------------------------------------------- #
@dataclass
class TextGuess:
    text: str
    rect: tuple            # box of the words in crop pixels
    conf: float


def _text_areas(img: np.ndarray, cx: int, cy: int, shapes) -> list[tuple]:
    """Parts of the snapshot to OCR, most promising first: the inside of the clicked shape (text on a button
    reads far better without the busy screen around it), a strip through the click, then everything."""
    H, W = img.shape[:2]
    areas = []
    for name, (x, y, w, h) in shapes or []:
        if name.endswith(" box"):           # the plain size boxes cut through text - only real outlines
            continue
        if w >= 24 and h >= 14:
            areas.append(_clamp_rect((x + 3, y + 3, w - 6, h - 6), W, H))
    areas.append(_clamp_rect((cx - 180, cy - 32, 360, 64), W, H))
    areas.append((0, 0, W, H))
    uniq = []
    for a in areas:
        if all(_iou(a, u) < 0.9 for u in uniq):
            uniq.append(a)
    return uniq[:4]


def _variants(sub: np.ndarray):
    g = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY) if sub.ndim == 3 else sub
    fac = 2.0 if max(g.shape) < 700 else 1.0
    g2 = cv2.resize(g, None, fx=fac, fy=fac, interpolation=cv2.INTER_CUBIC) if fac != 1.0 else g
    yield ("gray", g2, fac)
    yield ("inverted", 255 - g2, fac)
    _, th = cv2.threshold(g2, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if np.mean(th) < 128:            # make the text dark on light whichever way round it was
        th = 255 - th
    yield ("threshold", th, fac)


def text_at(img: np.ndarray, cx: int, cy: int, engine: str = "auto", tesseract_cmd: str = "",
            shapes=None) -> TextGuess | None:
    """The word / phrase OCR reads under (or right next to) the click point, or None.
    `shapes` = shape_candidates() boxes, whose insides are read first.
    Raises an exception when no OCR engine is installed."""
    best = None
    for ax, ay, aw, ah in _text_areas(img, cx, cy, shapes):
        sub = img[ay:ay + ah, ax:ax + aw]
        for variant in _variants(sub):
            words = vision.ocr_words(sub, engine, tesseract_cmd, variant)
            words = [vision.OcrWord(w.text, w.conf, w.x + ax, w.y + ay, w.w, w.h, w.line) for w in words
                     if any(ch.isalnum() for ch in w.text)]
            g = _guess_from_words(words, cx, cy)
            if g is not None and (best is None or g.conf > best.conf):
                best = g
            if best is not None and best.conf >= 0.75:
                return best
    return best


def _guess_from_words(words, cx, cy) -> TextGuess | None:
    if True:
        if not words:
            return None
        pad = 6

        def dist(w):
            dx = max(w.x - pad - cx, 0, cx - (w.x + w.w + pad))
            dy = max(w.y - pad - cy, 0, cy - (w.y + w.h + pad))
            return (dx * dx + dy * dy) ** 0.5
        w0 = min(words, key=dist)
        if dist(w0) > 22:
            return None
        # the rest of its line, as long as the words sit close together (a button label, a name).
        # Lines by position: sparse-text OCR often puts every word in its own block.
        mid = w0.y + w0.h / 2
        line = sorted([w for w in words if abs((w.y + w.h / 2) - mid) <= 0.5 * max(w0.h, w.h)],
                      key=lambda w: w.x)
        i = line.index(w0)
        lo = hi = i
        gap = lambda a, b: b.x - (a.x + a.w)
        # one space apart = same label; a wider gap = a different menu item / name
        while lo > 0 and gap(line[lo - 1], line[lo]) <= 0.9 * max(line[lo].h, 8):
            lo -= 1
        while hi < len(line) - 1 and gap(line[hi], line[hi + 1]) <= 0.9 * max(line[hi].h, 8):
            hi += 1
        span = line[lo:hi + 1][:5]
        x0, y0 = min(w.x for w in span), min(w.y for w in span)
        x1, y1 = max(w.x + w.w for w in span), max(w.y + w.h for w in span)
        text = " ".join(w.text.strip("\"'`.,:;!?()[]{}") or w.text for w in span).strip()
        conf = float(np.mean([w.conf for w in span]))
        return TextGuess(text, (x0, y0, x1 - x0, y1 - y0), conf) if text else None


def suggest_text_region(rect_abs: tuple, mon: tuple) -> tuple:
    """A search area around words found at rect_abs (screen pixels): roomy enough for the text to move a little
    or get longer, small enough to stay quick and avoid other text."""
    x, y, w, h = rect_abs
    px, py = max(80, w), max(30, int(h * 1.5))
    r = (x - px, y - py, w + 2 * px, h + 2 * py)
    mx, my, mw, mh = mon
    x0, y0 = max(mx, r[0]), max(my, r[1])
    x1, y1 = min(mx + mw, r[0] + r[2]), min(my + mh, r[1] + r[3])
    return x0, y0, max(1, x1 - x0), max(1, y1 - y0)
