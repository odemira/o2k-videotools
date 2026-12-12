# O2K Videotools Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `/o2k-edit` skill that turns HERO13 footage on the SD card into a finished Ode to Karting video (merged, pre-race cut, undistorted, HUD), a Canva thumbnail and a description, all written back to the card.

**Architecture:** One skill drives the workflow and asks the user the questions. Five small stdlib-only Python scripts do what must be exact: path/ffprobe helpers, GoPro GPS → laps, the undistortion map, HUD subtitles, and the ffmpeg render. The render is a single ffmpeg pass run with the staging folder as its working directory, so every file in the filter graph is a bare relative name.

**Tech Stack:** Python 3.11 standard library only (`tomllib`, `struct`, `array`, `subprocess`), pytest 8 (already installed), Windows ffmpeg/ffprobe via scoop, Canva connector.

**Spec:** `docs/superpowers/specs/2026-12-12-o2k-videotools-design.md`

## Global Constraints

- Camera: GoPro HERO13 Black, HyperView, 16:9 files only.
- Sources under the card's `DCIM/` are never modified or deleted.
- Staging is `/mnt/c/Users/Pedro/AppData/Local/Temp/o2k-staging`, never on the card, and is removed at the end of every run.
- ffmpeg/ffprobe are `/mnt/c/Users/Pedro/scoop/shims/ffmpeg.exe` and `ffprobe.exe`. WSL's own ffmpeg is not used.
- Never `shell=True`; always an argv list.
- No new Python dependencies. numpy is **not** installed.
- Skill model: `claude-fable-5-2`.
- Output: 3840x2160 HEVC MP4 + PNG + TXT in `<card>/o2k/`, named `<date>-<track>-<series>` lower-cased with spaces as `-`.
- Description and HUD labels are in Portuguese.
- Commit messages carry no attribution lines.

## Facts measured on this machine (2026-12-12)

- `hevc_amf` works; `hevc_nvenc` and `hevc_qsv` do not. `libx265` works.
- This exact graph ran correctly on synthetic 10-bit HEVC clips and gave a frame-accurate 6.00 s result from a 4 s + 2 s cut:
  `-ss A -to B -f concat -safe 0 -i heat0.txt … -i xmap.pgm -i ymap.pgm -filter_complex "[0:v:0][0:a:0][1:v:0][1:a:0]concat=n=2:v=1:a=1[cv][ca];[cv]format=yuv444p[c4];[c4][2:v][3:v]remap,format=yuv420p,ass=hud.ass:fontsdir=.[v]"`
- `remap` only accepts 4:4:4/RGB input, hence the explicit `format=yuv444p`. Maps are 16-bit binary PGM (`P5`, maxval 65535, big-endian) the size of the **output**.
- ffconcat paths work as `file 'C:/…'` with forward slashes (what `wslpath -m` prints).
- ASS white text with cyan outline and magenta shadow renders as expected; colours are `&H00BBGGRR`.
- The synthetic (open-GOP x265) clips logged `Could not find ref with POC` when seeking mid-GOP; the output was still correct. Task 9 checks whether real GoPro files log this.

## Review Focus

1. Heats shot at different resolution or frame rate → stop before rendering with a message naming the differing shapes (Task 6 test).
2. Clips with no GPS fix at all → `gps.py` exits with code 3 and a plain message; the skill carries on without laps (Task 5 test).
3. A lap or position change timed outside the kept `start..end` window → ignored by the HUD, never a negative or out-of-range timestamp (Task 4 test).
4. An output of the same name already on the card → refuse, never overwrite (Task 6 test).
5. A heat with no laps and no start position → HUD has no events for it and the render still works (Task 4 test, Task 6 smoke test).

## File map

```
CLAUDE.md                          hard rules
.gitignore
scripts/ff.py                      binaries, WSL→Windows path, ffprobe
scripts/lensmap.py                 undistortion map (calibration knobs live here)
scripts/hud.py                     race file → ASS subtitles, description chapters
scripts/gps.py                     GoPro GPS9 → samples → start/finish line, laps
scripts/render.py                  contact sheets, render, copy to card, clean
tests/conftest.py                  puts scripts/ on sys.path
tests/test_ff.py test_lensmap.py test_hud.py test_gps.py test_render.py
brand/brand.toml                   palette, font, Canva template id
brand/<font>.ttf
brand/description-boilerplate.md
tracks/<track>.toml                start/finish line, Canva logo
races/<date>-<track>.toml          one per edited race
.claude/skills/o2k-edit/SKILL.md   the workflow
```

Tasks 1–7 need nothing from the user except the font answer in Task 2. Tasks 8–10 need Canva and the SD card.

---

### Task 1: Repo rules and the ffmpeg/path helper

**Files:**
- Create: `CLAUDE.md`, `.gitignore`, `scripts/ff.py`, `tests/conftest.py`, `tests/test_ff.py`

**Interfaces:**
- Produces: `ff.FFMPEG: str`, `ff.FFPROBE: str`, `ff.win(path) -> str` (Windows path with forward slashes; path must exist), `ff.probe(path) -> dict` (ffprobe JSON with `format` and `streams`), `ff.duration(path) -> float`.

- [ ] **Step 1: Write `CLAUDE.md`**

```markdown
# o2k-videotools

Claude specs for editing *Ode to Karting* videos. The workflow is the `/o2k-edit` skill;
`scripts/` holds the few exact steps. Design: `docs/superpowers/specs/2026-12-12-o2k-videotools-design.md`.

## Hard rules

1. Never modify or delete anything under the SD card's `DCIM/`. Outputs go to `<card>/o2k/` only.
2. Staging is `/mnt/c/Users/Pedro/AppData/Local/Temp/o2k-staging`. Never on the card. Every run
   ends with `python3 scripts/render.py clean`, success or failure.
3. Never `shell=True`. Always `subprocess.run(argv_list)`.
4. ffmpeg/ffprobe are the Windows scoop binaries (`scripts/ff.py`). WSL's apt ffmpeg is not used.
5. Python standard library only. numpy is not installed.
6. Camera is the GoPro HERO13 Black in HyperView (16:9). Other cameras and lens modes are out of scope.
7. The whole edit runs on Fable 5.2 (`claude-fable-5-2`).

## Testing

`python3 -m pytest tests/` — synthetic data only; `test_render.py` makes its own tiny clips.
```

- [ ] **Step 2: Write `.gitignore`**

```
__pycache__/
.pytest_cache/
```

- [ ] **Step 3: Write the failing test**

`tests/conftest.py`:

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
```

`tests/test_ff.py`:

```python
import ff


def test_win_gives_forward_slash_windows_path():
    assert ff.win("/mnt/c/Users") == "C:/Users"
```

- [ ] **Step 4: Run it to see it fail**

Run: `python3 -m pytest tests/test_ff.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ff'`

- [ ] **Step 5: Write `scripts/ff.py`**

```python
"""The Windows ffmpeg binaries and the WSL -> Windows path bridge."""
import json
import subprocess

FFMPEG = "/mnt/c/Users/Pedro/scoop/shims/ffmpeg.exe"
FFPROBE = "/mnt/c/Users/Pedro/scoop/shims/ffprobe.exe"


def win(path) -> str:
    """Windows form of an existing WSL path, forward slashes (C:/Users/...)."""
    r = subprocess.run(["wslpath", "-m", str(path)], check=True, capture_output=True, text=True)
    return r.stdout.strip()


def probe(path) -> dict:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", win(path)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(r.stdout)


def duration(path) -> float:
    return float(probe(path)["format"]["duration"])
```

