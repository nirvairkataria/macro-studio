"""
trainer.py - "train" an existing image / text step from examples you give it by playing yourself.

While training runs (the macro does NOT run), the step's search area is captured a few times per second.
  * Every click you make inside the search area is an example of the thing the step should find
    (frames from up to ~1.5 s before the click are kept, so a hover glow / zoomed card can be avoided).
  * F6 marks "the step should find NOTHING right now" (greyed card, other name, empty slot...).
Afterwards you confirm each example (right / not the target), and the analysis proposes changes:
  * match settings: tolerance, scale range, colour / detail checks (images); similarity and look-alikes (text)
  * a smaller search area where the target really appeared
  * extra looks: other images (or OCR spellings) of the same thing, kept next to the original
The original image / text is never replaced.
"""
from __future__ import annotations

import collections
import copy
import threading
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

import vision
from models import T

HISTORY_S = 1.6           # seconds of frames kept before each click
FRAMES_PER_CLICK = 4
MAX_EXAMPLES = 60
COPY_MARGIN = 0.03        # a look-alike scoring within this of the clicked target is another copy of it
NEAR_PX = 26              # text: words this close to the click count as "under the click"


# --------------------------------------------------------------------------- #
#  Examples
# --------------------------------------------------------------------------- #
@dataclass
class Frame:
    dt: float                     # seconds relative to the click / mark
    rect: tuple                   # (x, y, w, h) on screen
    png: bytes
    _img: np.ndarray | None = None

    def img(self) -> np.ndarray:
        if self._img is None:
            self._img = cv2.imdecode(np.frombuffer(self.png, np.uint8), cv2.IMREAD_COLOR)
        return self._img


def _frame(dt, rect, img) -> Frame:
    ok, png = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 1])
    return Frame(dt, tuple(int(v) for v in rect), png.tobytes() if ok else b"")   # decoded again when needed


@dataclass
class Example:
    kind: str                     # "click" (the target is here) | "absent" (should find nothing)
    t: float
    x: int = 0
    y: int = 0
    frames: list = field(default_factory=list)
    chosen: int = -1              # frame used
    verdict: str = ""             # "yes" | "ignore" | "absent"
    guess: object = None          # Guess near the click
    now: object = None            # what the step finds on the chosen frame with its current settings

    def frame(self) -> Frame | None:
        return self.frames[self.chosen] if self.frames else None


