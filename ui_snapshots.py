"""
ui_snapshots.py - review failure snapshots after playback (or any time later).

Every miss shows the screenshot that was searched, the best candidate and its scores, and asks: should this have
been accepted? The answers are kept with the snapshots. "Improve this step with my answers" turns them into
training examples (yes = the target was there, no = rightly nothing) and opens the training analysis.
"""
from __future__ import annotations

import html
import os
import time

import cv2
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QRadioButton, QSplitter, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

import snapshots
import trainer
from models import T
from theme import ACCENT, GREEN, MUTED, RED, YELLOW, step_icon, tool_icon
from ui_smartrec import SnapView

TYPE_WORD = {T.FIND_IMAGE: "Search for image", T.IF_IMAGE: "If image", T.WHEN_IMAGE: "Trigger image",
             T.FIND_TEXT: "Search for text", T.IF_TEXT: "If text", T.WHEN_TEXT: "Trigger text"}


def _pct(v):
    return f"{max(0.0, float(v)) * 100:.0f}%"


def _num(v):
    v = float(v)
    return f"{v:.0f}" if v == int(v) else f"{v:g}"


def stats_html(rec: dict) -> str:
    """The scores of one miss, in words."""
    p = rec.get("params", {})
    lines = []
    if rec.get("mode") == "text":
        lines.append(f"Looking for <b>“{html.escape(str(p.get('text', '')))}”</b> – needs "
                     f"<b>{_pct(rec.get('threshold', 1))}</b> similar"
                     + (" (look-alikes O/0, l/1 allowed)" if p.get("lookalikes") else ""))
        near = rec.get("near") or []
        if near:
            best = near[0]
            lines.append(f"Closest read: <b>“{html.escape(best[0])}”</b> = <b style='color:{YELLOW}'>"
                         f"{_pct(best[1])}</b> similar → {_pct(max(0.0, rec.get('threshold', 1) - best[1]))} short")
            if len(near) > 1:
                lines.append("Also: " + ", ".join(f"“{html.escape(n[0])}” {_pct(n[1])}" for n in near[1:4]))
        else:
            lines.append(f"<span style='color:{YELLOW}'>Nothing read looked like it</span>")
        read = " ".join(str(rec.get("ocr_text", "")).split())
        lines.append(f"<span style='color:{MUTED}'>Everything read: {html.escape(read[:220]) or '(nothing)'}</span>")
    else:
        conf, thr = float(rec.get("confidence", 0)), float(rec.get("threshold", 0.8))
        lines.append(f"Looking for <b>{html.escape(str(p.get('template', '')))}</b> – needs <b>{_pct(thr)}</b> "
                     f"(tolerance {_num(p.get('tolerance', 20))}%)")
        if rec.get("box"):
            short = max(0.0, thr - conf)
            lines.append(f"Best match: <b style='color:{YELLOW}'>{_pct(conf)}</b>"
                         + (f" → {_pct(short)} short" if short > 0 else " (but the colour check failed)"))
            bits = [f"overall shape {_pct(rec.get('overall', 0))}"]
            if rec.get("detail") is not None:
                bits.append(f"fine details {_pct(rec['detail'])}")
            bits.append("colour OK" if rec.get("color_ok", True) else f"<span style='color:{RED}'>colour differs</span>")
            bits.append(f"size {float(rec.get('scale', 1)):.2f}×")
            lines.append(" · ".join(bits))
        else:
            lines.append(f"<span style='color:{YELLOW}'>Nothing on screen looked like it</span>")
        if rec.get("note"):
            lines.append(f"<span style='color:{MUTED}'>{html.escape(rec['note'])}</span>")
    if rec.get("kind") == "near miss":
        lines.append(f"<span style='color:{MUTED}'>An IF / trigger check that only just missed (the macro went the "
                     "'not found' way)</span>")
    else:
        w = int(rec.get("waited_ms", 0))
        lines.append(f"<span style='color:{MUTED}'>Gave up after {w / 1000:.1f} s</span>" if w else
                     f"<span style='color:{MUTED}'>Looked once</span>")
    when = time.strftime("%H:%M:%S", time.localtime(rec.get("time", 0)))
    loop = f" · loop {rec['loop']}" if rec.get("loop") else ""
    lines.append(f"<span style='color:{MUTED}'>{when}{loop} · line {int(rec.get('step', 0)) + 1}</span>")
    return "<br>".join(lines)