- [ ] **Step 6: Run the test**

Run: `python3 -m pytest tests/test_ff.py -v`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add CLAUDE.md .gitignore scripts/ff.py tests/conftest.py tests/test_ff.py
git commit -m "Add repo rules and the ffmpeg/path helper"
```

---

### Task 2: Brand reference

**Files:**
- Create: `brand/brand.toml`, `brand/<font file>.ttf`, `brand/description-boilerplate.md`

**Interfaces:**
- Produces: `brand/brand.toml` with keys `font_name`, `font_file`, `white`, `cyan`, `magenta`, `background`, `handle`, `canva_thumb_template` (empty until Task 8). Colours are `#RRGGBB`.

- [ ] **Step 1: Read the real font and colours from Canva**

Call the Canva `read-design` tool on design `DAHTVZRCAGA` with `open_transaction: true` and `filter.fields: ["design_content"]`. The element data lists each text element's font family and fill colours. Note the title's font family, the cyan and magenta of the glitch/bar, and the background colour. Make no edits in the transaction.

- [ ] **Step 2: Get a font file**

libass needs a real font file. If the family is a Google Font, download its TTF from `https://fonts.google.com/` into `brand/`. If it is a Canva-only or commercial font, ask the user for the file or to pick the closest free font from two or three you show them. Confirm the family name libass will see:

Run: `fc-scan --format '%{family}\n' brand/*.ttf`
Expected: one family name; use exactly that as `font_name`.

- [ ] **Step 3: Write `brand/brand.toml`** with the values found (the values below are what the templates look like; replace each with what Canva reported)

```toml
font_name = "Russo One"
font_file = "RussoOne-Regular.ttf"
white = "#FFFFFF"
cyan = "#00FFFF"
magenta = "#FF00FF"
background = "#141414"
handle = "@ode.to.karting"
canva_thumb_template = ""
```

- [ ] **Step 4: Write `brand/description-boilerplate.md`**

Ask the user for the fixed block they paste under every video (links, hashtags, credits). Save it verbatim. If they have none yet, write only:

```markdown
Instagram: https://www.instagram.com/ode.to.karting/

#karting #odetokarting
```

- [ ] **Step 5: Commit**

```bash
git add brand/
git commit -m "Add brand reference: palette, font, description boilerplate"
```

---

### Task 3: Undistortion map

**Files:**
- Create: `scripts/lensmap.py`, `tests/test_lensmap.py`

**Interfaces:**
- Produces: `lensmap.source_xy(x, y, ow, oh, sw, sh) -> tuple[float, float]` and `lensmap.write_maps(ow, oh, sw, sh, xpath, ypath) -> None`. Knobs: `SENSOR_HFOV_DEG`, `OUT_HFOV_DEG`, `HYPER_K`.

The model, output pixel → source pixel: treat the output as a rectilinear (straight-line) view of `OUT_HFOV_DEG`; find the angle off-axis; place it on an equidistant fisheye whose 8:7 sensor spans `SENSOR_HFOV_DEG`; then apply HyperView's stretch, which pulls the edges out more than the centre, modelled as `x' = (1-k)·x + k·x³`. GoPro does not publish the real curve, so the three numbers are tuned by eye in Task 9.

- [ ] **Step 1: Write the failing test**

```python
import lensmap

OW, OH, SW, SH = 64, 36, 640, 360


def test_centre_maps_to_centre():
    x, y = lensmap.source_xy(31.5, 17.5, OW, OH, SW, SH)
    assert abs(x - 319.5) < 1e-6 and abs(y - 179.5) < 1e-6


def test_left_right_mirror():
    left = lensmap.source_xy(0, 10, OW, OH, SW, SH)
    right = lensmap.source_xy(63, 10, OW, OH, SW, SH)
    assert abs(left[0] + right[0] - (SW - 1)) < 1e-6
    assert abs(left[1] - right[1]) < 1e-6


def test_monotonic_and_inside_the_source():
    for y in range(OH):
        xs = [lensmap.source_xy(x, y, OW, OH, SW, SH) for x in range(OW)]
        assert [p[0] for p in xs] == sorted(p[0] for p in xs)
        assert all(0 <= px <= SW - 1 and 0 <= py <= SH - 1 for px, py in xs)


def test_write_maps(tmp_path):
    lensmap.write_maps(OW, OH, SW, SH, tmp_path / "x.pgm", tmp_path / "y.pgm")
    header = b"P5\n64 36\n65535\n"
    for name in ("x.pgm", "y.pgm"):
        data = (tmp_path / name).read_bytes()
        assert data.startswith(header) and len(data) == len(header) + OW * OH * 2
    x = (tmp_path / "x.pgm").read_bytes()[len(header):]
    assert int.from_bytes(x[:2], "big") < int.from_bytes(x[-2:], "big")
```

`test_monotonic_and_inside_the_source` is the guard for tuning: knob values that make the output look outside the sensor fail it.

- [ ] **Step 2: Run it to see it fail**

Run: `python3 -m pytest tests/test_lensmap.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lensmap'`

- [ ] **Step 3: Write `scripts/lensmap.py`**

```python
"""Undistortion map for ffmpeg's remap filter: HERO13 HyperView -> straight-line 16:9."""
import array
import math
import sys

# Calibration knobs, tuned by eye on real footage (plan Task 9). GoPro publishes no curve.
SENSOR_HFOV_DEG = 140.0  # horizontal view of the full 8:7 sensor image
OUT_HFOV_DEG = 105.0     # horizontal view kept in the output; lower = more crop, less edge smear
HYPER_K = 0.30           # how much more HyperView stretches the edges than the centre; 0 = even


def source_xy(x, y, ow, oh, sw, sh):
    """Where output pixel (x, y) of an ow x oh frame comes from in the sw x sh source."""
    f_out = 1 / math.tan(math.radians(OUT_HFOV_DEG) / 2)  # output half-width = 1
    f_fish = 1 / (math.radians(SENSOR_HFOV_DEG) / 2)      # sensor half-width = 1, equidistant
    u = 2 * (x + 0.5) / ow - 1
    v = (2 * (y + 0.5) / oh - 1) * oh / ow
    r = math.hypot(u, v)
    scale = f_fish * math.atan(r / f_out) / r if r else f_fish / f_out
    xs = u * scale
    ys = v * scale / (7 / 8)                              # 8:7 sensor: half-height is 7/8
    xh = (1 - HYPER_K) * xs + HYPER_K * xs ** 3           # HyperView's sideways stretch
    return (xh + 1) / 2 * sw - 0.5, (ys + 1) / 2 * sh - 0.5


def write_maps(ow, oh, sw, sh, xpath, ypath):
    # ponytail: pure-Python loop, ~30 s at 3840x2160, rebuilt every render. Nearest-pixel
    # lookup (remap does not interpolate). If either hurts, cache the files / supersample.
    xs, ys = array.array("H"), array.array("H")
    for y in range(oh):
        for x in range(ow):
            sx, sy = source_xy(x, y, ow, oh, sw, sh)
            xs.append(min(max(round(sx), 0), sw - 1))
            ys.append(min(max(round(sy), 0), sh - 1))
    for path, a in ((xpath, xs), (ypath, ys)):
        if sys.byteorder == "little":
            a.byteswap()
        with open(path, "wb") as f:
            f.write(b"P5\n%d %d\n65535\n" % (ow, oh))
            a.tofile(f)
```

- [ ] **Step 4: Run the tests**