# --------------------------------------------------------------------------- #
#  Capture while you play
# --------------------------------------------------------------------------- #
class TrainCapture:
    """Grabs the step's search area while you play. Clicks inside it and F6 presses become examples.
    `region_fn` returns the current search area (x, y, w, h) - a named window can move."""

    def __init__(self, region_fn, fps: float = 6.0, ignore_rect_fn=None, absent_key: str = "f6",
                 on_count=None):
        self.region_fn = region_fn
        self.interval = 1.0 / max(1.0, fps)
        self.ignore_rect_fn = ignore_rect_fn
        self.absent_key = absent_key
        self.on_count = on_count
        self.examples: list[Example] = []
        self.errors: list[str] = []
        self._buf = collections.deque()
        self._pending: list = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._ml = self._kl = None

    def start(self):
        from pynput import keyboard, mouse
        self._thread = threading.Thread(target=self._run, name="train-capture", daemon=True)
        self._thread.start()
        self._ml = mouse.Listener(on_click=self._on_click)
        self._kl = keyboard.Listener(on_press=self._on_key)
        self._ml.daemon = self._kl.daemon = True
        self._ml.start()
        self._kl.start()

    def stop(self) -> list[Example]:
        for l in (self._ml, self._kl):
            try:
                l and l.stop()
            except Exception:
                pass
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._flush()
        return self.examples

    def counts(self) -> tuple[int, int]:
        c = sum(1 for e in self.examples if e.kind == "click")
        return c, len(self.examples) - c

    # input hooks: only queue, never block the real click
    def _on_click(self, x, y, button, pressed, injected=False):
        if not pressed or injected:
            return
        if self.ignore_rect_fn:
            try:
                for rx, ry, rw, rh in self.ignore_rect_fn():
                    if rx <= x < rx + rw and ry <= y < ry + rh:
                        return
            except Exception:
                pass
        with self._lock:
            self._pending.append(("click", time.perf_counter(), int(x), int(y)))
        self._wake.set()

    def _on_key(self, key, injected=False):
        from hotkeys import pynput_key_to_name
        if not injected and pynput_key_to_name(key) == self.absent_key:
            with self._lock:
                self._pending.append(("absent", time.perf_counter(), 0, 0))
            self._wake.set()

    def _grab(self):
        try:
            rect = tuple(int(v) for v in self.region_fn())
            return time.perf_counter(), rect, vision.grab(rect)
        except Exception as e:
            if len(self.errors) < 5:
                self.errors.append(str(e))
            return None

    def _run(self):
        while not self._stop.is_set():
            fr = self._grab()
            if fr is not None:
                self._buf.append(fr)
                while self._buf and fr[0] - self._buf[0][0] > HISTORY_S + 0.3:
                    self._buf.popleft()
            self._flush()
            self._wake.wait(self.interval)
            self._wake.clear()

    def _flush(self):
        with self._lock:
            pending, self._pending = self._pending, []
        for kind, t, x, y in pending:
            if len(self.examples) >= MAX_EXAMPLES:
                break
            if kind == "absent":
                fr = self._grab()
                if fr is not None:
                    self.examples.append(Example("absent", t, frames=[_frame(0.0, fr[1], fr[2])], chosen=0,
                                                 verdict="absent"))
            else:
                before = [f for f in self._buf if f[0] <= t + 0.01]
                if not before or not _inside(x, y, before[-1][1]):
                    continue                      # a click outside the search area isn't about this step
                frames, used = [], set()
                for off in np.linspace(0.0, HISTORY_S, FRAMES_PER_CLICK):
                    k = min(range(len(before)), key=lambda i: abs((t - before[i][0]) - off))
                    if k in used:
                        continue
                    used.add(k)
                    f = before[k]
                    if frames and frames[-1].rect == f[1] and _same(frames[-1].img(), f[2]):
                        continue
                    frames.append(_frame(f[0] - t, f[1], f[2]))
                frames.sort(key=lambda f: f.dt)
                self.examples.append(Example("click", t, x, y, frames=frames, chosen=len(frames) - 1))
        if pending and self.on_count:
            self.on_count(*self.counts())


def _inside(x, y, r) -> bool:
    return r[0] <= x < r[0] + r[2] and r[1] <= y < r[1] + r[3]


def _same(a, b) -> bool:
    if a.shape != b.shape:
        return False
    return int(np.count_nonzero(cv2.absdiff(a, b).max(axis=2) > 24)) < 120


# --------------------------------------------------------------------------- #
#  Images
# --------------------------------------------------------------------------- #
@dataclass
class Guess:
    box: tuple                    # (x, y, w, h) on screen
    score: float
    scale: float = 1.0
    text: str = ""

    def contains(self, x, y, pad=4) -> bool:
        bx, by, bw, bh = self.box
        return bx - pad <= x < bx + bw + pad and by - pad <= y < by + bh + pad


@dataclass
class Change:
    key: str                      # settings | region | looks
    label: str
    why: str
    apply: object                 # fn(params, assets_dir) -> None
    on: bool = True


@dataclass
class Report:
    changes: list
    before: dict                  # {"hit": n, "of": n, "quiet": n, "of_absent": n, "lookalike": n}
    after: dict
    notes: list
    new_params: dict = None


def _crop(img, origin, rect):
    ox, oy = origin
    x, y, w, h = rect
    H, W = img.shape[:2]
    x0, y0 = max(0, x - ox), max(0, y - oy)
    x1, y1 = min(W, x - ox + w), min(H, y - oy + h)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None, (x, y)
    return img[y0:y1, x0:x1], (ox + x0, oy + y0)


def _search(img, origin, tpl, mask, p, k=1):
    th, tw = tpl.shape[:2]
    smin = float(p.get("scale_min", 1.0))
    if img is None or img.shape[0] < th * smin * 0.95 or img.shape[1] < tw * smin * 0.95:
        return []
    try:
        return vision.search(img, origin, tpl, mask, p, fast=True, k=k, prune=False)
    except Exception:
        return []


def _score(c, p) -> float:
    if c is None:
        return 0.0
    if p.get("color_check") and not c.color_ok:
        return 0.0
    return float(c.confidence)


