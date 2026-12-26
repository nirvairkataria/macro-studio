"""
snapshots.py - failure snapshots.

While a macro plays, every search that gives up (and every IF that only just missed) hands its screenshot and
scores to a SnapshotSession. A background thread saves them, so playback never waits for disk or PNG encoding.
Nothing is shown while the macro runs: you look at them after you stop it (or any time later) in the review
window (ui_snapshots.py), where you say whether each one should have been accepted.

Layout:  <settings folder>/snapshots/<macro name>/<YYYYmmdd-HHMMSS>/index.json + 0001.png ...
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import threading
import time

import cv2

PER_STEP = 10            # pictures kept per step per session (the rest are only counted)
PER_SESSION = 300
KEEP_SESSIONS = 15       # older sessions of the same macro are deleted


def root_dir() -> str:
    from settings import config_dir
    return os.path.join(config_dir(), "snapshots")


def macro_dir(macro_name: str) -> str:
    safe = re.sub(r"[^\w\-. ]+", "_", macro_name or "Untitled").strip() or "Untitled"
    return os.path.join(root_dir(), safe)


class SnapshotSession:
    """One playback. add() is called from the playback thread and returns at once."""

    def __init__(self, macro_name: str, macro_path: str | None = None):
        self.dir = os.path.join(macro_dir(macro_name), time.strftime("%Y%m%d-%H%M%S"))
        self.macro_name = macro_name
        self.macro_path = macro_path
        self.records: list[dict] = []
        self.counts: dict[int, int] = {}       # step -> failures seen (also beyond PER_STEP)
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._writer, name="snapshots", daemon=True)
        self._thread.start()
        self.started = time.time()

    def add(self, rec: dict, img) -> None:
        with self._lock:
            n = self.counts.get(rec["step"], 0) + 1
            self.counts[rec["step"]] = n
            keep = n <= PER_STEP and len(self.records) < PER_SESSION
            if keep:
                rec = dict(rec, id=len(self.records) + 1, file=f"{len(self.records) + 1:04d}.png", verdict="")
                self.records.append(rec)
        if keep:
            self._q.put((rec, img))
        else:
            self._q.put((None, None))          # just rewrite the counts

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def close(self, timeout=10.0) -> None:
        self._q.put(("stop", None))
        self._thread.join(timeout)

    def _writer(self):
        made = False
        while True:
            rec, img = self._q.get()
            if rec == "stop":
                break
            try:
                if not made:
                    os.makedirs(self.dir, exist_ok=True)
                    made = True
                    _prune(os.path.dirname(self.dir))
                if rec is not None and img is not None:
                    cv2.imwrite(os.path.join(self.dir, rec["file"]), img, [cv2.IMWRITE_PNG_COMPRESSION, 3])
                if self._q.empty():
                    self._write_index()
            except Exception:
                pass                                 # a full disk must not stop the macro
        if made:
            try:
                self._write_index()
            except Exception:
                pass

    def _write_index(self):
        with self._lock:
            data = dict(macro=self.macro_name, macro_path=self.macro_path, started=self.started,
                        counts={str(k): v for k, v in self.counts.items()}, records=list(self.records))
        save_index(self.dir, data)


def save_index(folder: str, data: dict) -> None:
    tmp = os.path.join(folder, "index.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, os.path.join(folder, "index.json"))


def load_index(folder: str) -> dict:
    with open(os.path.join(folder, "index.json"), encoding="utf-8") as fh:
        return json.load(fh)


def sessions(macro_name: str) -> list[str]:
    """Session folders of a macro, newest first."""
    d = macro_dir(macro_name)
    try:
        out = [os.path.join(d, f) for f in os.listdir(d) if os.path.exists(os.path.join(d, f, "index.json"))]
    except OSError:
        return []
    return sorted(out, reverse=True)


def session_label(folder: str) -> str:
    try:
        data = load_index(folder)
    except Exception:
        return os.path.basename(folder)
    t = time.strftime("%d %b %H:%M:%S", time.localtime(data.get("started", 0)))
    recs = data.get("records", [])
    answered = sum(1 for r in recs if r.get("verdict"))
    total = sum(int(v) for v in data.get("counts", {}).values())
    return f"{t} – {total} miss{'es' if total != 1 else ''}" + (f" ({answered}/{len(recs)} answered)" if recs else "")


def delete_session(folder: str) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def _prune(folder: str):
    try:
        subs = sorted(f for f in os.listdir(folder) if os.path.isdir(os.path.join(folder, f)))
    except OSError:
        return
    for f in subs[:-KEEP_SESSIONS]:
        shutil.rmtree(os.path.join(folder, f), ignore_errors=True)