Run: `python3 -m pytest tests/test_lensmap.py -v`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add scripts/lensmap.py tests/test_lensmap.py
git commit -m "Add the HyperView undistortion map"
```

---

### Task 4: HUD subtitles and description chapters

**Files:**
- Create: `scripts/hud.py`, `tests/test_hud.py`

**Interfaces:**
- Consumes: `brand/brand.toml` keys `font_name`, `cyan`, `magenta`.
- Produces: `hud.load(path) -> dict`, `hud.offsets(heats) -> list[float]`, `hud.states(heat) -> list[tuple]`, `hud.ass(race, brand) -> str`, `hud.chapters(race) -> list[str]`, `hud.brand() -> dict`. CLI: `hud.py chapters RACE.toml`.

The race file (written by the skill, read here):

```toml
date = "2026-12-06"
track = "braga"
series = "Gold"
title = "GOLD — BRAGA"

[[heat]]
name = "Manga 1"
files = ["DCIM/100GOPRO/GX010081.MP4", "DCIM/100GOPRO/GX020081.MP4"]
start = 312.0            # seconds into the joined recording: where the kept part begins
end = 1215.5             # and ends
start_position = 5       # optional
laps = [330.2, 385.9]    # optional: recording seconds of each start/finish crossing

[[heat.position_change]] # optional, confirmed by the user
t = 420.0
position = 4
```

All times in a heat are seconds into that heat's joined recording. The final video's time is `offset of the heat + (t - start)`.

- [ ] **Step 1: Write the failing test**

```python
import pytest

import hud

BRAND = {"font_name": "Test Font", "cyan": "#00FFFF", "magenta": "#FF00FF"}
HEAT1 = {
    "name": "Manga 1", "start": 100.0, "end": 400.0, "start_position": 5,
    "laps": [110.0, 170.0, 228.5, 450.0],
    "position_change": [{"t": 150.0, "position": 4}, {"t": 999.0, "position": 1}],
}
HEAT2 = {"name": "Manga 2", "start": 20.0, "end": 80.0}


def test_states_follow_laps_and_positions_and_ignore_what_is_outside():
    assert hud.states(HEAT1) == [
        (100.0, 110.0, 5, None, None, None),
        (110.0, 150.0, 5, 1, None, None),
        (150.0, 170.0, 4, 1, None, None),
        (170.0, 228.5, 4, 2, 60.0, 60.0),
        (228.5, 400.0, 4, 3, 58.5, 58.5),
    ]


def test_lap_number_disappears_after_the_last_crossing():
    heat = {"name": "x", "start": 0.0, "end": 300.0, "laps": [110.0, 170.0]}
    assert hud.states(heat)[-1] == (170.0, 300.0, None, None, 60.0, 60.0)


def test_heat_without_telemetry_has_no_events():
    text = hud.ass({"heat": [HEAT2]}, BRAND)
    assert "Dialogue" not in text and "Style: Big,Test Font," in text


def test_ass_times_are_on_the_final_timeline():
    text = hud.ass({"heat": [HEAT2, HEAT1]}, BRAND)
    assert "Dialogue: 0,0:01:00.00,0:01:10.00,Big,,0,0,0,,P5" in text
    assert r"Dialogue: 0,0:02:10.00,0:03:08.50,Small,,0,0,0,,VOLTA 2\NÚLTIMA 1:00.000\NMELHOR 1:00.000" in text
    assert "&H00FFFF00" in text and "&H00FF00FF" in text


def test_chapters():
    assert hud.chapters({"heat": [HEAT1, HEAT2]}) == ["0:00 Manga 1", "5:00 Manga 2"]
    long = {"name": "Stint 2", "start": 0.0, "end": 10.0}
    first = {"name": "Stint 1", "start": 0.0, "end": 3725.0}
    assert hud.chapters({"heat": [first, long]}) == ["0:00 Stint 1", "1:02:05 Stint 2"]


def test_load_rejects_a_heat_that_ends_before_it_starts(tmp_path):
    p = tmp_path / "r.toml"
    p.write_text('[[heat]]\nname = "x"\nfiles = []\nstart = 50.0\nend = 10.0\n')
    with pytest.raises(SystemExit):
        hud.load(p)
```

- [ ] **Step 2: Run it to see it fail**

Run: `python3 -m pytest tests/test_hud.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'hud'`

- [ ] **Step 3: Write `scripts/hud.py`**

```python
"""Race file -> HUD subtitles (ASS) and description chapters."""
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NL = r"\N"
HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 3840
PlayResY: 2160
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"""
EVENTS = """
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"""


def brand() -> dict:
    with open(REPO / "brand" / "brand.toml", "rb") as f:
        return tomllib.load(f)


def load(path) -> dict:
    with open(path, "rb") as f:
        race = tomllib.load(f)
    for h in race["heat"]:
        if not h["start"] < h["end"]:
            raise SystemExit(f"heat {h['name']!r}: start must be before end")
    return race


def offsets(heats) -> list:
    """Where each heat begins on the final video's timeline."""
    out, t = [], 0.0
    for h in heats:
        out.append(t)
        t += h["end"] - h["start"]
    return out


def states(heat) -> list:
    """[(t0, t1, position, lap, last, best)] in recording time, inside start..end only."""
    s, e = heat["start"], heat["end"]
    laps = sorted(heat.get("laps", []))
    changes = sorted(heat.get("position_change", []), key=lambda c: c["t"])
    inside = [t for t in laps if s < t < e] + [c["t"] for c in changes if s < c["t"] < e]
    cuts = sorted({s, e, *inside})
    out = []
    for t0, t1 in zip(cuts, cuts[1:]):
        pos = heat.get("start_position")
        for c in changes:
            if c["t"] <= t0:
                pos = c["position"]
        crossed = sum(1 for t in laps if t <= t0)
        done = [b - a for a, b in zip(laps, laps[1:]) if b <= t0]
        lap = crossed if 0 < crossed < len(laps) else None
        out.append((t0, t1, pos, lap, done[-1] if done else None, min(done) if done else None))
    return out