def image_guess(ex: Example, frame: Frame, tpl, mask, p) -> Guess | None:
    """Where near your click the step's image is (any score), searched a bit beyond its scale range."""
    img, (rx, ry) = frame.img(), frame.rect[:2]
    th, tw = tpl.shape[:2]
    smin, smax = float(p.get("scale_min", 1.0)), float(p.get("scale_max", 1.0))
    q = dict(p, detail_check=False, color_check=False, tolerance=99, scale_min=round(smin * 0.85, 3),
             scale_max=round(smax * 1.15, 3), alt_templates=[])
    half = int(max(tw, th) * smax * 1.15) + 30
    sub, org = _crop(img, (rx, ry), (ex.x - half, ex.y - half, 2 * half, 2 * half))
    cands = _search(sub, org, tpl, mask, q)
    if not cands:
        return None
    c = cands[0]
    return Guess((int(c.x), int(c.y), int(c.w), int(c.h)), float(c.confidence), float(c.scale))


def pick_frames(examples, tpl, mask, p):
    """Guess for every click example; use the frame where the step's image matches best near the click
    (the one that looks like what the macro sees - usually before the mouse made it glow or zoom)."""
    for ex in examples:
        if ex.kind != "click":
            continue
        best = None
        for k, fr in enumerate(ex.frames):
            g = image_guess(ex, fr, tpl, mask, p)
            if g is not None and (best is None or g.score > best[1].score + 0.01):
                best = (k, g)
        if best:
            ex.chosen, ex.guess = best
        if not ex.verdict:
            ex.verdict = "yes" if ex.guess and ex.guess.score >= 0.45 and ex.guess.contains(ex.x, ex.y, 12) else "ignore"


def _iou(a, b) -> float:
    ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    i = ix * iy
    return i / float(a[2] * a[3] + b[2] * b[3] - i or 1)


def _blank(img, origin, box):
    """The frame with the target painted over (to measure the best look-alike elsewhere)."""
    out = img.copy()
    x, y, w, h = box
    ox, oy = origin
    pad = 3
    x0, y0 = max(0, x - ox - pad), max(0, y - oy - pad)
    x1, y1 = min(out.shape[1], x - ox + w + pad), min(out.shape[0], y - oy + h + pad)
    out[y0:y1, x0:x1] = np.median(img.reshape(-1, 3), axis=0).astype(np.uint8)
    return out


def _find_all_looks(img, origin, looks, p):
    """Best candidate over the main image + extra looks (as playback does: first one above threshold wins)."""
    thr = vision.tolerance_to_threshold(p.get("tolerance", 20))
    best = None
    for tpl, mask in looks:
        cands = _search(img, origin, tpl, mask, p)
        c = cands[0] if cands else None
        s = _score(c, p)
        if c is not None and s >= thr:
            return c, s
        if c is not None and (best is None or s > best[1]):
            best = (c, s)
    return best if best else (None, 0.0)


def evaluate_image(examples, looks, p):
    """Counts with params p: click examples found at the clicked thing, absent examples where nothing
    was found, and look-alikes (target painted over) wrongly found."""
    thr = vision.tolerance_to_threshold(p.get("tolerance", 20))
    hit = of = quiet = of_abs = lookalike = 0
    for ex in examples:
        fr = ex.frame()
        if fr is None or ex.verdict == "ignore":
            continue
        img, org = fr.img(), fr.rect[:2]
        if ex.verdict == "yes":
            of += 1
            c, s = _find_all_looks(img, org, looks, p)
            if c is not None and s >= thr and ex.guess and (_iou((c.x, c.y, c.w, c.h), ex.guess.box) > 0.3
                                                          or ex.guess.contains(int(c.cx), int(c.cy))):
                hit += 1
            if ex.guess:
                c2, s2 = _find_all_looks(_blank(img, org, ex.guess.box), org, looks, p)
                if c2 is not None and thr <= s2 < (s if c is not None else 1.0) - COPY_MARGIN:
                    lookalike += 1      # (as good as the clicked one = just another copy of it, not wrong)
        elif ex.verdict == "absent":
            of_abs += 1
            c, s = _find_all_looks(img, org, looks, p)
            if not (c is not None and s >= thr):
                quiet += 1
    return dict(hit=hit, of=of, quiet=quiet, of_absent=of_abs, lookalike=lookalike)


def _pick_threshold(pos, neg, cur_thr):
    """Keep your threshold when it works; loosen it just under real targets that come close; tighten it
    just above look-alikes. Real targets far below need an extra look instead of a loose setting.
    Returns (threshold, how many real targets it finds)."""
    thr = cur_thr
    reachable = [v for v in pos if v >= cur_thr - 0.15]
    if reachable and min(reachable) - 0.03 < thr:
        thr = min(reachable) - 0.03
    if neg and max(neg) + 0.03 > thr:
        thr = max(neg) + 0.03
    thr = max(0.5, min(0.99, thr))
    return thr, sum(1 for v in pos if v >= thr)


