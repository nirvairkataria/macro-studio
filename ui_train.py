"""
ui_train.py - "Train this step": the badge shown while you play, and the review window afterwards.
See trainer.py for what is captured and how the suggestions are worked out.
"""
from __future__ import annotations

import html
import threading

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QListWidget,
                               QListWidgetItem, QMessageBox, QProgressBar, QPushButton, QRadioButton, QScrollArea,
                               QSplitter, QVBoxLayout, QWidget, QButtonGroup)

import trainer
import vision
from dsl import describe
from snipper import exclude_from_capture
from theme import ACCENT, GREEN, MUTED, RED, YELLOW, tool_icon
from ui_smartrec import SnapView, thumb

VIEW_W, VIEW_H = 640, 420         # the review picture shows this much around the click


# --------------------------------------------------------------------------- #
#  Badge while training
# --------------------------------------------------------------------------- #
class TrainingBadge(QWidget):
    stop_clicked = Signal()
    counts = Signal(int, int)

    def __init__(self, stop_key: str, absent_key: str = "F6"):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setStyleSheet(f"QWidget#Badge {{ background:#1b1f27; border:1px solid {ACCENT}; border-radius:10px; }}")
        w = QWidget(self)
        w.setObjectName("Badge")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(12, 6, 8, 6)
        dot = QLabel("◎")
        dot.setStyleSheet(f"color:{ACCENT}; font-size:14pt;")
        self.label = QLabel(f"Training – play normally and click the target.  {absent_key.upper()} = it shouldn't "
                            f"find anything now.  {stop_key.upper()} = done")
        self.label.setStyleSheet("font-weight:600;")
        self.count = QLabel("0 clicks · 0 not-here")
        self.count.setStyleSheet(f"color:{MUTED};")
        b = QPushButton(tool_icon("stop", 16), " Done")
        b.clicked.connect(self.stop_clicked.emit)
        for x in (dot, self.label, self.count, b):
            lay.addWidget(x)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(w)
        self.adjustSize()
        scr = QGuiApplication.primaryScreen().availableGeometry()
        self.move(scr.center().x() - self.width() // 2, scr.top() + 8)
        self.counts.connect(self._set)          # emitted from the capture thread

    def showEvent(self, e):
        super().showEvent(e)
        exclude_from_capture(self)

    def _set(self, c, a):
        self.count.setText(f"{c} click{'s' if c != 1 else ''} · {a} not-here")


# --------------------------------------------------------------------------- #
#  Background work
# --------------------------------------------------------------------------- #
class _Job(QObject):
    progress = Signal(float)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.stop = threading.Event()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.done.emit(self.fn(self.progress.emit, self.stop))
        except Exception as e:      # noqa: BLE001 - shown to the user
            if not self.stop.is_set():
                self.failed.emit(str(e) or type(e).__name__)


# --------------------------------------------------------------------------- #
#  Review window
# --------------------------------------------------------------------------- #
class TrainReviewDialog(QDialog):
    """Confirm the examples, analyse, then pick which suggested changes to apply."""

    def __init__(self, step, examples, macro, settings, parent=None, intro=None):
        super().__init__(parent)
        self.step = step
        self.p = step.params
        self.text = trainer.is_text(step)
        self.examples = [e for e in examples if e.frames]
        self.macro = macro
        self.settings = settings
        self.engine = settings.get("ocr_engine", "auto")
        self.cmd = settings.get("tesseract_cmd", "")
        self.report = None
        self.job = None
        self.cur = -1
        self.tpl = self.mask = None
        if not self.text:
            self.tpl, self.mask = vision.template_cache.load(macro.assets_dir, self.p["template"])
        self.setWindowTitle("Train step – review your examples")
        self.resize(1180, 820)

        root = QVBoxLayout(self)
        title, detail = describe(step)
        head = QLabel(f"<b>{html.escape(title)}</b> &nbsp; <span style='color:{MUTED}'>{html.escape(detail)}</span>")
        head.setWordWrap(True)
        root.addWidget(head)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color:{MUTED};")
        root.addWidget(self.hint)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(True)
        root.addWidget(self.bar)

        split = QSplitter(Qt.Horizontal)
        root.addWidget(split, 1)
        self.list = QListWidget()
        self.list.setIconSize(QSize(56, 56))
        self.list.setMinimumWidth(270)
        self.list.currentRowChanged.connect(self._show)
        split.addWidget(self.list)

        mid = QWidget()
        ml = QVBoxLayout(mid)
        ml.setContentsMargins(6, 0, 0, 0)
        self.view = SnapView()
        self.view.setMinimumSize(VIEW_W, VIEW_H)
        self.view.rect_drawn.connect(self._drawn)
        ml.addWidget(self.view, 1)
        self.legend = QLabel()
        self.legend.setWordWrap(True)
        self.legend.setTextFormat(Qt.RichText)
        ml.addWidget(self.legend)
        self.strip = QListWidget()
        self.strip.setViewMode(QListWidget.IconMode)
        self.strip.setFlow(QListWidget.LeftToRight)
        self.strip.setWrapping(False)
        self.strip.setIconSize(QSize(72, 72))
        self.strip.setFixedHeight(112)
        self.strip.currentRowChanged.connect(self._pick_frame)
        ml.addWidget(self.strip)
        vrow = QHBoxLayout()
        self.r_yes, self.r_no = QRadioButton(), QRadioButton()
        self.verdicts = QButtonGroup(self)
        for r in (self.r_yes, self.r_no):
            self.verdicts.addButton(r)
            vrow.addWidget(r)
        vrow.addStretch(1)
        self.r_yes.toggled.connect(self._verdict_changed)
        ml.addLayout(vrow)
        split.addWidget(mid)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(6, 0, 0, 0)
        self.b_analyze = QPushButton(tool_icon("test", 18), " Analyze examples")
        self.b_analyze.clicked.connect(self.analyze)
        rl.addWidget(self.b_analyze)
        self.summary = QLabel("Confirm each example on the left, then press Analyze. Nothing changes until you "
                              "apply.")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.RichText)
        rl.addWidget(self.summary)
        self.box = QWidget()
        self.box_lay = QVBoxLayout(self.box)
        self.box_lay.setContentsMargins(0, 0, 0, 0)
        self.box_lay.addStretch(1)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setWidget(self.box)
        rl.addWidget(sc, 1)
        right.setMinimumWidth(330)
        split.addWidget(right)
        split.setSizes([280, 640, 360])

        bb = QDialogButtonBox()
        self.b_apply = bb.addButton("Apply checked changes", QDialogButtonBox.AcceptRole)
        bb.addButton(QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.b_apply.setEnabled(False)
        root.addWidget(bb)
        self.checks = []

        self.hint.setText(intro or (
            "Each click you made inside the search area is an example of what this step should find "
            + ("(the words under it)" if self.text else "(the image under it)")
            + "; each F6 press is a moment it should find nothing. Your original "
            + ("text" if self.text else "image") + " is never replaced."))
        self._prepare()

    # ---------------------------------------------------------------- preparing
    def _prepare(self):
        self.list.setEnabled(False)
        self.b_analyze.setEnabled(False)
        self.bar.setFormat("Looking at your examples… %p%")
        p, ex, text = dict(self.p), self.examples, self.text
        eng, cmd, assets = self.engine, self.cmd, self.macro.assets_dir
        tpl, mask = self.tpl, self.mask

        def work(progress, stop):
            n = max(1, len(ex))
            if text:
                trainer.pick_text_frames(ex, p, eng, cmd, lambda f: progress(0.5 * f), stop)
            else:
                trainer.pick_frames(ex, tpl, mask, p)
            for i, e in enumerate(ex):
                if stop.is_set():
                    return None
                progress((0.5 if text else 0.3) + (0.5 if text else 0.7) * i / n)
                e.now = trainer.current_find(e, p, text, assets, eng, cmd)
            return True
        self._run(work, self._prepared, "Looking at your examples")

    def _prepared(self, _):
        self.bar.setFormat("Ready")
        self.bar.setValue(1000)
        self.list.setEnabled(True)
        self.b_analyze.setEnabled(True)
        self._fill_list()
        if self.examples:
            self.list.setCurrentRow(0)

    def _run(self, fn, done, what):
        # bound methods of this dialog, so the worker thread's signals are delivered on the GUI thread
        self._job_done, self._job_what = done, what
        self.job = _Job(fn)
        self.job.progress.connect(self._on_progress)
        self.job.done.connect(self._on_done)
        self.job.failed.connect(self._failed)
        self.job.start()

    def _on_progress(self, f):
        self.bar.setValue(int(1000 * max(0.0, min(1.0, f))))

    def _on_done(self, result):
        self._job_done(result)

    def _failed(self, msg):
        what = self._job_what
        self.bar.setFormat(f"{what} failed")
        self.list.setEnabled(True)
        self.b_analyze.setEnabled(True)
        QMessageBox.warning(self, "Train step", f"{what} failed: {msg}")

    # ---------------------------------------------------------------- list
    def _label(self, i, e):
        if e.kind == "absent":
            tag = "✓ should find nothing" if e.verdict == "absent" else "– ignored"
            return f"Not here #{sum(1 for x in self.examples[:i + 1] if x.kind == 'absent')}   {tag}"
        n = sum(1 for x in self.examples[:i + 1] if x.kind == "click")
        g = e.guess
        guess = (f"“{g.text}” {g.score * 100:.0f}%" if self.text else f"{g.score * 100:.0f}% alike") if g else "no guess"
        tag = "✓ target" if e.verdict == "yes" else "– ignored"
        return f"Click {n}   {tag}\n{guess}"

    def _fill_list(self):
        self.list.blockSignals(True)
        self.list.clear()
        for i, e in enumerate(self.examples):
            fr = e.frame()
            img = fr.img() if fr else None
            click = (e.x - fr.rect[0], e.y - fr.rect[1]) if fr and e.kind == "click" else None
            it = QListWidgetItem(thumb(img, click, size=56, around=140 if click else max(img.shape[:2])),
                                 self._label(i, e))
            self.list.addItem(it)
        self.list.blockSignals(False)
        if not self.examples:
            self.summary.setText("No examples were captured. Clicks only count inside the step's search area – "
                                 "use View search area in the step to check where that is.")
            self.b_analyze.setEnabled(False)

    def _refresh_item(self, i):
        if 0 <= i < self.list.count():
            self.list.item(i).setText(self._label(i, self.examples[i]))

    # ---------------------------------------------------------------- one example
    def _view_rect(self, fr, e):
        x, y, w, h = fr.rect
        if e.kind != "click":
            return 0, 0, w, h
        vw, vh = min(w, VIEW_W), min(h, VIEW_H)
        vx = max(0, min(w - vw, e.x - x - vw // 2))
        vy = max(0, min(h - vh, e.y - y - vh // 2))
        return vx, vy, vw, vh

    def _show(self, i):
        self.cur = i
        if not (0 <= i < len(self.examples)):
            return
        e = self.examples[i]
        self.strip.blockSignals(True)
        self.strip.clear()
        for f in e.frames:
            click = (e.x - f.rect[0], e.y - f.rect[1]) if e.kind == "click" else None
            it = QListWidgetItem(thumb(f.img(), click, size=72, around=180 if click else max(f.img().shape[:2])),
                                 "at the click" if abs(f.dt) < 0.05 else f"{f.dt:+.1f} s")
            self.strip.addItem(it)
        self.strip.setCurrentRow(max(0, e.chosen))
        self.strip.setVisible(len(e.frames) > 1)
        self.strip.blockSignals(False)
        self.verdicts.blockSignals(True)
        self.r_yes.blockSignals(True)
        if e.kind == "click":
            self.r_yes.setText("Yes – this is the target")
            self.r_no.setText("No – ignore this click")
            (self.r_yes if e.verdict == "yes" else self.r_no).setChecked(True)
        else:
            self.r_yes.setText("Right – the step should find nothing here")
            self.r_no.setText("Ignore this one")
            (self.r_yes if e.verdict == "absent" else self.r_no).setChecked(True)
        self.r_yes.blockSignals(False)
        self.verdicts.blockSignals(False)
        self._draw()

    def _draw(self):
        e = self.examples[self.cur]
        fr = e.frame()
        vx, vy, vw, vh = self._view_rect(fr, e)
        img = fr.img()[vy:vy + vh, vx:vx + vw]
        ox, oy = fr.rect[0] + vx, fr.rect[1] + vy

        def loc(b):
            return (b[0] - ox, b[1] - oy, b[2], b[3]) if b else None
        click = (e.x - ox, e.y - oy) if e.kind == "click" else None
        now_box, now_score = e.now if e.now else (None, 0.0)
        self.view.set_image(img, click, loc(e.guess.box) if e.guess else None, loc(now_box), color=GREEN)
        parts = []
        if e.kind == "click":
            parts.append(f"<span style='color:{RED}'>✚</span> your click")
            if e.guess:
                what = f"read “{html.escape(e.guess.text)}”" if self.text else "looks like your image"
                parts.append(f"<span style='color:{GREEN}'>■</span> what you clicked: {what} "
                             f"({e.guess.score * 100:.0f}%)")
            else:
                parts.append(f"<span style='color:{YELLOW}'>nothing like the step's "
                             f"{'text' if self.text else 'image'} near the click</span>")
        parts.append(f"<span style='color:{ACCENT}'>┅</span> " + (
            f"the step as it is now finds this ({now_score * 100:.0f}%)" if now_box else
            "the step as it is now finds nothing here"))
        if not self.text and e.kind == "click":
            parts.append(f"<span style='color:{MUTED}'>Green box wrong? Drag a box around the right thing.</span>")
        self.legend.setText("&nbsp;&nbsp; ".join(parts))

    def _pick_frame(self, k):
        e = self.examples[self.cur] if 0 <= self.cur < len(self.examples) else None
        if e is None or k < 0 or k == e.chosen:
            return
        e.chosen = k
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            if e.kind == "click":
                if self.text:
                    words = trainer.ocr_frame(e.frame(), self.engine, self.cmd)
                    e.guess = trainer.text_guess(e, words, self.p)
                else:
                    e.guess = trainer.image_guess(e, e.frame(), self.tpl, self.mask, self.p)
            e.now = trainer.current_find(e, self.p, self.text, self.macro.assets_dir, self.engine, self.cmd)
        finally:
            QGuiApplication.restoreOverrideCursor()
        self._invalidate()
        self._refresh_item(self.cur)
        self._draw()

    def _drawn(self, r):
        e = self.examples[self.cur] if 0 <= self.cur < len(self.examples) else None
        if e is None or e.kind != "click" or self.text:
            return
        fr = e.frame()
        vx, vy, _, _ = self._view_rect(fr, e)
        box = (r[0] + fr.rect[0] + vx, r[1] + fr.rect[1] + vy, r[2], r[3])
        e.guess = trainer.box_guess(e, box, self.tpl, self.mask, self.p)
        e.verdict = "yes"
        self._invalidate()
        self._show(self.cur)
        self._refresh_item(self.cur)

    def _verdict_changed(self, on):
        e = self.examples[self.cur] if 0 <= self.cur < len(self.examples) else None
        if e is None:
            return
        if e.kind == "click":
            e.verdict = "yes" if self.r_yes.isChecked() else "ignore"
            if e.verdict == "yes" and e.guess is None:
                self.legend.setText(self.legend.text() + f"<br><span style='color:{YELLOW}'>Nothing was found near "
                                    "this click, so it can't be used" + ("" if self.text else
                                                                         " – drag a box around the target") +
                                    ".</span>")
        else:
            e.verdict = "absent" if self.r_yes.isChecked() else "ignore"
        self._invalidate()
        self._refresh_item(self.cur)

    # ---------------------------------------------------------------- analysis
    def _invalidate(self):
        if self.report is not None:
            self.report = None
            self._clear_changes()
            self.summary.setText("Examples changed – press Analyze again.")
            self.b_apply.setEnabled(False)

    def _clear_changes(self):
        for c in self.checks:
            c.setParent(None)
            c.deleteLater()
        self.checks = []

    def analyze(self):
        self.list.setEnabled(False)
        self.b_analyze.setEnabled(False)
        self._clear_changes()
        self.bar.setFormat("Analyzing… %p%")
        p, ex, text = dict(self.p), self.examples, self.text
        eng, cmd, assets = self.engine, self.cmd, self.macro.assets_dir

        def work(progress, stop):
            if text:
                return trainer.analyze_text(ex, p, eng, cmd, progress, stop)
            return trainer.analyze_image(ex, assets, p, progress, stop)
        self._run(work, self._analyzed, "Analysis")

    def _analyzed(self, rep):
        self.report = rep
        self.list.setEnabled(True)
        self.b_analyze.setEnabled(True)
        self.bar.setFormat("Done")
        self.bar.setValue(1000)
        for i in range(len(self.examples)):
            self._refresh_item(i)
        b, a = rep.before, rep.after

        def line(name, d):
            bits = []
            if d["of"]:
                bits.append(f"finds the target in <b>{d['hit']}/{d['of']}</b> examples")
            if d["of_absent"]:
                bits.append(f"stays quiet on <b>{d['quiet']}/{d['of_absent']}</b> not-here screens")
            if d.get("lookalike"):
                bits.append(f"<span style='color:{YELLOW}'>{d['lookalike']} look-alike(s) found instead</span>")
            return f"<b>{name}:</b> " + (", ".join(bits) or "nothing to measure")
        txt = line("Now", b) + "<br>" + line("With all changes", a)
        if not rep.changes:
            txt += f"<br><br><span style='color:{GREEN}'>Nothing to change – the step already handles these " \
                   "examples as well as training can make it.</span>" if b == a else ""
        for n in rep.notes:
            txt += f"<br><span style='color:{MUTED}'>• {html.escape(n)}</span>"
        self.summary.setText(txt)
        for c in rep.changes:
            head, _, rest = c.label.partition(": ")      # "Title: what changes"
            cb = QCheckBox(head)
            cb.setChecked(c.on)
            cb.setStyleSheet("QCheckBox { font-weight:600; margin-top:6px; }")
            what = QLabel(html.escape(rest).replace("; ", "<br>") +
                          f"<br><span style='color:{MUTED}'>{html.escape(c.why)}</span>")
            what.setTextFormat(Qt.RichText)
            what.setWordWrap(True)
            what.setStyleSheet("margin-left:24px;")
            cb.toggled.connect(lambda on, c=c: setattr(c, "on", on))
            for w in (cb, what):
                self.box_lay.insertWidget(self.box_lay.count() - 1, w)
            self.checks += [cb, what]
        self.b_apply.setEnabled(bool(rep.changes))

    def result_params(self) -> dict | None:
        """The step's parameters with the checked changes applied (extra-look images are saved now)."""
        if self.report is None or not any(c.on for c in self.report.changes):
            return None
        import copy
        q = copy.deepcopy(self.p)
        for c in self.report.changes:
            if c.on:
                c.apply(q, self.macro.assets_dir)
        return q

    def done(self, r):
        if self.job is not None:
            self.job.stop.set()
        super().done(r)