def _ts(t) -> str:
    cs = round(t * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _laptime(x) -> str:
    ms = round(x * 1000)
    return f"{ms // 60000}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def _colour(hex_rgb) -> str:
    r, g, b = hex_rgb[1:3], hex_rgb[3:5], hex_rgb[5:7]
    return f"&H00{b}{g}{r}".upper()


def ass(race, brand) -> str:
    cy, mg = _colour(brand["cyan"]), _colour(brand["magenta"])
    style = "Style: {},{},{},&H00FFFFFF,&H00FFFFFF,{},{},-1,-1,0,0,100,100,0,0,1,{},{},{},120,120,100,1"
    lines = [
        HEADER,
        style.format("Big", brand["font_name"], 220, cy, mg, 6, 8, 7),    # top-left: position
        style.format("Small", brand["font_name"], 90, cy, mg, 3, 4, 9),   # top-right: laps
        EVENTS,
    ]
    for h, off in zip(race["heat"], offsets(race["heat"])):
        for t0, t1, pos, lap, last, best in states(h):
            a, b = _ts(off + t0 - h["start"]), _ts(off + t1 - h["start"])
            if pos:
                lines.append(f"Dialogue: 0,{a},{b},Big,,0,0,0,,P{pos}")
            info = [
                f"VOLTA {lap}" if lap else "",
                f"ÚLTIMA {_laptime(last)}" if last else "",
                f"MELHOR {_laptime(best)}" if best else "",
            ]
            info = [x for x in info if x]
            if info:
                lines.append(f"Dialogue: 0,{a},{b},Small,,0,0,0,,{NL.join(info)}")
    return "\n".join(lines) + "\n"


def _stamp(t) -> str:
    t = int(t)
    h, m, s = t // 3600, t // 60 % 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def chapters(race) -> list:
    return [f"{_stamp(off)} {h['name']}" for h, off in zip(race["heat"], offsets(race["heat"]))]


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "chapters":
        raise SystemExit("usage: hud.py chapters RACE.toml")
    print("\n".join(chapters(load(sys.argv[2]))))
```

- [ ] **Step 4: Run the tests**

Run: `python3 -m pytest tests/test_hud.py -v`
Expected: 6 passed

- [ ] **Step 5: Commit**

```bash
git add scripts/hud.py tests/test_hud.py
git commit -m "Add HUD subtitle and chapter generation"
```

---

### Task 5: GoPro GPS and laps

**Files:**
- Create: `scripts/gps.py`, `tests/test_gps.py`

**Interfaces:**
- Consumes: `ff.FFMPEG`, `ff.win`, `ff.probe`, `ff.duration`.
- Produces: `gps.parse_gps9(buf: bytes) -> list[(lat, lon, fix)]`, `gps.samples(paths) -> list[(t, lat, lon)]` (exits 3 when there is no fix), `gps.line_at(samples, t, half_width_m=15.0) -> ((lat, lon), (lat, lon))`, `gps.crossings(samples, line, min_lap=20.0) -> list[float]`.
- CLI: `gps.py line --at SECONDS FILE...` prints `line = [lat1, lon1, lat2, lon2]`; `gps.py laps --line lat1,lon1,lat2,lon2 FILE...` prints a JSON list of crossing times.

Background for the implementer. GoPro telemetry ("GPMF") is a stream tagged `gpmd` inside the MP4. It is a tree of records: 4-byte name, 1-byte type, 1-byte element size, 2-byte big-endian count, then `size × count` bytes padded to a multiple of 4. Type `0` means the payload is more records. The HERO13 writes GPS as `GPS9` records, 32 bytes per sample (`>7l2H`: latitude, longitude, altitude, 2D speed, 3D speed, days since 2000, seconds since midnight, DOP, fix), preceded in the same container by a `SCAL` record giving the divisor for each field. Fix is 0 for none, 2 or 3 for a lock.

- [ ] **Step 1: Write the failing test**

```python
import struct

import pytest

import gps


def klv(key, typ, size, payload):
    count = len(payload) // size
    return key + bytes([typ, size]) + count.to_bytes(2, "big") + payload + b"\0" * (-len(payload) % 4)


def gps9(lat, lon, fix):
    return struct.pack(">7l2H", round(lat * 1e7), round(lon * 1e7), 0, 0, 0, 0, 0, 100, fix)


SCAL = klv(b"SCAL", ord("l"), 4, b"".join(struct.pack(">l", v) for v in (10**7, 10**7, 1000, 1000, 100, 1, 1000, 100, 1)))


def stream(*points):
    strm = klv(b"STRM", 0, 1, SCAL + klv(b"GPS9", ord("?"), 32, b"".join(gps9(*p) for p in points)))
    other = klv(b"STRM", 0, 1, klv(b"ACCL", ord("s"), 6, b"\0" * 12))
    return klv(b"DEVC", 0, 1, other + strm)


def test_parse_gps9():
    got = gps.parse_gps9(stream((38.7, -9.1, 3), (38.7001, -9.0999, 0)))
    assert got == [(pytest.approx(38.7), pytest.approx(-9.1), 3), (pytest.approx(38.7001), pytest.approx(-9.0999), 0)]


def test_parse_ignores_garbage():
    assert gps.parse_gps9(b"") == [] and gps.parse_gps9(b"\0" * 64) == []


def two_passes():
    """Eastwards along a straight twice, 30 s apart, one sample a second."""
    one = [(float(i), 38.7, -9.1 + i * 0.0001) for i in range(10)]
    return one + [(t + 30, lat, lon) for t, lat, lon in one]


def test_crossings_interpolate_and_drop_the_return_trip():
    line = ((38.6999, -9.09955), (38.7001, -9.09955))
    # the jump back to the start of the straight also crosses the line, 15 s after the
    # first crossing; min_lap drops it
    assert gps.crossings(two_passes(), line) == [pytest.approx(4.5), pytest.approx(34.5)]


def test_line_at_builds_a_line_the_track_crosses():
    s = two_passes()
    assert gps.crossings(s, gps.line_at(s, 4.5)) == [pytest.approx(4.5), pytest.approx(34.5)]


def test_no_fix_exits_3(monkeypatch):
    monkeypatch.setattr(gps, "gpmd_bytes", lambda p: stream((0.0, 0.0, 0)))
    monkeypatch.setattr(gps, "duration", lambda p: 10.0)
    with pytest.raises(SystemExit) as e:
        gps.samples(["a.mp4"])
    assert e.value.code == 3


def test_samples_time_runs_across_chapters(monkeypatch):
    monkeypatch.setattr(gps, "gpmd_bytes", lambda p: stream((38.7, -9.1, 3), (38.7, -9.1, 3)))
    monkeypatch.setattr(gps, "duration", lambda p: 10.0)
    assert [t for t, _, _ in gps.samples(["a.mp4", "b.mp4"])] == [0.0, 5.0, 10.0, 15.0]
```

- [ ] **Step 2: Run it to see it fail**

Run: `python3 -m pytest tests/test_gps.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'gps'`

- [ ] **Step 3: Write `scripts/gps.py`**

```python
"""GoPro HERO13 GPS (GPS9 records) -> samples -> start/finish line and lap crossings."""
import argparse
import bisect
import json
import math
import struct
import subprocess
import sys

from ff import FFMPEG, duration, probe, win


def parse_gps9(buf: bytes) -> list:
    """(lat, lon, fix) for every GPS9 sample in a raw gpmd stream, no-fix samples included."""
    out = []

    def walk(data):
        scal, i = None, 0
        while i + 8 <= len(data):
            key, typ, size = data[i:i + 4], data[i + 4], data[i + 5]
            n = size * int.from_bytes(data[i + 6:i + 8], "big")
            payload = data[i + 8:i + 8 + n]
            i += 8 + (n + 3) // 4 * 4
            if key == b"\0\0\0\0":
                return
            if typ == 0:
                walk(payload)
            elif key == b"SCAL" and size:
                scal = [int.from_bytes(payload[j:j + size], "big", signed=True) for j in range(0, n, size)]
            elif key == b"GPS9" and size == 32 and scal and len(scal) >= 2:
                for j in range(0, len(payload) - 31, 32):
                    v = struct.unpack(">7l2H", payload[j:j + 32])
                    out.append((v[0] / scal[0], v[1] / scal[1], v[8]))

    walk(buf)
    return out


def gpmd_bytes(path) -> bytes:
    idx = next((s["index"] for s in probe(path)["streams"] if s.get("codec_tag_string") == "gpmd"), None)
    if idx is None:
        return b""
    r = subprocess.run(
        [FFMPEG, "-v", "error", "-i", win(path), "-map", f"0:{idx}", "-c", "copy", "-f", "data", "-"],
        check=True, capture_output=True,
    )
    return r.stdout


def samples(paths) -> list:
    """(t, lat, lon) with a fix, t in seconds into the joined recording."""
    out, base = [], 0.0
    for p in paths:
        pts, dur = parse_gps9(gpmd_bytes(p)), duration(p)
        # ponytail: samples are assumed evenly spread over the file (GPS9 is a steady 10 Hz).
        # Good to ~0.1 s. If the HUD drifts, use each gpmd packet's own timestamp instead.
        out += [(base + i * dur / len(pts), lat, lon) for i, (lat, lon, fix) in enumerate(pts) if fix >= 2]
        base += dur
    if not out:
        print("no GPS fix in these clips", file=sys.stderr)
        raise SystemExit(3)
    return out


def line_at(samples, t, half_width_m=15.0):
    """A start/finish line across the track where the kart was at time t."""
    i = min(max(bisect.bisect_right([s[0] for s in samples], t) - 1, 0), len(samples) - 2)
    a, b = samples[i], samples[i + 1]
    f = (t - a[0]) / (b[0] - a[0])
    lat, lon = a[1] + f * (b[1] - a[1]), a[2] + f * (b[2] - a[2])
    k = math.cos(math.radians(lat))
    hx, hy = (b[2] - a[2]) * k, b[1] - a[1]
    n = math.hypot(hx, hy)
    if n == 0:
        raise SystemExit("the kart is not moving at that time; pick a moment at speed")
    d = half_width_m / 111320  # metres -> degrees of latitude
    px, py = -hy / n * d, hx / n * d
    return (lat + py, lon + px / k), (lat - py, lon - px / k)


def crossings(samples, line, min_lap=20.0) -> list:
    """Times at which the track crosses the line, at least min_lap seconds apart."""
    (la1, lo1), (la2, lo2) = line
    k = math.cos(math.radians(la1))
    cx, cy = lo1 * k, la1
    sx, sy = lo2 * k - cx, la2 - cy
    out = []
    for (t0, a0, o0), (t1, a1, o1) in zip(samples, samples[1:]):
        px, py = o0 * k, a0
        rx, ry = o1 * k - px, a1 - py
        den = rx * sy - ry * sx
        if den == 0:
            continue
        u = ((cx - px) * sy - (cy - py) * sx) / den  # along this GPS step
        w = ((cx - px) * ry - (cy - py) * rx) / den  # along the line
        if 0 <= u < 1 and 0 <= w <= 1:
            t = t0 + u * (t1 - t0)
            if not out or t - out[-1] >= min_lap:
                out.append(t)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["line", "laps"])
    ap.add_argument("--at", type=float, help="line: recording seconds when the kart crosses start/finish")
    ap.add_argument("--line", help="laps: lat1,lon1,lat2,lon2")
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    pts = samples(a.files)
    if a.cmd == "line":
        (la1, lo1), (la2, lo2) = line_at(pts, a.at)
        print(f"line = [{la1:.7f}, {lo1:.7f}, {la2:.7f}, {lo2:.7f}]")
    else:
        la1, lo1, la2, lo2 = (float(x) for x in a.line.split(","))
        print(json.dumps([round(t, 3) for t in crossings(pts, ((la1, lo1), (la2, lo2)))]))