def analyze_image(examples, assets_dir, p, progress=None, stop=None) -> Report:
    tpl, mask = vision.template_cache.load(assets_dir, p["template"])
    looks0 = [(tpl, mask)] + [vision.template_cache.load(assets_dir, a) for a in (p.get("alt_templates") or [])
                              if _exists(assets_dir, a)]
    yes = [e for e in examples if e.verdict == "yes" and e.guess]
    absent = [e for e in examples if e.verdict == "absent"]
    notes = []
    before = evaluate_image(examples, looks0, p)
    if not yes and not absent:
        return Report([], before, before, ["Mark at least one example as right (or press F6 for 'not here')."])

    def tick(f):
        if progress:
            progress(f)
        if stop is not None and stop.is_set():
            raise RuntimeError("stopped")

    def fmt(v):
        return f"{v * 100:.0f}%"
    set_labels = []
    base = copy.deepcopy(p)

    # ---- scale range from where the target really was (decided first: scores below use it)
    if yes:
        scales = [e.guess.scale for e in yes]
        smin, smax = float(p.get("scale_min", 1)), float(p.get("scale_max", 1))
        step = float(p.get("scale_step", 0.05)) or 0.05
        lo, hi = max(0.1, round(min(scales) - step, 2)), round(max(scales) + step, 2)
        outside = min(scales) < smin - step / 2 or max(scales) > smax + step / 2
        if outside or (len(scales) >= 3 and (hi - lo) < (smax - smin) - 2 * step):
            base["scale_min"], base["scale_max"] = lo, hi
            set_labels.append(f"Scale {smin:.2f}–{smax:.2f} → {lo:.2f}–{hi:.2f} (it showed up at "
                              f"{min(scales):.2f}–{max(scales):.2f})")

    # ---- scores of the real target and of everything that must NOT match, for each check combination
    configs = [dict(color_check=cc, detail_check=dc) for cc in (False, True) for dc in (True, False)]
    copies = 0
    cur = dict(color_check=bool(p.get("color_check")), detail_check=bool(p.get("detail_check", True)))
    cur_thr = vision.tolerance_to_threshold(p.get("tolerance", 20))
    best = None
    n = len(configs)
    for i, cfg in enumerate(configs):
        tick(0.1 + 0.5 * i / n)
        q = dict(base, **cfg)
        pos, neg = [], []
        for ex in yes:
            fr = ex.frame()
            img, org = fr.img(), fr.rect[:2]
            gx, gy, gw, gh = ex.guess.box
            m = max(8, int(0.3 * max(gw, gh)))
            sub, sorg = _crop(img, org, (gx - m, gy - m, gw + 2 * m, gh + 2 * m))
            c = (_search(sub, sorg, tpl, mask, q) or [None])[0]
            pos.append(_score(c, q))
            c2 = (_search(_blank(img, org, ex.guess.box), org, tpl, mask, q) or [None])[0]
            s2 = _score(c2, q)
            if s2 >= pos[-1] - COPY_MARGIN and s2 >= cur_thr - 0.1:
                copies += cfg == cur      # another copy of the same thing elsewhere - not a mistake
            else:
                neg.append(s2)
        for ex in absent:
            fr = ex.frame()
            c = (_search(fr.img(), fr.rect[:2], tpl, mask, q) or [None])[0]
            neg.append(_score(c, q))
        thr_c, found = _pick_threshold(pos, neg, cur_thr)
        counted = [v for v in pos if v >= thr_c]
        gap = min(min(counted) if counted else 1.0, 1.0) - (max(neg) if neg else 0.0)
        # most real targets found with every look-alike kept out; then the bigger gap; changing a check costs
        score = found + min(gap, 0.25) - 0.1 * sum(cfg[k] != cur[k] for k in cfg)
        if best is None or score > best[0] + 1e-6:
            best = (score, cfg, pos, neg, thr_c)
    _, cfg, pos, neg, thr = best
    if copies:
        notes.append(f"{copies} example{'s' if copies != 1 else ''} had another copy of the same thing on "
                     "screen - copies aren't treated as mistakes.")
    lo_pos = min(pos) if pos else None
    hi_neg = max(neg) if neg else None
    if hi_neg is not None and lo_pos is not None and hi_neg + 0.03 > thr:
        notes.append("A 'not here' screen scored as high as the real target - only extra looks can tell them apart.")

    tol = int(round((1 - thr) * 100))
    thr = vision.tolerance_to_threshold(tol)
    new = copy.deepcopy(base)
    new.update(cfg)
    new["tolerance"] = tol
    changes = []
    why = []
    if lo_pos is not None:
        why.append(f"the real target scored {fmt(min(pos))}–{fmt(max(pos))}")
    if hi_neg is not None:
        why.append(f"the best look-alike / 'not here' scored {fmt(hi_neg)}")
    if tol != int(round(float(p.get("tolerance", 20)))):
        set_labels.insert(0, f"Tolerance {p.get('tolerance', 20)}% → {tol}% (needs {fmt(thr)})")
    for key, name in (("color_check", "Colour check"), ("detail_check", "Detail check")):
        if bool(cfg[key]) != cur[key]:
            set_labels.append(f"{name} {'off → on' if cfg[key] else 'on → off'}")
    settings_new = {k: new[k] for k in ("tolerance", "color_check", "detail_check", "scale_min", "scale_max")}
    if set_labels:
        changes.append(Change("settings", "Match settings: " + "; ".join(set_labels), "; ".join(why),
                              lambda q, _a, s=settings_new: q.update(s)))
    tick(0.65)

    # ---- extra looks for real targets the image still misses
    q = new
    looks_new = []
    missed = []
    for ex, s in zip(yes, pos):
        if s < thr:
            missed.append(ex)
    absent_imgs = [(e.frame().img(), e.frame().rect[:2]) for e in absent]
    exact = dict(q, scale_min=1.0, scale_max=1.0)
    for ex in missed:
        if len(looks_new) >= 3:
            break
        fr = ex.frame()
        img, org = fr.img(), fr.rect[:2]
        near, norg = _crop(img, org, _pad(ex.guess.box, 8))
        if near is not None and any(_score((_search(near, norg, t2, None, exact) or [None])[0], q) >= thr
                                    for t2, _ in looks_new):
            continue                              # an extra look picked already covers this one
        crop, _ = _crop(img, org, ex.guess.box)
        if crop is None:
            continue
        alt = np.ascontiguousarray(crop)
        bad = False
        for aimg, aorg in absent_imgs:
            c = (_search(aimg, aorg, alt, None, exact) or [None])[0]
            if _score(c, q) >= thr:
                bad = True
                break
        if bad:
            notes.append("An extra look taken from one of your clicks also matched a 'not here' screen - not used.")
            continue
        looks_new.append((alt, ex))
    if looks_new:
        imgs = [lk[0] for lk in looks_new]

        def add_looks(qp, assets, imgs=imgs):
            import os
            stem = os.path.splitext(qp["template"])[0]
            names = list(qp.get("alt_templates") or [])
            for im in imgs:
                k = 2 + len(names)
                name = f"{stem}_look{k}.png"
                while os.path.exists(os.path.join(assets, name)):
                    k += 1
                    name = f"{stem}_look{k}.png"
                cv2.imwrite(os.path.join(assets, name), im)
                names.append(name)
            qp["alt_templates"] = names
        changes.append(Change("looks", f"Extra looks: +{len(imgs)} image{'s' if len(imgs) != 1 else ''} of the "
                              "target as it really looked (your image is kept and tried first)",
                              f"{len(missed)} real target{'s' if len(missed) != 1 else ''} still scored below "
                              f"{fmt(thr)} with your image", lambda qp, a, f=add_looks: f(qp, a)))
    tick(0.8)

    # ---- search area where the target really was
    if yes:
        boxes = [e.guess.box for e in yes]
        x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
        x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
        mw, mh = max(40, int(0.6 * (x1 - x0))), max(40, int(0.6 * (y1 - y0)))
        reg = vision.clip_rect((x0 - mw, y0 - mh, x1 - x0 + 2 * mw, y1 - y0 + 2 * mh))
        cur = yes[0].frame().rect
        if reg[2] * reg[3] < 0.7 * cur[2] * cur[3]:
            mode = p.get("region_mode", "desktop")
            win = mode == "window"
            changes.append(Change(
                "region", f"Search area: only ({reg[0]}, {reg[1]}) {reg[2]}×{reg[3]}",
                "the target only showed up here" + (" - note: a fixed area stops following the window if it "
                                                     "moves" if win else ""),
                lambda qp, _a, r=list(reg): qp.update(region_mode="region", region=r), on=not win))
    tick(0.85)

    # ---- before / after with every change on
    looks_after = looks0 + [(lk[0], None) for lk in looks_new]
    after = evaluate_image(examples, looks_after, dict(new, alt_templates=[]))
    tick(1.0)
    return Report(changes, before, after, notes, new)


