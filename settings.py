"""settings.py - persistent application settings (JSON in the user's config folder)."""
from __future__ import annotations

import copy
import json
import os
import sys

DEFAULTS = {
    "hotkeys": {
        "record": "f9",       # start / stop recording
        "play": "f10",        # play / resume
        "pause": "f11",       # pause / resume
        "stop": "f12",        # emergency stop (playback and recording)
        "step": "f8",         # execute a single line
    },
    "key_backend": "directinput",   # directinput (scan codes, games) | pynput (virtual keys)
    "record_clicks": True,          # what Record captures (Record button dropdown / Settings > Recording)
    "record_mouse_moves": False,
    "record_scroll": True,
    "record_keys": True,
    "move_sample_ms": 60,
    "record_waits": True,
    "smart_record": False,          # Smart Record: screenshots around every click + review window afterwards
    "smart_fps": 8,                 # Smart Record screenshots per second (the last ~2.5 s are kept)
    "failure_snapshots": True,      # keep the screenshot + scores of every search that gave up (review later)
    "snapshot_near_misses": True,   # ... and of IF / trigger checks that only just missed
    "snapshot_review_prompt": True, # offer the review when a macro stops after misses
    "min_wait_ms": 30,
    "minimize_on_record": True,
    "minimize_on_play": False,
    "stop_on_move": False,          # stop playback when I move the mouse
    "stop_on_click": False,         # ... click (or turn the wheel)
    "stop_on_key": False,           # ... press a key (not the Macro Studio hotkeys)
    "stop_move_px": 40,             # how far the mouse must move
    "stop_grace_ms": 1000,          # not in the first moment after Play / Resume
    "fast_search": True,            # coarse-to-fine template matching
    "search_interval_ms": 100,      # delay between scans for FIND IMAGE with timeout
    "click_delay_ms": 15,           # pause between move and click (games often need it)
    "game_clicks": True,            # real mouse-move input + a 1 px nudge before each click (games notice it)
    "click_hold_ms": 60,            # how long a click holds the button (games can miss a very short one)
    "remote_enabled": False,        # serve the phone remote-control page (Playback > Remote control)
    "remote_port": 8765,
    "remote_key": "",               # secret in the phone link; made on first use
    "ocr_engine": "auto",           # auto | tesseract | easyocr
    "tesseract_cmd": "",
    "highlight_matches": True,      # flash a box around matches during playback
    "park_mouse": False,            # move the pointer off the search area while the screenshot is taken
    "check_updates": True,          # look for a new version (once a day) when the app starts
    "last_update_check": 0,
    "ask_windows": True,            # confirm which window is which each time a multi-window macro is played
    "recent_files": [],
}

HOTKEY_LABELS = {
    "record": "Start / stop recording",
    "play": "Play / resume",
    "pause": "Pause / resume",
    "stop": "Emergency stop",
    "step": "Step single line",
}


def config_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "MacroStudio")
    else:
        d = os.path.join(os.path.expanduser("~"), ".config", "macrostudio")
    os.makedirs(d, exist_ok=True)
    return d


class Settings:
    def __init__(self):
        self.data = copy.deepcopy(DEFAULTS)
        self.path = os.path.join(config_dir(), "settings.json")
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            for k, v in loaded.items():
                if k == "hotkeys" and isinstance(v, dict):
                    self.data["hotkeys"].update(v)
                else:
                    self.data[k] = v
        except (OSError, ValueError):
            pass

    def save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2)
        except OSError:
            pass

    def __getitem__(self, k):
        return self.data.get(k, DEFAULTS.get(k))

    def __setitem__(self, k, v):
        self.data[k] = v

    def get(self, k, default=None):
        return self.data.get(k, default)

    def snapshot(self) -> dict:
        return copy.deepcopy(self.data)

    def add_recent(self, path: str):
        rec = [p for p in self.data.get("recent_files", []) if os.path.normcase(p) != os.path.normcase(path)]
        rec.insert(0, path)
        self.data["recent_files"] = rec[:8]
        self.save()