```

- [ ] **Step 4: Run the tests**

Run: `python3 -m pytest tests/test_gps.py -v`
Expected: 6 passed

- [ ] **Step 5: Commit**

```bash
git add scripts/gps.py tests/test_gps.py
git commit -m "Add GoPro GPS parsing and lap detection"
```

---

### Task 6: Contact sheets, render, copy to card

**Files:**
- Create: `scripts/render.py`, `tests/test_render.py`

**Interfaces:**
- Consumes: `hud.load`, `hud.ass`, `hud.brand`, `lensmap.write_maps`, `ff.*`, `brand/brand.toml` key `font_file`.
- Produces CLI:
  - `render.py sheets --card CARD [--start S] [--end E] [--fps F] [--prefix P] FILE...` → `STAGING/sheets/P_NNN.jpg`, 6x5 tiles.
  - `render.py render --card CARD RACE.toml [--preview SECONDS]` → `STAGING/out.mp4` (preview: 20 s of the first heat from SECONDS).
  - `render.py finish --card CARD RACE.toml` → copies to `CARD/o2k/<name>.mp4`, verifies, prints the path.
  - `render.py clean` → removes `STAGING`.
- Functions used by tests: `concat_list`, `render_argv`, `out_name`, `check_sources`, `stage`, `pick_encoder`, `finish`, `clean`.

- [ ] **Step 1: Write the failing tests**

```python
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

import ff
import render

WIN_TMP = Path("/mnt/c/Users/Pedro/AppData/Local/Temp")
HEATS = [{"start": 10.0, "end": 20.5}, {"start": 0.0, "end": 5.0}]


def test_render_argv():
    argv = render.render_argv(HEATS, "libx265", ["-crf", "22"])
    assert argv[3:15] == ["-ss", "10.0", "-to", "20.5", "-f", "concat", "-safe", "0", "-i", "heat0.txt"]
    graph = argv[argv.index("-filter_complex") + 1]
    assert graph == (
        "[0:v:0][0:a:0][1:v:0][1:a:0]concat=n=2:v=1:a=1[cv][ca];[cv]format=yuv444p[c4];"
        "[c4][2:v][3:v]remap,format=yuv420p,ass=hud.ass:fontsdir=.[v]"
    )
    assert argv[-1] == "out.mp4" and "libx265" in argv


def test_out_name():
    assert render.out_name({"date": "2026-12-06", "track": "Braga", "series": "Gold Cup"}) == "2026-12-06-braga-gold-cup"


def test_finish_refuses_to_overwrite(tmp_path):
    staged = tmp_path / "out.mp4"
    staged.write_bytes(b"new")
    out_dir = tmp_path / "o2k"
    out_dir.mkdir()
    (out_dir / "race.mp4").write_bytes(b"old")
    with pytest.raises(SystemExit):
        render.finish(staged, out_dir, "race")
    assert (out_dir / "race.mp4").read_bytes() == b"old" and staged.exists()


def test_check_sources_rejects_mixed_shapes(tmp_path, monkeypatch):
    shapes = {"a.mp4": (3840, 2160, "60000/1001"), "b.mp4": (3840, 2160, "30000/1001")}
    monkeypatch.setattr(render, "video_shape", lambda p: shapes[p.name])
    with pytest.raises(SystemExit, match="differ"):
        render.check_sources(tmp_path, [{"files": ["a.mp4"]}, {"files": ["b.mp4"]}])


def test_check_sources_rejects_non_hyperview(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "video_shape", lambda p: (4000, 3000, "30/1"))
    with pytest.raises(SystemExit, match="16:9"):
        render.check_sources(tmp_path, [{"files": ["a.mp4"]}])


def clip(path, seconds):
    subprocess.run(
        [ff.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=d={seconds}:s=640x360:r=30",
         "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx265", "-x265-params", "log-level=error",
         "-g", "30", "-c:a", "aac", "-shortest", path.name],
        cwd=path.parent, check=True,
    )