def _pad(b, m):
    return (b[0] - m, b[1] - m, b[2] + 2 * m, b[3] + 2 * m)


def _exists(assets_dir, name):
    import os
    return bool(name) and os.path.exists(os.path.join(assets_dir, name))


# --------------------------------------------------------------------------- #
#  Text
# --------------------------------------------------------------------------- #
def ocr_frame(fr: Frame, engine="auto", cmd="") -> list:
    """OCR words per variant (in playback order), screen coordinates."""
    if getattr(fr, "_ocr", None) is not None:
        return fr._ocr
    img = fr.img()
    out = []
    for variant in vision._ocr_variants(img):
        ws = vision.ocr_words(img, engine, cmd, variant)
        out.append([vision.OcrWord(w.text, w.conf, w.x + fr.rect[0], w.y + fr.rect[1], w.w, w.h, w.line)
                    for w in ws])
    fr._ocr = out
    return out


def _near(h, x, y) -> bool:
    return (h.x - NEAR_PX <= x <= h.x + h.w + NEAR_PX) and (h.y - NEAR_PX <= y <= h.y + h.h + NEAR_PX)


def text_guess(ex: Example, words_by_variant, p) -> Guess | None:
    """The words read under your click (any similarity), best over the OCR variants."""
    best = None
    for words in words_by_variant:
        hits, _ = vision.match_text(words, p.get("text", ""), case=bool(p.get("case")),
                                    whole_word=bool(p.get("whole_word", True)), similarity=0.0,
                                    lookalikes=True)
        for h in hits:
            if _near(h, ex.x, ex.y) and (best is None or h.similarity > best.score):
                best = Guess((h.x, h.y, h.w, h.h), h.similarity, 1.0, h.text)
    return best


