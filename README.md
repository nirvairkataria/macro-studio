# Macro Studio

A dark-mode Windows macro recorder and visual automation tool in the spirit of Bartels Media Macro Recorder: a
simple step list, real control flow, and a shape-masked, multi-scale image-matching engine.

## Setup (Windows 10/11)

1. Install **Python 3.10–3.13** (64-bit) from python.org and tick *"Add python.exe to PATH"*.
2. Open a terminal in this folder and create a virtual environment:

```bash
python -m venv .venv
```

```bash
.venv\Scripts\activate
```

```bash
pip install -r requirements.txt
```

3. Run it:

```bash
python main.py
```

**Games:** many games (including Wizard101) ignore input from programs that run with lower privileges than the
game. If clicks or keys don't register, start your terminal **as Administrator** and run `python main.py` from there.

**Optional OCR** (the *If text found* step): install Tesseract from
https://github.com/UB-Mannheim/tesseract/wiki and then run `pip install pytesseract`. Alternatively, run
`pip install easyocr`, which is a large download.

## Using it

| | |
|---|---|
| **Record** (F9) | Minimizes the window and records clicks, double clicks, drags, the wheel and keys (with hold time). Pauses become `Wait` steps. Press F9 again, or click *Stop* on the floating badge. |
| **Play** (F10) | Plays the macro. Use the ▾ menu to play from the selected line. *Speed* scales all waits; *Repeat* replays the whole macro (0 = forever). |
| **Pause** (F11) / **Step** (F8) | Pause or resume, or run one line at a time. |
| **Stop** (F12) | Global emergency stop, even while a game has focus. Held keys and buttons are released. |
| Add Action buttons | Insert any step after the selected line. With several lines selected, *If…* and *Repeat* wrap them. |
| List view | Drag rows to reorder them. Double-click to edit. Right-click for Duplicate, Disable, Run from here, Test step, Copy and Paste. Disabling an IF or REPEAT disables the whole block. Deleting an IF removes its ELSE/ENDIF and keeps the steps inside it. |
| Code view | The same macro as text. Valid edits update the list instantly. Syntax errors are underlined and the list stays unchanged until you fix them. *Help → Code View syntax* lists every command. |

All hotkeys can be changed under **Settings → Hotkeys**, and combos like `ctrl+shift+f12` work.

### Image steps

* **Capture**: choose *Rectangle*, *Circle*, *Diamond* or *Freeform*. The screen freezes, and you drag a shape
  on any monitor. For *Freeform*, drag a lasso or click polygon points and press Enter. Keys 1–4 switch the shape
  while capturing. The PNG is saved together with a `_mask.png`, and masked-out pixels are ignored while matching.
* **Import PNG**: an alpha channel automatically becomes the mask.
* **Scale range**: for example 0.50–1.50 in 0.05 steps, so an icon captured at one size still matches when the
  game shows it bigger or smaller.
* **Colour tolerance**: 20% means a match needs ≥ 80% confidence. *Strict colour check* also compares the average
  colour inside the mask.
* **Search region**: the whole desktop, one monitor, or a rectangle drawn on screen. A smaller region is much
  faster.
* **Test Match**: scans the screen right away, then draws a glowing box around the best hit with its confidence
  and scale.
* **Auto-Find…** (in the image step editor, or right-click an image step → *Auto-Find on screen*): checks whether
  the step will work. It sweeps the whole scale range while a big meter shows the best confidence climbing and a
  glowing box follows the best spot on screen. Afterwards it ranks every distinct candidate (click one to
  highlight it) and gives a verdict:
  * **Strong, unique match**: the target beats every other spot by a wide margin.
  * **Ambiguous**: something else on screen scores almost as high, so the macro could click the wrong thing.
    Shrink the search region or use a mask.
  * **Weak**: the best spot is low, so the image probably isn't visible, or the scale range or mask is wrong.

  It also suggests a tolerance halfway between the real target and the best false hit. *Apply + lock scale*
  additionally narrows the scale range to the size it found (±0.10×), which makes playback searches much faster.
* After a match, `Click found image` clicks its centre, with an optional offset and random radius. The variables
  `$match_x`, `$match_y`, `$match_conf`, `$match_scale` and `$found` are set.
* **Search for image** is a find-and-click step. It can keep scanning until a timeout, and then continue, stop,
  or go to a label.

Keep the Macro Studio window **off the part of the screen being searched**: put it on a second monitor, or turn
on *Settings → Playback → Minimize window while playing*. Otherwise the window can hide the target.

## Files

| File | Purpose |
|---|---|
| `main.py` | Entry point. Sets per-monitor DPI awareness so all coordinates are physical pixels. |
| `models.py` | Step and Macro data model, JSON save/load (with a `<name>_assets/` folder for images), block-structure analysis. |
| `dsl.py` | Code View language: generator, parser and the descriptions shown in the list. |
| `vision.py` | `mss` capture, multi-scale masked template matching (coarse-to-fine), pixel checks, OCR. |
| `engine.py` | `QThread` playback: IF/ELSE/ENDIF, REPEAT/BREAK, LABEL/GOTO, variables, safe expressions, input backend. |
| `recorder.py` | Global `pynput` recording and conversion into steps. |
| `snipper.py` | Multi-monitor capture overlay (shapes, region, eyedropper) and the match highlight. |
| `hotkeys.py` | Global hotkeys and key-name handling. |
| `settings.py` | Settings saved in `%APPDATA%\MacroStudio\settings.json`. |
| `ui_main.py`, `ui_dialogs.py`, `theme.py` | GUI: main window, step dialogs, dark theme and icons. |

Saving `farm.json` writes `farm.json` plus a `farm_assets/` folder with the template PNGs and masks. Keep the two
together when you copy or share a macro.