class SnapshotReviewDialog(QDialog):
    """apply_fn(rec, params, labels) -> str | None: puts trained parameters into the macro (None = done)."""

    def __init__(self, macro, settings, parent=None, folder: str | None = None, find_step=None, apply_fn=None):
        super().__init__(parent)
        self.macro, self.settings = macro, settings
        self.find_step, self.apply_fn = find_step, apply_fn
        self.data = None
        self.folder = None
        self.rec = None
        self.setWindowTitle("Failure snapshots – review")
        self.resize(1240, 800)
        root = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Playback session"))
        self.session = QComboBox()
        self.session.setMinimumWidth(380)
        top.addWidget(self.session)
        self.b_delete = QPushButton(tool_icon("delete", 16), " Delete these snapshots")
        self.b_delete.clicked.connect(self._delete)
        top.addWidget(self.b_delete)
        top.addStretch(1)
        root.addLayout(top)
        info = QLabel("Every search that gave up while the macro ran (and every IF that only just missed) was saved "
                      "with its scores. Say whether each should have been accepted – then let the step learn from "
                      "your answers. Nothing here ran while the macro was playing.")
        info.setWordWrap(True)
        info.setStyleSheet(f"color:{MUTED};")
        root.addWidget(info)

        split = QSplitter(Qt.Horizontal)
        root.addWidget(split, 1)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumWidth(330)
        self.tree.currentItemChanged.connect(self._select)
        split.addWidget(self.tree)
        self.view = SnapView()
        self.view.setMinimumSize(560, 420)
        self.view.rect_drawn.connect(self._drawn)
        split.addWidget(self.view)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(6, 0, 0, 0)
        self.stats = QLabel()
        self.stats.setWordWrap(True)
        self.stats.setTextFormat(Qt.RichText)
        rl.addWidget(self.stats)
        q = QLabel("<b>Should this have been accepted as a match?</b>")
        q.setStyleSheet("margin-top:10px;")
        rl.addWidget(q)
        self.r_yes = QRadioButton("Yes – the target was there (the box shows it)")
        self.r_no = QRadioButton("No – it was right not to accept it")
        self.r_skip = QRadioButton("Not sure / skip")
        self.verdicts = QButtonGroup(self)
        for r in (self.r_yes, self.r_no, self.r_skip):
            self.verdicts.addButton(r)
            rl.addWidget(r)
            r.toggled.connect(self._verdict)
        self.box_hint = QLabel()
        self.box_hint.setWordWrap(True)
        self.box_hint.setStyleSheet(f"color:{MUTED};")
        rl.addWidget(self.box_hint)
        self.b_improve = QPushButton(tool_icon("train", 18), " Improve this step with my answers…")
        self.b_improve.setToolTip("Uses your yes / no answers for this step as training examples and suggests "
                                  "better settings, search area and extra looks (you choose what to apply)")
        self.b_improve.clicked.connect(self._improve)
        rl.addSpacing(12)
        rl.addWidget(self.b_improve)
        self.improve_info = QLabel()
        self.improve_info.setWordWrap(True)
        self.improve_info.setStyleSheet(f"color:{MUTED};")
        rl.addWidget(self.improve_info)
        rl.addStretch(1)
        right.setMinimumWidth(330)
        split.addWidget(right)
        split.setSizes([330, 600, 340])
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)

        self._folders = snapshots.sessions(macro.name)
        for f in self._folders:
            self.session.addItem(snapshots.session_label(f), f)
        self.session.currentIndexChanged.connect(self._load)
        if folder and folder in self._folders:
            self.session.setCurrentIndex(self._folders.index(folder))
        self._load()

    # ---------------------------------------------------------------- loading
    def _load(self, *_):
        self.tree.clear()
        self.rec = None
        self.folder = self.session.currentData()
        self.data = None
        if not self.folder:
            self.stats.setText("No failure snapshots for this macro yet. They are saved while it plays (Playback » "
                               "Save failure snapshots).")
            self._enable(False)
            self.b_delete.setEnabled(False)
            return
        try:
            self.data = snapshots.load_index(self.folder)
        except Exception as e:
            self.stats.setText(f"Can't read these snapshots: {e}")
            self._enable(False)
            return
        self.b_delete.setEnabled(True)
        groups: dict[int, list] = {}
        for r in self.data.get("records", []):
            groups.setdefault(int(r["step"]), []).append(r)
        counts = {int(k): int(v) for k, v in self.data.get("counts", {}).items()}
        first = None
        for step, recs in sorted(groups.items()):
            r0 = recs[0]
            p = r0.get("params", {})
            what = p.get("template") if r0["type"] in (T.FIND_IMAGE, T.IF_IMAGE, T.WHEN_IMAGE) else f"“{p.get('text', '')}”"
            n = counts.get(step, len(recs))
            top = QTreeWidgetItem([f"L{step + 1}  {TYPE_WORD.get(r0['type'], r0['type'])}  {what}\n"
                                   f"{n} miss{'es' if n != 1 else ''}" + (f" ({len(recs)} kept)" if n > len(recs) else "")])
            top.setIcon(0, step_icon(r0["type"]))
            top.setData(0, Qt.UserRole, ("step", step))
            self.tree.addTopLevelItem(top)
            for r in recs:
                it = QTreeWidgetItem([self._rec_label(r)])
                it.setData(0, Qt.UserRole, ("rec", r["id"]))
                top.addChild(it)
                first = first or it
            top.setExpanded(True)
        if first is not None:
            self.tree.setCurrentItem(first)
        else:
            self._enable(False)

    def _enable(self, on):
        for w in (self.r_yes, self.r_no, self.r_skip, self.b_improve):
            w.setEnabled(on)

    def _rec_label(self, r):
        score = (f"closest {_pct(r['near'][0][1])}" if r.get("near") else "nothing close") if r.get("mode") == "text" \
            else (f"best {_pct(r.get('confidence', 0))} of {_pct(r.get('threshold', 0.8))}" if r.get("box") else
                  "nothing close")
        tag = {"yes": "✓ should match", "no": "✗ rightly missed", "skip": "?"}.get(r.get("verdict", ""), "– not answered")
        return f"#{r['id']}  {time.strftime('%H:%M:%S', time.localtime(r.get('time', 0)))}  {score}   {tag}"

    def _record(self, rid):
        return next((r for r in self.data.get("records", []) if r["id"] == rid), None)

    def _box_of(self, r):
        if r.get("user_box"):
            return r["user_box"]
        if r.get("mode") == "text":
            n = r.get("near") or []
            return n[0][2:6] if n else None
        return r.get("box")

    # ---------------------------------------------------------------- one record
    def _select(self, item, _prev=None):
        if item is None:
            return
        kind, val = item.data(0, Qt.UserRole)
        if kind == "step":
            if item.childCount():
                self.tree.setCurrentItem(item.child(0))
            return
        r = self._record(val)
        self.rec = r
        if r is None:
            return
        self._enable(True)
        img = cv2.imread(os.path.join(self.folder, r["file"]))
        rx, ry = r["rect"][:2]
        box = self._box_of(r)
        local = (box[0] - rx, box[1] - ry, box[2], box[3]) if box else None
        self.view.set_image(img, None, local, None, color=GREEN if r.get("verdict") == "yes" else YELLOW)
        self.stats.setText(stats_html(r))
        for b in (self.r_yes, self.r_no, self.r_skip):
            b.blockSignals(True)
        {"yes": self.r_yes, "no": self.r_no}.get(r.get("verdict", ""), self.r_skip).setChecked(True)
        if not r.get("verdict"):
            self.verdicts.setExclusive(False)
            self.r_skip.setChecked(False)
            self.verdicts.setExclusive(True)
        for b in (self.r_yes, self.r_no, self.r_skip):
            b.blockSignals(False)
        self.box_hint.setText(("The box is the best candidate. " if box else "") +
                              "If the real target is somewhere else, drag a box around it on the picture.")
        self._update_improve()

    def _verdict(self, on):
        if not on or self.rec is None:
            return
        v = "yes" if self.r_yes.isChecked() else "no" if self.r_no.isChecked() else "skip"
        if self.rec.get("verdict") == v:
            return
        self.rec["verdict"] = v
        self._save()
        it = self.tree.currentItem()
        if it is not None:
            it.setText(0, self._rec_label(self.rec))
        if v == "yes" and not self._box_of(self.rec):
            self.box_hint.setText(f"<span style='color:{YELLOW}'>Drag a box around the target on the picture so "
                                  "the step can learn what it looked like.</span>")
        self._update_improve()
        self.view.box_color = self.view.box_color.__class__(GREEN if v == "yes" else YELLOW)
        self.view.update()

    def _drawn(self, r):
        if self.rec is None:
            return
        rx, ry = self.rec["rect"][:2]
        self.rec["user_box"] = [int(r[0] + rx), int(r[1] + ry), int(r[2]), int(r[3])]
        self.rec["verdict"] = "yes"
        self._save()
        it = self.tree.currentItem()
        if it is not None:
            it.setText(0, self._rec_label(self.rec))
        self._select(it)

    def _save(self):
        try:
            snapshots.save_index(self.folder, self.data)
        except Exception as e:
            QMessageBox.warning(self, "Failure snapshots", f"Couldn't save your answer: {e}")

    # ---------------------------------------------------------------- improve
    def _step_recs(self):
        if self.rec is None:
            return []
        return [r for r in self.data.get("records", []) if r["step"] == self.rec["step"]]

    def _update_improve(self):
        recs = self._step_recs()
        yes = sum(1 for r in recs if r.get("verdict") == "yes" and self._box_of(r))
        no = sum(1 for r in recs if r.get("verdict") == "no")
        self.b_improve.setEnabled(bool(yes or no) and self.apply_fn is not None)
        self.improve_info.setText(f"This step: {yes} should-have-matched, {no} rightly-missed answer"
                                  f"{'s' if yes + no != 1 else ''}. Answer a few, then improve it.")

    def _improve(self):
        recs = self._step_recs()
        if not recs or self.find_step is None:
            return
        row = self.find_step(recs[0])
        if row is None:
            QMessageBox.information(self, "Improve step", "That step isn't in the macro any more (or was changed "
                                    "too much to recognise).")
            return
        step = self.macro.steps[row]
        if not trainer.is_trainable(step):
            return
        if any("{$" in str(step.params.get(k, "")) for k in ("template", "text")):
            QMessageBox.information(self, "Improve step", "This step's image / text name uses a variable, so it "
                                    "can't be trained directly.")
            return
        examples = []
        for r in recs:
            v = r.get("verdict")
            if v not in ("yes", "no"):
                continue
            try:
                with open(os.path.join(self.folder, r["file"]), "rb") as fh:
                    png = fh.read()
            except OSError:
                continue
            fr = trainer.Frame(0.0, tuple(r["rect"]), png)
            if v == "yes":
                box = self._box_of(r)
                if not box:
                    continue
                e = trainer.Example("click", r.get("time", 0), int(box[0] + box[2] / 2), int(box[1] + box[3] / 2),
                                    frames=[fr], chosen=0, verdict="yes")
            else:
                e = trainer.Example("absent", r.get("time", 0), frames=[fr], chosen=0, verdict="absent")
            examples.append(e)
        if not examples:
            return
        from ui_train import TrainReviewDialog
        dlg = TrainReviewDialog(step.clone(), examples, self.macro, self.settings, self,
                                intro="These are the misses you answered: “should have matched” ones are examples of "
                                      "the target, “rightly missed” ones are screens where it should find nothing. "
                                      "Your original image / text is never replaced.")
        if not dlg.exec():
            return
        new = dlg.result_params()
        if new is None:
            return
        msg = self.apply_fn(row, new, [c.label for c in dlg.report.changes if c.on])
        if msg:
            QMessageBox.information(self, "Improve step", msg)
        else:
            self.improve_info.setText(f"<span style='color:{GREEN}'>Step {row + 1} updated.</span> Play again to "
                                      "see the difference – Undo reverts it.")

    def _delete(self):
        if not self.folder:
            return
        if QMessageBox.question(self, "Delete snapshots", "Delete the snapshots of this playback session?") \
                != QMessageBox.Yes:
            return
        snapshots.delete_session(self.folder)
        i = self.session.currentIndex()
        self.session.removeItem(i)
        if self.session.count() == 0:
            self._load()