def _text_result(words_by_variant, want: list, p, lookalikes, sim):
    """Emulates playback: the first OCR variant with a hit decides; returns the hit or None."""
    for words in words_by_variant:
        usable = [w for w in words if w.conf >= float(p.get("min_conf", 0) or 0) / 100.0]
        for wtxt in want:
            hits, _ = vision.match_text(usable, wtxt, case=bool(p.get("case")),
                                        whole_word=bool(p.get("whole_word", True)), similarity=sim,
                                        lookalikes=lookalikes)
            if hits:
                return hits[0]
    return None


def _best_sim(words_by_variant, want, p, lookalikes, exclude=None) -> float:
    best = 0.0
    for words in words_by_variant:
        for wtxt in want:
            hits, _ = vision.match_text(words, wtxt, case=bool(p.get("case")),
                                        whole_word=bool(p.get("whole_word", True)), similarity=0.0,
                                        lookalikes=lookalikes)
            for h in hits:
                if exclude is not None and _near(h, *exclude):
                    continue
                best = max(best, h.similarity)
    return best


def evaluate_text(examples, p, want, lookalikes, sim, ocr):
    hit = of = quiet = of_abs = 0
    for ex in examples:
        fr = ex.frame()
        if fr is None or ex.verdict == "ignore":
            continue
        wv = ocr(fr)
        h = _text_result(wv, want, p, lookalikes, sim)
        if ex.verdict == "yes":
            of += 1
            if h is not None and _near(h, ex.x, ex.y):
                hit += 1
        elif ex.verdict == "absent":
            of_abs += 1
            if h is None:
                quiet += 1
    return dict(hit=hit, of=of, quiet=quiet, of_absent=of_abs, lookalike=0)


