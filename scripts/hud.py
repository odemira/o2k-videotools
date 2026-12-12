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