def test_end_to_end_on_synthetic_clips(monkeypatch):
    """Two heats (one of two chapters) through the real ffmpeg graph, onto a fake card."""
    root = WIN_TMP / f"o2k-test-{uuid.uuid4().hex[:8]}"
    card, staging = root / "card", root / "staging"
    dcim = card / "DCIM" / "100GOPRO"
    dcim.mkdir(parents=True)
    monkeypatch.setattr(render, "STAGING", staging)
    try:
        for name in ("GX010001.MP4", "GX020001.MP4", "GX010002.MP4"):
            clip(dcim / name, 4)
        race = {
            "date": "2026-12-06", "track": "test", "series": "gold",
            "heat": [
                {"name": "Manga 1", "files": ["DCIM/100GOPRO/GX010001.MP4", "DCIM/100GOPRO/GX020001.MP4"],
                 "start": 2.5, "end": 6.5, "start_position": 5, "laps": [3.0, 4.0, 5.0]},
                {"name": "Manga 2", "files": ["DCIM/100GOPRO/GX010002.MP4"], "start": 1.0, "end": 3.0},
            ],
        }
        render.stage(race, card, render.hud.brand(), out_size=(320, 180))
        enc, args = render.pick_encoder()
        subprocess.run(render.render_argv(race["heat"], enc, args), cwd=staging, check=True)
        dst = render.finish(staging / "out.mp4", card / "o2k", render.out_name(race))
        assert dst == card / "o2k" / "2026-12-06-test-gold.mp4"
        assert abs(ff.duration(dst) - 6.0) < 0.1
        video = next(s for s in ff.probe(dst)["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"], video["codec_name"]) == (320, 180, "hevc")
        assert sorted(p.name for p in dcim.iterdir()) == ["GX010001.MP4", "GX010002.MP4", "GX020001.MP4"]
        render.clean()
        assert not staging.exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)
```

- [ ] **Step 2: Run them to see them fail**

Run: `python3 -m pytest tests/test_render.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'render'`

- [ ] **Step 3: Write `scripts/render.py`**

```python
"""Everything that runs ffmpeg on footage: contact sheets, the render, the copy to the card."""
import argparse
import shutil
import subprocess
from pathlib import Path

import hud
import lensmap
from ff import FFMPEG, duration, probe, win

REPO = Path(__file__).resolve().parent.parent
STAGING = Path("/mnt/c/Users/Pedro/AppData/Local/Temp/o2k-staging")
OUT_SIZE = (3840, 2160)
# Measured on this machine: AMD encoder works, NVENC and QuickSync do not. Quality knobs here.
ENCODERS = [
    ("hevc_amf", ["-quality", "quality", "-rc", "cqp", "-qp_i", "22", "-qp_p", "24"]),
    ("libx265", ["-crf", "22", "-preset", "medium"]),
]


def pick_encoder():
    for name, args in ENCODERS:
        test = [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=640x360:r=30",
                "-c:v", name, *args, "-f", "null", "-"]
        if subprocess.run(test, capture_output=True).returncode == 0:
            return name, args
    raise SystemExit("no working HEVC encoder")


def concat_list(card, files) -> str:
    return "ffconcat version 1.0\n" + "".join(f"file '{win(card / f)}'\n" for f in files)


def video_shape(path):
    v = next(s for s in probe(path)["streams"] if s["codec_type"] == "video")
    return v["width"], v["height"], v["r_frame_rate"]


def check_sources(card, heats):
    """All clips must share one shape, and it must be 16:9. Returns (width, height)."""
    shapes = {video_shape(card / f) for h in heats for f in h["files"]}
    if len(shapes) != 1:
        raise SystemExit(f"clips differ in resolution or frame rate {sorted(shapes)}; they cannot share one video")
    w, h, _ = shapes.pop()
    if w * 9 != h * 16:
        raise SystemExit(f"{w}x{h} is not 16:9, so this is not a HyperView clip")
    return w, h


def out_name(race) -> str:
    return f"{race['date']}-{race['track']}-{race['series']}".lower().replace(" ", "-")


def render_argv(heats, encoder, enc_args) -> list:
    """Run with cwd=STAGING: every file named here is relative to it."""
    argv = [FFMPEG, "-hide_banner", "-y"]
    for i, h in enumerate(heats):
        argv += ["-ss", str(h["start"]), "-to", str(h["end"]), "-f", "concat", "-safe", "0", "-i", f"heat{i}.txt"]
    n = len(heats)
    argv += ["-i", "xmap.pgm", "-i", "ymap.pgm"]
    pads = "".join(f"[{i}:v:0][{i}:a:0]" for i in range(n))
    graph = (
        f"{pads}concat=n={n}:v=1:a=1[cv][ca];[cv]format=yuv444p[c4];"
        f"[c4][{n}:v][{n + 1}:v]remap,format=yuv420p,ass=hud.ass:fontsdir=.[v]"
    )
    return argv + [
        "-filter_complex", graph, "-map", "[v]", "-map", "[ca]",
        "-c:v", encoder, *enc_args, "-tag:v", "hvc1",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "out.mp4",
    ]


def stage(race, card, brand, out_size=OUT_SIZE):
    """Check the sources and the card, then write every file the render reads into STAGING."""
    heats = race["heat"]
    sw, sh = check_sources(card, heats)
    dst = card / "o2k" / f"{out_name(race)}.mp4"
    if dst.exists():
        raise SystemExit(f"{dst} already exists; rename or remove it yourself first")
    files = [card / f for h in heats for f in h["files"]]
    kept = sum(h["end"] - h["start"] for h in heats)
    # the output is never bigger per second than the GoPro original
    need = sum(f.stat().st_size for f in files) * kept / sum(duration(f) for f in files)
    if shutil.disk_usage(card).free < need:
        raise SystemExit(f"the card needs about {need / 1e9:.1f} GB free for the output")
    STAGING.mkdir(parents=True, exist_ok=True)
    for i, h in enumerate(heats):
        (STAGING / f"heat{i}.txt").write_text(concat_list(card, h["files"]))
    lensmap.write_maps(*out_size, sw, sh, STAGING / "xmap.pgm", STAGING / "ymap.pgm")
    (STAGING / "hud.ass").write_text(hud.ass(race, brand), encoding="utf-8")
    shutil.copy(REPO / "brand" / brand["font_file"], STAGING)


def finish(staged, out_dir, name) -> Path:
    """Copy the staged video to the card and verify it. Never overwrites."""
    dst = out_dir / f"{name}.mp4"
    if dst.exists():
        raise SystemExit(f"{dst} already exists; not overwriting")
    out_dir.mkdir(exist_ok=True)
    size = staged.stat().st_size
    if shutil.disk_usage(out_dir).free < size:
        raise SystemExit(f"the card needs {size / 1e9:.1f} GB free; free some space and run finish again")
    shutil.copyfile(staged, dst)
    if dst.stat().st_size != size or abs(duration(dst) - duration(staged)) > 0.1:
        dst.unlink()
        raise SystemExit("the copy on the card does not match the render; removed it. Run finish again")
    return dst


def clean():
    shutil.rmtree(STAGING, ignore_errors=True)


def sheets(card, files, start, end, fps, prefix):
    (STAGING / "sheets").mkdir(parents=True, exist_ok=True)
    (STAGING / "sheets.txt").write_text(concat_list(card, files))
    argv = [FFMPEG, "-v", "error", "-y"]
    if fps <= 1:
        argv += ["-skip_frame", "nokey"]  # decode keyframes only: minutes become seconds
    if start is not None:
        argv += ["-ss", str(start)]
    if end is not None:
        argv += ["-to", str(end)]
    argv += ["-f", "concat", "-safe", "0", "-i", "sheets.txt",
             "-vf", f"fps={fps},scale=480:-2,tile=6x5", "-q:v", "4", f"sheets/{prefix}_%03d.jpg"]
    subprocess.run(argv, cwd=STAGING, check=True)
    print(f"{STAGING}/sheets/{prefix}_NNN.jpg: sheet N, cell k (left to right, top to bottom, both from 1) "
          f"is at {start or 0} + ((N-1)*30 + k-1) / {fps} seconds")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sheets")
    s.add_argument("--card", type=Path, required=True)
    s.add_argument("--start", type=float)
    s.add_argument("--end", type=float)
    s.add_argument("--fps", type=float, default=1)
    s.add_argument("--prefix", default="s")
    s.add_argument("files", nargs="+")
    for name in ("render", "finish"):
        p = sub.add_parser(name)
        p.add_argument("--card", type=Path, required=True)
        p.add_argument("race")
    sub.choices["render"].add_argument("--preview", type=float)
    sub.add_parser("clean")
    a = ap.parse_args()

    if a.cmd == "clean":
        clean()
    elif a.cmd == "sheets":
        sheets(a.card, a.files, a.start, a.end, a.fps, a.prefix)
    elif a.cmd == "finish":
        print(finish(STAGING / "out.mp4", a.card / "o2k", out_name(hud.load(a.race))))
    else:
        race = hud.load(a.race)
        if a.preview is not None:
            race["heat"] = [dict(race["heat"][0], start=a.preview, end=a.preview + 20)]
        try:
            stage(race, a.card, hud.brand())
            enc, args = pick_encoder()
            subprocess.run(render_argv(race["heat"], enc, args), cwd=STAGING, check=True)
        except BaseException:
            clean()
            raise
        print(STAGING / "out.mp4")
