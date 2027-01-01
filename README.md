# Macro Studio

A dark-mode Windows macro recorder and visual automation tool in the spirit of Bartels Media Macro Recorder: a
simple step list, real control flow, and a shape-masked, multi-scale image-matching engine.

## Install and update (Windows 10/11)

1. Download **[MacroStudio-Setup.bat](https://github.com/nirvairkataria/macro-studio/blob/main/install/MacroStudio-Setup.bat)**:
   on that page, click the *Download raw file* button (↓).
2. Double-click it. If Windows shows *"Windows protected your PC"*, click *More info → Run anyway*.

It installs Python 3.12 if you don't have it (for your account only, no admin needed). It also downloads Macro
Studio, installs its packages and adds **Macro Studio** to the Start menu and desktop. It also installs
**Tesseract OCR**, the text recognition that *Search for text* and *If text* steps use. It installs it with winget,
or with the official installer from [UB-Mannheim/tesseract](https://github.com/UB-Mannheim/tesseract/releases)
if winget isn't available. Tesseract installs into Program Files, so Windows asks for permission once; click *Yes*.
If you click *No*, or the install fails, Macro Studio still installs normally and only the text steps are missing.
Updates won't try again after that. Add OCR at any time with **Settings → OCR → Install / repair OCR**; that tab also
shows whether OCR is ready. To skip OCR completely, run the setup with `-Ocr no`.

**Updating:** use *Help → Check for updates…*. The app also checks once a day by itself and shows an *Update
available* button in the status bar. Click it, read the list of changes, and choose *Update now*. The app closes,
updates and restarts itself. You can also run *Update Macro Studio* from the Start menu, or run the same
`MacroStudio-Setup.bat` again.

**Your macros are safe during updates.** They live in **Documents\Macro Studio**, which the updater never
touches. Save and Open dialogs start there. Settings stay in `%APPDATA%\MacroStudio`. Only the program folder
(`%LOCALAPPDATA%\MacroStudio\app`) is replaced, and a few more safety nets apply:

* The previous version is kept (`app.previous`). If the new one fails to install or fails its start-up check,
  it is put back automatically.
* Files of yours found in the program folder (for example a macro saved there) are copied to
  *Documents\Macro Studio\Recovered from program folder* first.
* Python packages are only reinstalled when `requirements.txt` changed, so most updates take seconds.

### Manual setup (developers)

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

A copy set up this way updates with `git pull`.

**Games:** many games (including Wizard101) ignore input from programs that run with lower privileges than the
game. If clicks or keys don't register, right-click the *Macro Studio* shortcut, choose *Properties → Advanced*,
tick *Run as administrator*, and start it again. For a manual setup, start your terminal as Administrator instead.

**OCR** (the *Search for text* and *If text found* steps): `pytesseract` is in `requirements.txt`, but the Tesseract
program has to be installed separately. Run `winget install -e --id UB-Mannheim.TesseractOCR`, or use the
installer from https://github.com/UB-Mannheim/tesseract/wiki. *Settings → OCR* shows whether it was found.
Alternatively, run `pip install easyocr`, which is a large download.

## Using it

| | |
|---|---|
| **Record** (F9) | Minimizes the window and records clicks, double clicks, drags, the wheel and keys (with hold time). Pauses become `Wait` steps. Press F9 again, or click *Stop* on the floating badge. The ▾ arrow next to *Record* chooses what is recorded: mouse clicks, mouse movement, the wheel, the keyboard and pause waits, each on or off, plus presets such as *Clicks only* and *Keys only*. |
| **Play** (F10) | Plays the macro. While it plays the button turns into **Pause** (F11), and then into **Resume**. Use the ▾ menu to play from the selected line. *Speed* scales all waits; *Repeat* replays the whole macro (0 = forever). |
| **Options** (under Speed and Repeat) | *When playback ends:* do nothing, close Macro Studio, lock the computer, log off, sleep, hibernate, shut down or restart. A 30-second countdown with *Cancel* and *Do it now* appears first. The button turns yellow and names the choice, for example *Then: Shut down*. By default it only happens when the macro runs to the end. Tick *Also after Stop or an error* to include those too. The choice resets to *Do nothing* each time Macro Studio starts. |
| **Step** (F8) | Run one line at a time. |
| **Stop** (F12) | Global emergency stop, even while a game has focus. Held keys and buttons are released. |
| Add Action buttons | Insert any step after the selected line. With several lines selected, *If…* and *Repeat* wrap them. |
| List view | Drag rows to reorder them. Double-click to edit. Double-click the *Comment* cell (or a comment line's text) to type the comment right there; Enter saves, Esc cancels. Right-click for Duplicate, Disable, Run from here, Test step, Copy and Paste. Disabling an IF or REPEAT disables the whole block. Deleting an IF removes its ELSE/ENDIF and keeps the steps inside it. |
| Code view | The same macro as text. Valid edits update the list instantly. Syntax errors are underlined and the list stays unchanged until you fix them. *Help → Code View syntax* lists every command. |

All hotkeys can be changed under **Settings → Hotkeys**, and combos like `ctrl+shift+f12` work. The *Playback*
menu and the button tooltips show the current hotkey for each command.

**Mouse move steps:** *Pick on screen* takes a point when you click. Click and drag instead to record the
movement itself; it plays back along the same path at the same speed. Change *Playback time* to make it faster
or slower, or press *Clear path* to go back to a straight move.

**Waits** show milliseconds plus seconds in the list, for example `5250 ms / 5.25 s`.

### Smart Record (turn recorded clicks into image or text searches)
Tick **Smart Record** in the ▾ menu next to *Record*. Record as usual. While you record, Macro Studio keeps
screenshots of the monitor under the mouse from up to 2 seconds before every click (plus one just after it).
When you stop, a review window lists every click with those snapshots:

* **Click the recorded spot**: plays back exactly as recorded (the default).
* **Image search**: finds the thing you clicked, even if it moved. The box is detected for you (*Detected
  shape* follows the outline of the button, card or icon; *Same-colour area* takes a flat-coloured tile) or you
  pick *Small / Medium / Large*, or drag on the picture to draw your own. Pick an earlier snapshot when the
  button looked different while the mouse was on it (hover glow, zoomed card). It tells you whether the box is
  unique on the screen or looks like several places. The click lands where you clicked inside the box.
* **Text search (OCR)**: the words under the click are read for you (edit them if a letter is wrong), with
  *Similar* (80% by default) and *look-alikes* (O/0, l/1/I) allowed. The search area suggested around the text
  is shown dotted yellow on the picture.

For each converted click choose where to search (*the monitor it was clicked on* by default, the suggested text
area, an area around the click, a named window or the whole desktop), the button, **Hover on it, then click**
(150 ms, for games that ignore a click right after the mouse jumps) or **Click right away**, how long to wait, and
what to do if it isn't found. The choice at the bottom (*click the recorded spot instead*, *stop the macro* or
*skip the click*) is asked before you finish and applies to every click left on *Use the choice at the bottom*.
*Use these playback settings for all* copies the current click's settings to the others. *Keep all as plain
clicks* closes without converting anything.

Search steps have two options for this (usable in any macro): **Hover first** (`Hover: 150ms`) and **If not
found → Click a fixed spot instead** (`OnFail: Click (812, 440)`).

### Training a step (make an existing image / text search more reliable)
Right-click a *Find Image*, *If Image*, *Find Text* or *If Text* step and choose **Train this step…** (also in the
*Edit* menu). The macro does **not** run; you play the game yourself:

* **Click the thing the step should find**, as you normally would. Every click inside the step's search area is
  an example. Screenshots from up to 1.6 s before the click are kept, so a hover glow or a zoomed card doesn't
  spoil it. Clicks elsewhere are ignored.
* Press **F6** when the step should find **nothing** right now (the card is greyed out, the name isn't there,
  a different enemy…).
* Press the Stop hotkey (**F12**) or *Done* on the badge when you're finished.

A review window then shows each example with your click (red cross), what it thinks you clicked (green box:
the part that looks like the step's image, or the words read under the click) and what the step finds now
(blue dashed). Mark each one *Yes – this is the target* or *No – ignore*. For images you can pick another
snapshot or drag a box if the guess is wrong. **Analyze** then suggests changes. Each change is explained and
has a checkbox, with a before/after count (*finds the target in 2/5 examples → 5/5, stays quiet on 3/3
not-here screens*):

* **Match settings**: tolerance, scale range and colour / detail checks for images; *Similar* and
  *look-alikes* for text. They only move as far as your examples need, and never so far that a not-here
  screen would match.
* **Search area**: only where the target actually appeared. This is off by default for window searches,
  because a fixed area doesn't follow a window that moves.
* **Extra looks**: for images, pictures of the target as it really looked when your image didn't match it.
  They are saved next to the original. For text, the spellings OCR actually produced (e.g. `L0GAN`, `LOGAM`).
  Extra looks are only added if they don't also match a not-here screen.

Your original image or text is never replaced: playback tries it first, and the extra looks only when it
isn't found (`Also: ("card_look2.png")` / `Also: ("L0GAN")` in Code View). The image editor's *Clear extra
looks* button removes them. *Undo* reverts a training.

### The green match highlight is never read as screen text

The box and label shown around a match (*Flash a box around images found*) are kept out of Macro Studio's own
screenshots where Windows allows it, and text searches and READ always ignore the label's spot – so a search
right after a match can't find and click the label ("Pass") instead of the real button.

### Watch and control it from your phone

**Playback ▸ Remote control (phone)…** → tick *Let my phone control Macro Studio* and scan the QR code with your
phone (same Wi-Fi as the PC). The page shows the macro with the running line highlighted, the live log and the
variables, with **Play / Pause / Stop** – tap a line for **Play from line N** (if the macro is running it is stopped
first). Nothing to install: use the browser's *Add to Home screen* to open it like an app.

* The link holds a secret key; only requests with it are answered. **New key** locks out old links.
* The first time, Windows may ask whether Python may use the network – allow *Private networks*.
* Problems that would show a dialog on the PC when playing (e.g. an area that was never drawn) are written to the
  log instead, so you see them on the phone.
* Away from home: install [Tailscale](https://tailscale.com) on the PC and the phone and open the link with the PC's
  Tailscale address.

### Clicks a game doesn't notice

Some games ignore a click right after the pointer jumps onto a button, or a click shorter than one frame. With
**Settings ▸ Playback ▸ Game-friendly clicks** (on by default) the pointer is moved with real mouse input, nudged by
one pixel just before each click, and the button is held for the **Click hold time** (60 ms). If a game still
misses clicks, raise the hold time to 100–150 ms or the *Delay between move and click*.

### Stop when I touch the mouse or keyboard

**Playback ▸ Stop playback when I…** (or **Settings ▸ Playback**): stop the macro as soon as *you* move the
mouse (more than 40 px by default), click / turn the wheel, or press a key. Only your own input counts –
Windows marks what the macro does as program input, so its own moves, clicks and keys never stop it. Your
Macro Studio hotkeys and clicks on Macro Studio's own window don't count either, nothing counts in the first
second after Play / Resume, and it is not used while paused or stepping.

### Failure snapshots (why didn't it find it?)

While a macro plays, every search that gives up – and every IF / trigger check that only *just* missed – is saved
with its screenshot and scores. It happens in the background and never slows the macro or interrupts it.
When the macro stops you get one question: **Review now / Later / Don't ask again**
(or open them any time: **Playback ▸ Review failure snapshots…**).

The review window groups the misses by step. For each one it shows the searched area with the best candidate
boxed, and the numbers: *best match 71 % – needed 80 % → 9 % short*, overall shape / fine details / colour / size
for images, or *closest read "L0GAN" = 83 % similar* for text. Answer **should this have been accepted?**
(drag a box if the target was somewhere else), then press **Improve this step with my answers…** – your
answers become training examples and the usual training review suggests better settings, search area or
extra looks. The last 15 playbacks of each macro are kept; turn saving off in the Playback menu.

### Subroutines (SUB … END SUB, CALL)

```
CALL cast_card ($card = "tempest.png", $win = "Storm")
...
SUB cast_card
    FIND IMAGE "{$card}" [Window: "{$win}", Timeout: 10s]
    IF $found == 0
        RETURN
    ENDIF
    ...
END SUB
```

A subroutine only runs when it is called, then the macro carries on after the CALL. Values passed with the call
are normal variables and can be used inside names: `"{$card}"`, `Window: "{$win}"`. Labels and GOTO still work
inside a subroutine (a GOTO to a label outside it leaves it). **Right-click a LABEL ▸ Turn into a subroutine…**
converts the steps under it – up to the next label, the end of the macro or a line you choose – leaves a CALL
where they were, and can change the `GOTO : label` lines elsewhere into CALLs. Select steps and right-click to
turn exactly those into one.

### Triggers (WHENEVER this appears)

```
WHEN IMAGE FOUND "return_button.png" [Region: (0,0,800,600), Every: 2s, After: Goto main, Cooldown: 5s]
    FIND IMAGE "return_button.png" [Then: Click Left, Timeout: Once]
END WHEN
```

A trigger is watched in the background the whole time the macro runs, wherever the macro is – in a loop, in a
long wait, waiting for another image. When it is seen, its steps run straight away (between two steps or during a
wait), and then the macro **carries on**, **restarts**, **goes to a label** or **stops**. Use it for anything
that can pop up at any time and would otherwise leave the macro stuck: a disconnect dialog, a "battle over"
screen, a level-up window. `WHEN … NOT FOUND` fires when something disappears.

### Check the click worked (Verify) and Wait till still

Search steps have **Check the click worked**: after clicking, check that the thing disappeared, that the spot
changed, or that another image appeared / disappeared – and if not, find it again and click again (up to N times).
If it still didn't work it counts as *not found* (your stop / goto / continue choice) and `$verified` is 0.
**Wait till still** waits after moving onto the target until it stops moving (cards that zoom in on hover)
before clicking. **Wait ▸ Wait until the screen is still** (`WAIT STILL`) waits until an area stops changing –
faster and more reliable than a fixed wait after an animation.

### Reading arrow directions (dance / rhythm games)

**Insert ▸ Image ▸ Read arrow direction** (`READ ARROW $dir [Color: Yellow, Region: (x,y,w,h)]`) looks at an
area and sets `$dir` to `left`, `right`, `up` or `down` – or empty with `$found = 0` when no arrow is there.
It needs no captured picture: it finds the most strongly coloured shape and tells the tip from the tail, so the
arrow's size and brightness don't matter, and arrows of another colour (e.g. green ones while you repeat a
sequence) are ignored. One reading takes a millisecond or two. The editor shows a live preview with the
colour strength it sees – lower **Strength** for faint arrows, raise it if nearby gold or beige counts.

### Timing and text in variables

`now()` is a clock in milliseconds, for "keep doing this for 5 seconds":
`SET $t0 = now()` … `SET $passed = now() - $t0` … `IF $passed < 5000`. `char($s, 2)` is the 2nd letter of
`$s` and `mid($s, 2, 3)` three letters from the 2nd – handy for remembering a sequence as text
(`SET $seq = $seq + "L"`) and playing it back one letter at a time.

### Several game windows (dual-boxing)

A macro can control several windows, even two copies of the same game with the same title.

* **Focus window** (*Insert → Misc*) brings a named window to the front, like clicking its taskbar button. You
  choose the names yourself, for example `Storm` and `Death`.
* An image or text search can be limited to one window: *Search region → Window*. Use this whenever both
  windows show the same thing (HP globes, Pass button, spellbook), or a search could find it in the wrong window.
* When you press **Play**, Macro Studio asks which real window each name means. Press *Pick*: every open program
  window is outlined in its own colour on a still picture of the screen, and listed with a dot of the same colour
  (minimized windows have a hollow grey dot). Point at a window to highlight it, then click it, or double-click it in
  the list. Windows already chosen for another name are tagged, for example `[now Storm]`. Drag the list by its
  title if it covers something, and press Esc to cancel. Each chosen window is outlined with its name so you can
  check, and *Swap* switches two of them. Windows
  are remembered by their Windows ID, which is different for every open window, so identical copies are never
  confused. Untick *Ask me every time* to skip the question while the same windows stay open.
* *Pick* leaves out overlays that cover the screen without being real windows: NVIDIA (GeForce / NVIDIA App),
  Xbox Game Bar, click-through and invisible windows, plus the desktop and taskbar.
* Keep the windows side by side, not overlapping: searches read the screen, so a covered window can't be seen.
* Code view: `FOCUS WINDOW "Storm"` and `Region: Window "Storm"`.

While a Mouse or *If pixel color* step is open for editing, a small **red crosshair** sits on screen exactly
where it will click or look. It follows the X / Y boxes as you change them and disappears when you close the
dialog or tick *Current mouse position*.

### Moving a macro to another monitor

**File → Copy for another monitor…** saves a copy of the macro for a different monitor. Choose the monitor it was
made on and the one it should run on, from the lists or with *Click on screen…*. Clicking anywhere on a monitor
uses that monitor's top-left corner, so you don't have to hit the exact corner pixel. Every fixed screen position
moves by the distance between the two corners: clicks, moves, recorded paths, pixel checks, custom search and read
areas, and *Monitor N* regions. Searches limited to a named window, offsets and *Click found image* already follow
what they find, so they stay as they are. The copy is saved next to the original as `<name>_<x>x<y>.json` (for
example `Farm_1920x0.json`) with its images, and the original is not changed.

* If the monitors have different resolutions, *Also stretch positions* scales positions and areas to the new size.
  Use it only when the game fills the screen the same way on both.
* Untick *A click on screen means that monitor's top-left corner* to use the exact point you click instead, for
  example the same corner of a game window in its old and new place.

### Find and replace

**Ctrl+F** opens a find bar under the Code View (from the list view too), **Ctrl+H** adds Replace. Enter or F3
goes to the next match, Shift+Enter or Shift+F3 to the previous one, Esc closes it. *Replace all* is undone with
a single Ctrl+Z.

### Examples

*Help → Examples* (shown when the app comes with examples) copies an example into
*Documents\Macro Studio\Examples* and opens it. An existing copy is opened as it is, so your images and changes
are never overwritten.

### Image steps

* **Capture**: choose *Rectangle*, *Circle*, *Diamond* or *Freeform*. The screen freezes, and you drag a shape
  on any monitor. For *Freeform*, drag a lasso or click polygon points and press Enter. Keys 1–4 switch the shape
  while capturing. The PNG is saved together with a `_mask.png`, and masked-out pixels are ignored while matching.
* **Import PNG**: an alpha channel automatically becomes the mask.
* **Scale range**: for example 0.50–1.50 in 0.05 steps, so an icon captured at one size still matches when the
  game shows it bigger or smaller.
* **Colour tolerance**: 20% means a match needs ≥ 80% confidence. *Strict colour check* also compares the average
  colour inside the mask.
* **Detail check (reject look-alikes)**, on by default: after a candidate is found, it is straightened to the
  template's size and angle and compared area by area. The same button with a different letter, number or
  symbol is rejected even when the overall shape matches well. On a test screen, the same game font reading
  *L0GAN*, *SLOGAN* or *LOGANS* scored 92–96% overall but was rejected (below 50%), while the real *LOGAN* scored
  100%. Two enchantments of the same spell card scored 100% vs ≤ 2%, and the same card with one damage digit
  changed scored ≤ 62%. When the target is shown smaller than it was captured, the comparison uses the detail
  the screen can actually show, so shrunken cards still score above 90%.
  Rendering noise doesn't count against a match. Sub-pixel shifts, ±4% size, a slight tilt, brightness or tint
  changes, blur, JPEG artefacts, background showing through rounded corners and a hover glow on the outline all
  scored 84–99% on a card test.
  Keep the part that matters a few pixels inside your capture: a thin band along the outline is ignored.
* **Games that draw their own mouse pointer**: Windows screenshots don't include the normal pointer. If a game
  draws its own, or highlights whatever the pointer is over, turn on *Settings → Playback → Move the mouse off
  the search area while taking the screenshot*.
* **Mode / Rotation**:
  * *Template* (default) compares pixels, works for every image and tolerates about ±10° of rotation even at 0.
    Set *Rotation ± N°* to search tilted copies too. Up to ±30° takes about 1.5 s on a 1600×1000 area; ±180° takes
    about 3 s. A smaller search region speeds both up.
  * *Features* matches distinctive points, so it finds the image at **any angle** in about 0.2 s. It needs an
    image with some detail (edges, corners, text) and refuses flat ones. *Perspective / skew* additionally
    accepts the image seen at an angle.
  * Every mode goes through the same detail check, so the looser search does not mean more false clicks.
* **Search region**: the whole desktop, one monitor, or a rectangle drawn on screen. A smaller region is much
  faster. **View region** outlines on screen, for 3 s, exactly the area the step will search (for *Window*, the
  window chosen at the last Play).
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
* **Search for image** is a find-and-click step. It keeps scanning for up to **120 seconds** by default (set in
  seconds, with *10s*, *30s*, *120s* and *Once* buttons), and then continues, stops, or goes to a label.

### Text steps (OCR)

**Search for text** reads the screen (or a region), finds the words you typed and can click them. Like *Search
for image*, it can click, double-click or just move there, with an offset or random radius, wait up to a timeout,
and continue, stop or go to a label if the text is missing. *Click found image* and `$match_x/$match_y` work
after it too. **If text found / NOT found** uses the same matching as a condition.

It is strict by default, so text in the same font with different content is not clicked:

* **Whole words only**: `LOGAN` matches the word LOGAN, never SLOGAN or LOGANS.
* **Similarity 100%**: every letter must match, so LOGIN and HOGAN are rejected. Lower it only if the OCR keeps
  misreading one letter of a stylised font (at 80%, LOGAN would also accept LOGIN).
* **Case sensitive** is off, so all-caps game text matches `logan` too.
* *Treat O/0, I/1/l, S/5, B/8 as equal* is off by default. It helps with fonts the OCR misreads.
* *Use match #* picks the Nth place when the text appears more than once (reading order). The log notes when there
  were several, and lists similar words it ignored.

**Limitation:** OCR reads letters, not pixels. In fonts where two strings look almost the same, such as `L0GAN`
with a zero versus `LOGAN`, it may read both the same way. When that matters, capture the word as an **image**
instead: the detail check tells them apart.

#### Reading a number (health, mana, gold…)

**Read number / text** (*Image/OCR* menu) reads a small area into a variable, so the macro can act on the value:

```
READ NUMBER $hp [Region: (1500,900,120,40)]
IF $found == 1
    IF $hp < 2500
        CLICK LEFT (1520, 1000) ; potion
    ENDIF
ENDIF
```

Draw a tight box around just the number; the editor reads it as soon as you finish and shows what it got. Game
numbers usually have a coloured fill and an outline on a busy background, so several cleaned-up copies are read and
must agree. If they don't (an animation, a damage number flying over it), it looks again (*Tries*, default 3). If
it still can't tell, `$found` is 0 and the variable keeps its previous value. It never guesses, so check `$found`
before acting on the number. *Read text* stores the words instead (also in `$ocr_text`).

Double-click a Read number step to see what it is tracking. The editor shows the area and the value read **live**,
about once a second, plus every *If variable* check in the macro that uses it, worked out with that value, for
example `L20 IF $storm_hp < $storm_potion_at` → `3512 < 4000 → YES (then: Storm HP 3512 - potion)`. Untick
*Live* to stop, or press *Read now* to read once and note it in the log. Macro Studio's own windows are kept out
of the picture. The preview shows the screen as it is, so bring the game to the front if another window covers it.

Keep the Macro Studio window **off the part of the screen being searched**: put it on a second monitor, or turn
on *Settings → Playback → Minimize window while playing*. Otherwise the window can hide the target.

## Importing from Macro Recorder

Use **File → Import Macro Recorder CSV…** (or open a `.csv` with *File → Open*) to import a file made with Macro
Recorder's *File » Export to CSV*. That export is a list of quoted `"action";"value"` pairs, for example
`"Mouse left click";"509, 378";"Wait";"500 ms";"Key press";"W";`. Macro Recorder itself can only export CSV, not
import it.

* Mouse clicks, double clicks, button down/up, moves and the wheel become mouse steps at the same coordinates.
  *Key press/down/up* becomes key steps, *Wait* becomes waits, and *Text*, *Label* and *Goto* are converted too.
* **Search for image**: the CSV does not contain the images. These steps are imported as *search once, left-click
  it if found, otherwise continue*, and are marked red until you double-click each one and capture the image.
  Check the click and failure behaviour against your original macro.
* Actions the importer doesn't recognise are kept as disabled comments, and the import report lists them.
  Nothing is silently dropped.

## Files

| File | Purpose |
|---|---|
| `main.py` | Entry point. Sets per-monitor DPI awareness so all coordinates are physical pixels. |
| `models.py` | Step and Macro data model, JSON save/load (with a `<name>_assets/` folder for images), block-structure analysis. |
| `dsl.py` | Code View language: generator, parser and the descriptions shown in the list. |
| `vision.py` | `mss` capture, multi-scale/rotation masked template matching (coarse-to-fine), SIFT feature matching, sub-pixel alignment + detail verification, pixel checks, OCR word location. |
| `importers.py` | Import of Macro Recorder *Export to CSV* files. |
| `updater.py`, `install/` | *Check for updates* and the one-click installer/updater (`MacroStudio-Setup.bat` + `setup.ps1`). |
| `engine.py` | `QThread` playback: IF/ELSE/ENDIF, REPEAT/BREAK, LABEL/GOTO, variables, safe expressions, input backend. |
| `recorder.py` | Global `pynput` recording and conversion into steps. |
| `smartrec.py`, `ui_smartrec.py` | Smart Record: screenshots around every click, shape / text detection, the review window. |
| `inputguard.py` | Stop playback when you move the mouse / click / press a key. |
| `remote.py` | phone remote control: small web server + the phone page |
| `snapshots.py`, `ui_snapshots.py` | Failure snapshots: saving misses in the background while playing, the review window. |
| `trainer.py`, `ui_train.py` | Train this step: watching your clicks, working out better settings / area / extra looks, the review window. |
| `snipper.py` | Multi-monitor capture overlay (shapes, region, eyedropper) and the match highlight. |
| `hotkeys.py` | Global hotkeys and key-name handling. |
| `windows.py` | Named game windows: choosing them by clicking, focusing them, their search regions. |
| `settings.py` | Settings saved in `%APPDATA%\MacroStudio\settings.json`. |
| `ui_main.py`, `ui_dialogs.py`, `theme.py` | GUI: main window, step dialogs, dark theme and icons. |

Saving `farm.json` writes `farm.json` plus a `farm_assets/` folder with the template PNGs and masks. Keep the two
together when you copy or share a macro.