def analyze_text(examples, p, engine="auto", cmd="", progress=None, stop=None) -> Report:
    ocr = lambda fr: ocr_frame(fr, engine, cmd)
    target = str(p.get("text", ""))
    want0 = [target] + list(p.get("alt_texts") or [])
    cur_sim = float(p.get("similarity", 100)) / 100.0
    cur_look = bool(p.get("lookalikes"))
    exs = [e for e in examples if e.verdict in ("yes", "absent") and e.frame() is not None]
    for i, ex in enumerate(exs):
        if progress:
            progress(0.6 * i / max(1, len(exs)))
        if stop is not None and stop.is_set():
            raise RuntimeError("stopped")
        ocr(ex.frame())
    before = evaluate_text(examples, p, want0, cur_look, cur_sim, ocr)
    yes = [e for e in examples if e.verdict == "yes"]
    absent = [e for e in examples if e.verdict == "absent"]
    for e in yes:
        g = text_guess(e, ocr(e.frame()), p)
        if g is not None or e.guess is None:
            e.guess = g
    yes_g = [e for e in yes if e.guess]
    notes = []
    if not yes_g and not absent:
        return Report([], before, before, ["No example has the text under the click - mark at least one right, "
                                           "or press F6 for 'not here'."])
    best = None
    for look in ([cur_look, not cur_look]):
        pos = [_best_sim([[w for w in ws if _near(w, e.x, e.y)] for ws in ocr(e.frame())], want0, p, look)
               for e in yes_g]
        neg = [_best_sim(ocr(e.frame()), want0, p, look, exclude=(e.x, e.y)) for e in yes_g]
        neg += [_best_sim(ocr(e.frame()), want0, p, look) for e in absent]
        lo_pos = min(pos) if pos else 1.0
        hi_neg = max(neg) if neg else 0.0
        margin = min(lo_pos - hi_neg, 0.25) + 0.1 * (sum(pos) / max(1, len(pos))) - 0.03 * (look != cur_look)
        if best is None or margin > best[0]:
            best = (margin, look, pos, neg)
    _, look, pos, neg = best
    hi_neg = max(neg) if neg else None
    floor = 0.5 if hi_neg is None else min(1.0, hi_neg + 0.03)

    def clash(reading, at):
        others = [_best_sim(ocr(x.frame()), [reading], p, look) for x in absent]
        others += [_best_sim(ocr(x.frame()), [reading], p, look, exclude=(x.x, x.y)) for x in yes_g]
        return max(others + [0.0]) >= at

    def plan(sim):
        alts, uncovered = [], []
        for e, sc in zip(yes_g, pos):
            if sc >= sim:
                continue
            reading = e.guess.text.strip()
            if reading and reading not in want0 and not clash(reading, sim):
                if reading not in alts:
                    alts.append(reading)
            else:
                uncovered.append(sc)
        return alts, uncovered

    # move the similarity only as far as needed: first try extra spellings for misreads, loosen only for the rest
    sim = max(cur_sim, floor)
    alts, uncovered = plan(sim)
    if uncovered and min(uncovered) - 0.03 >= floor:
        sim = max(0.5, min(uncovered) - 0.03)
        alts, uncovered = plan(sim)
    elif uncovered:
        notes.append("Some readings of the name are as close to the target as other text is - extra spellings "
                     "or a smaller search area have to tell them apart.")
    sim = max(0.5, min(1.0, sim))
    sim_pct = int(round(sim * 100))
    changes = []
    labels = []
    if sim_pct != int(round(cur_sim * 100)):
        labels.append(f"Similar {int(round(cur_sim * 100))}% → {sim_pct}%")
    if look != cur_look:
        labels.append(f"Look-alikes {'off → on' if look else 'on → off'}")
    why = []
    if pos:
        why.append(f"the real name read {min(pos) * 100:.0f}–{max(pos) * 100:.0f}% similar")
    if neg:
        why.append(f"other text / 'not here' up to {max(neg) * 100:.0f}%")
    if labels:
        changes.append(Change("settings", "Match settings: " + "; ".join(labels), "; ".join(why),
                              lambda q, _a, s=sim_pct, lk=look: q.update(similarity=s, lookalikes=lk)))
    if alts:
        changes.append(Change("looks", "Extra spellings: also accept " + ", ".join(f"“{a}”" for a in alts[:4]),
                              "how OCR actually read the real name (other text on screen never reads like this)",
                              lambda q, _a, a=alts[:4]: q.update(alt_texts=list(q.get("alt_texts") or []) + a)))
    # search area
    if yes_g:
        boxes = [e.guess.box for e in yes_g]
        x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
        x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
        h = max(b[3] for b in boxes)
        mx, my = max(80, x1 - x0), max(30, int(1.5 * h))
        reg = vision.clip_rect((x0 - mx, y0 - my, x1 - x0 + 2 * mx, y1 - y0 + 2 * my))
        cur = yes_g[0].frame().rect
        if reg[2] * reg[3] < 0.7 * cur[2] * cur[3]:
            win = p.get("region_mode") == "window"
            changes.append(Change("region", f"Search area: only ({reg[0]}, {reg[1]}) {reg[2]}×{reg[3]}",
                                  "the name only showed up here" + (" - note: a fixed area stops following the "
                                                                    "window if it moves" if win else ""),
                                  lambda q, _a, r=list(reg): q.update(region_mode="region", region=r), on=not win))
    after = evaluate_text(examples, p, want0 + alts[:4], look, sim, ocr)
    if progress:
        progress(1.0)
    return Report(changes, before, after, notes)