```

Note for the preview: `stage` refuses when the final output already exists on the card. That is intended; previews happen before the first real render.

- [ ] **Step 4: Run the tests**

Run: `python3 -m pytest tests/test_render.py -v`
Expected: 6 passed. The end-to-end test takes under a minute. If it fails on the `hevc_amf` arguments, the encoder test in `pick_encoder` will already have skipped to `libx265`; a failure there instead means the filter graph, so read ffmpeg's message.

- [ ] **Step 5: Run the whole suite**

Run: `python3 -m pytest tests/ -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add scripts/render.py tests/test_render.py
git commit -m "Add contact sheets, the render and the verified copy to the card"
```

---

### Task 7: The `/o2k-edit` skill

**Files:**
- Create: `.claude/skills/o2k-edit/SKILL.md`, `tracks/.gitkeep`, `races/.gitkeep`

**Interfaces:**
- Consumes: every CLI from Tasks 4–6, `brand/`, the Canva connector.

- [ ] **Step 1: Confirm the frontmatter key that pins the model**

Ask the `claude-code-guide` agent: "In a Claude Code project skill's SKILL.md frontmatter, which key pins the model the skill runs on, and is `claude-fable-5-2` a valid value?" Use the key it reports in Step 2 (the draft below assumes `model`).

- [ ] **Step 2: Write `.claude/skills/o2k-edit/SKILL.md`**

````markdown
---
name: o2k-edit
description: Produce an Ode to Karting race video from the GoPro SD card - merge heats and stints, cut the pre-race, remove HyperView distortion, add the HUD, then make the thumbnail and description. Use when the user wants to edit, curate or produce a karting video.
model: claude-fable-5-2
---

# o2k-edit

You produce one finished race video, its thumbnail and its description. Work through the
steps in order. Ask the user only what the steps say to ask. Read `CLAUDE.md` first: its hard
rules apply to every command here.

All commands run from the repo root. `CARD` is the card's mount point, e.g. `/mnt/g`.

## 1. Find the footage

```bash
ls -d /mnt/*/DCIM
```

No result: ask the user to insert the card. WSL does not see a drive inserted after it started;
if they say it is in, ask them to run `sudo mount -t drvfs G: /mnt/g` (with their drive letter).

List `CARD/DCIM/*/G[HX]*.MP4`. A name is `GX` + 2-digit chapter + 4-digit recording number:
`GX010081`, `GX020081` are chapters 1 and 2 of recording 0081. Group by recording number, order
chapters within it. Get each file's length with
`python3 -c "import sys; sys.path.insert(0,'scripts'); import ff; print(ff.duration(sys.argv[1]))" FILE`,
show the user each recording with its total length, and ask which recordings are which heat or stint of the race, in order, plus the
race's date, track, series and video title.

If a race file `races/<date>-<track>.toml` already exists, offer to reuse it and skip to step 5.

## 2. Cut points

For each heat, make contact sheets and read them to find where the race starts and ends:

```bash
python3 scripts/render.py sheets --card CARD --prefix h0 DCIM/100GOPRO/GX010081.MP4 DCIM/100GOPRO/GX020081.MP4
```

The command prints how a sheet and cell map to seconds. Propose `start` (a few seconds before
the kart leaves the grid or pit) and `end` (after the chequered flag and slow-down). Zoom in
with `--start S --end E --fps 4` when you need to be precise. Tell the user what you chose and
why; they can give their own times instead, as seconds or `mm:ss`.

## 3. Lap data

Ask: "Do you have a RaceChrono session for this race?"

- **Yes:** read the export they give you and take the lap times from it. Ask for (or find on the
  sheets) the recording time of the first start/finish crossing in each heat. `laps` is that time
  followed by the running total of the lap times.
- **No:** use the GoPro's GPS. If `tracks/<track>.toml` has no `line`, ask the user for a moment
  the kart crosses start/finish at speed (or find one on the sheets), then:

  ```bash
  python3 scripts/gps.py line --at 330.2 CARD/DCIM/100GOPRO/GX010081.MP4 CARD/DCIM/100GOPRO/GX020081.MP4
  ```

  Save the printed `line = [...]` in `tracks/<track>.toml`. Then, per heat:

  ```bash
  python3 scripts/gps.py laps --line 38.70010,-9.09955,38.69990,-9.09955 CARD/DCIM/100GOPRO/GX010081.MP4 CARD/DCIM/100GOPRO/GX020081.MP4
  ```

  The JSON list is that heat's `laps`. Show the user the lap times (differences) as a sanity
  check. Exit code 3 means no GPS fix: tell the user and carry on with no laps for that heat.

## 4. Position changes

Ask the start position of each heat. Then propose position changes:

1. Read the 1 fps sheets for the kept part of the heat. Look for a kart ahead that gets closer
   and disappears past the edge of the frame (an overtake: position improves by one), and for a
   kart that appears from the edge and pulls ahead (being overtaken: position worsens by one).
2. For each candidate, make a 4 fps sheet of the ten seconds around it and confirm or drop it.
3. Show the user a list: time on the recording as `mm:ss`, what you saw, and the position
   before and after. Say plainly that passes from behind are easy to miss.
4. Apply their corrections. Only what they confirm goes in the race file.

## 5. Race file

Write `races/<date>-<track>.toml`:

```toml
date = "2026-12-06"
track = "braga"
series = "Gold"
title = "GOLD — BRAGA"

[[heat]]
name = "Manga 1"
files = ["DCIM/100GOPRO/GX010081.MP4", "DCIM/100GOPRO/GX020081.MP4"]
start = 312.0
end = 1215.5
start_position = 5
laps = [330.2, 385.9]

[[heat.position_change]]
t = 420.0
position = 4
```

`files` are relative to the card. All times are seconds into the heat's joined recording.
`start_position`, `laps` and `position_change` are optional.

## 6. Render

First time on a new track or after changing `scripts/lensmap.py`, show a preview and get a yes:

```bash
python3 scripts/render.py render --card CARD races/2026-12-06-braga.toml --preview 600
```

Tell the user the Windows path of the preview (`C:\Users\Pedro\AppData\Local\Temp\o2k-staging\out.mp4`).

Then the real render, in the background, reporting progress now and then:

```bash
python3 scripts/render.py render --card CARD races/2026-12-06-braga.toml
```

```bash
python3 scripts/render.py finish --card CARD races/2026-12-06-braga.toml
```

`finish` prints the video's path on the card. If it stops because the card is full or the name
exists, tell the user, let them fix it, and run `finish` again. The staged render is still there.

## 7. Thumbnail

Ask the user for a photo. In Canva: copy the design whose id is `canva_thumb_template` in
`brand/brand.toml`, upload the photo and put it in the photo frame, set the title text to the
race file's `title`, place the track's logo (`canva_logo` in `tracks/<track>.toml`; if missing,
search the user's Canva uploads for the track name, confirm with them and save the id). Export as
PNG, download it to `CARD/o2k/<same name as the video>.png`, and show it to the user.

## 8. Description

```bash
python3 scripts/hud.py chapters races/2026-12-06-braga.toml
```

Write `CARD/o2k/<same name>.txt`, in Portuguese: one intro line with track, date and series; a
blank line; the chapter lines exactly as printed; a blank line; `brand/description-boilerplate.md`
verbatim.

## 9. Clean up - always

```bash
python3 scripts/render.py clean
```

Run this at the end of every run, including when something failed or the user stopped. Then
commit the race file and any new track file, and tell the user the three files on the card.

## If something fails

Stop. Do not touch `DCIM/`. Report the command's message in plain words. The race file keeps the
answers so far, so a retry starts at the step that failed. Run step 9 before ending.
````

- [ ] **Step 3: Check every command in the skill against the scripts**

Run: `python3 scripts/render.py --help && python3 scripts/render.py sheets --help && python3 scripts/render.py render --help && python3 scripts/gps.py --help && python3 scripts/hud.py; true`
Expected: each help text shows the flags the skill uses (`--card`, `--prefix`, `--start`, `--end`, `--fps`, `--preview`, `--at`, `--line`), and `hud.py` prints its usage line.

- [ ] **Step 4: Commit**

```bash
touch tracks/.gitkeep races/.gitkeep
git add .claude/skills/o2k-edit/SKILL.md tracks/.gitkeep races/.gitkeep
git commit -m "Add the o2k-edit skill"
```

---

### Task 8: The 16:9 thumbnail template in Canva (needs the user)

**Files:**
- Modify: `brand/brand.toml` (`canva_thumb_template`)

- [ ] **Step 1: Build the template**

With the Canva connector, create a 1280x720 design titled `ODE — YT Thumb (template)` in the style of `DAHTVZRCAGA`: full-bleed photo frame, a dark gradient over the lower third, the cyan/magenta accent bar, the title in the brand font with the glitch offset at lower left, `@ode.to.karting` under it, and a clear space at top right for a track logo. Copying `DAHTVZRCAGA` and resizing it to 1280x720 is the shortest route to the right fonts and effects; then add the photo frame and logo space.

- [ ] **Step 2: Show it to the user and iterate**

Export a PNG, show it, and change what they ask until they approve. This is their brand; nothing is final without a yes.

- [ ] **Step 3: Record the design id**

Set `canva_thumb_template = "<design id>"` in `brand/brand.toml`.

- [ ] **Step 4: Commit**

```bash
git add brand/brand.toml
git commit -m "Record the Canva thumbnail template"
```

---

### Task 9: Real-footage gate — undistortion (needs the SD card)

**Files:**
- Modify: `scripts/lensmap.py` (the three knobs only)

- [ ] **Step 1: Check the source assumptions on one real clip**

Run: `python3 -c "import sys; sys.path.insert(0,'scripts'); import ff, json; p=ff.probe(sys.argv[1]); print(json.dumps([{k:s.get(k) for k in ('index','codec_type','codec_name','codec_tag_string','width','height','r_frame_rate','pix_fmt')} for s in p['streams']], indent=1))" CARD/DCIM/100GOPRO/<a clip>`
Expected: a 16:9 `hevc` video stream, an `aac` audio stream, and a stream whose `codec_tag_string` is `gpmd`. If the video is not 16:9, stop and tell the user: the clip is not HyperView, and the spec assumed it is.

- [ ] **Step 2: Render a 20-second preview**

Write a minimal race file for one recording (one heat, `start`/`end` covering a fast part of a lap, no laps) and run `python3 scripts/render.py render --card CARD races/<file>.toml --preview <seconds>`.
Expected: `out.mp4` in staging. Watch ffmpeg's output for `Could not find ref with POC`. If it appears and the first second of the preview is visibly corrupt, change the per-heat input options in `render_argv` to put `-ss` at the previous whole second and trim the remainder with a `trim` filter; if the picture is clean, ignore the message.

- [ ] **Step 3: Have the user judge it, and tune**

Show the user the preview next to the original. Ask what looks wrong and adjust one knob at a time, re-running the preview:
- kerbs and barriers still bow outward → raise `SENSOR_HFOV_DEG` by 5.
- they bow inward (over-corrected) → lower it by 5.
- karts and objects look wider at the edges than in the centre → raise `HYPER_K` by 0.05; narrower → lower it.
- too much cropped away → raise `OUT_HFOV_DEG` by 5; edges smeared → lower it.

After each change run `python3 -m pytest tests/test_lensmap.py`; a failure means the values look outside the sensor, so back off `OUT_HFOV_DEG`.

- [ ] **Step 4: Decision**

If the user accepts the result, commit the knobs. If no setting is acceptable, stop the plan and go back to the user with what was tried: the spec's distortion decision needs revisiting before anything else is built on it.

```bash
python3 scripts/render.py clean
git add scripts/lensmap.py
git commit -m "Calibrate the undistortion against real HERO13 footage"
```

---

### Task 10: Real-footage gate — GPS, position proposals, first full run (needs the SD card)

**Files:**
- Modify: `scripts/gps.py` only if Step 1 shows the real stream differs; `.claude/skills/o2k-edit/SKILL.md` only if Step 3 changes the approach.

- [ ] **Step 1: GPS on a real clip**

Run: `python3 -c "import sys; sys.path.insert(0,'scripts'); import gps; s=gps.samples(sys.argv[1:]); print(len(s), s[0], s[-1])" CARD/DCIM/100GOPRO/<a clip>`
Expected: about 10 samples per second of footage, with latitude and longitude at the track. If it exits 3 on a clip recorded outdoors, list what the stream holds:

`python3 -c "import sys,collections; sys.path.insert(0,'scripts'); import gps; b=gps.gpmd_bytes(sys.argv[1]); print(len(b), collections.Counter(b[i:i+4] for i in range(len(b)-4) if b[i:i+4] in (b'GPS9', b'GPS5', b'GPSF', b'SCAL')))" CARD/DCIM/100GOPRO/<a clip>`

`GPS9` present but unparsed means the record layout differs from the plan's description: print one record's type and size bytes and fix `parse_gps9` (and its test) to match. No GPS key at all means GPS was off on the camera: tell the user.

- [ ] **Step 2: Laps on a real heat**

Follow the skill's step 3 for one heat. Show the user the lap times and ask whether they match what they remember (or their RaceChrono session, if they have one for that race).

- [ ] **Step 3: Position proposals on a real heat**

Follow the skill's step 4 for one heat and compare with what the user remembers. If the proposals are not worth correcting (most real passes missed, or mostly false ones), replace step 4 of the skill with: ask the user for the list of position changes as `mm:ss → position`. Nothing else changes.

- [ ] **Step 4: First full run**

Run `/o2k-edit` end to end on one race, including thumbnail and description. Check on the card: the video plays, HUD times line up with the start/finish crossings, the PNG and TXT are beside it, `DCIM/` is unchanged, and staging is gone:

Run: `ls /mnt/c/Users/Pedro/AppData/Local/Temp/o2k-staging 2>&1 | head -1`
Expected: `No such file or directory`

- [ ] **Step 5: Commit**

```bash
git add -A
git commit -m "Adjust for real footage after the first full run"
```