def pick_text_frames(examples, p, engine="auto", cmd="", progress=None, stop=None):
    """Guess for every click example from the words read around the click (a small area: fast)."""
    clicks = [e for e in examples if e.kind == "click"]
    for i, ex in enumerate(clicks):
        if progress:
            progress(i / max(1, len(clicks)))
        if stop is not None and stop.is_set():
            return
        best = None
        for k in range(len(ex.frames) - 1, -1, -1):          # the moment of the click first
            fr = ex.frames[k]
            img = fr.img()
            x0, y0 = max(0, ex.x - fr.rect[0] - 260), max(0, ex.y - fr.rect[1] - 70)
            sub = img[y0:ex.y - fr.rect[1] + 70, x0:ex.x - fr.rect[0] + 260]
            if sub.size == 0:
                continue
            words = []
            for variant in vision._ocr_variants(sub):
                ws = vision.ocr_words(sub, engine, cmd, variant)
                words.append([vision.OcrWord(w.text, w.conf, w.x + fr.rect[0] + x0, w.y + fr.rect[1] + y0, w.w,
                                             w.h, w.line) for w in ws])
            g = text_guess(ex, words, p)
            if g is not None and (best is None or g.score > best[1].score + 0.02):
                best = (k, g)
            if best and best[1].score >= 0.999:
                break
        if best:
            ex.chosen, ex.guess = best
        if not ex.verdict:
            ex.verdict = "yes" if ex.guess and ex.guess.score >= 0.5 else "ignore"
    if progress:
        progress(1.0)


def current_find(ex: Example, p, text: bool, assets_dir=None, engine="auto", cmd=""):
    """What the step finds on the example's chosen frame with its current settings: (box or None, score)."""
    fr = ex.frame()
    if fr is None:
        return None, 0.0
    if text:
        want = [str(p.get("text", ""))] + list(p.get("alt_texts") or [])
        h = _text_result(ocr_frame(fr, engine, cmd), want, p, bool(p.get("lookalikes")),
                         float(p.get("similarity", 100)) / 100.0)
        return ((h.x, h.y, h.w, h.h), h.similarity) if h else (None, 0.0)
    looks = [vision.template_cache.load(assets_dir, p["template"])]
    looks += [vision.template_cache.load(assets_dir, a) for a in (p.get("alt_templates") or []) if _exists(assets_dir, a)]
    c, s = _find_all_looks(fr.img(), fr.rect[:2], looks, p)
    if c is not None and s >= vision.tolerance_to_threshold(p.get("tolerance", 20)):
        return (int(c.x), int(c.y), int(c.w), int(c.h)), s
    return None, s


def box_guess(ex: Example, box, tpl, mask, p) -> Guess:
    """You drew the right box yourself: score the step's image there."""
    fr = ex.frame()
    q = dict(p, detail_check=False, color_check=False, tolerance=99,
             scale_min=round(float(p.get("scale_min", 1)) * 0.8, 3), scale_max=round(float(p.get("scale_max", 1)) * 1.25, 3))
    sub, org = _crop(fr.img(), fr.rect[:2], _pad(box, 6))
    c = (_search(sub, org, tpl, mask, q) or [None])[0]
    th, tw = tpl.shape[:2]
    scale = c.scale if c is not None else round(box[2] / float(tw), 2)
    return Guess(tuple(int(v) for v in box), float(c.confidence) if c is not None else 0.0, float(scale))


def is_trainable(step) -> bool:
    return step.type in (T.IF_IMAGE, T.FIND_IMAGE, T.IF_TEXT, T.FIND_TEXT, T.WHEN_IMAGE, T.WHEN_TEXT)


def is_text(step) -> bool:
    return step.type in (T.IF_TEXT, T.FIND_TEXT, T.WHEN_TEXT)
