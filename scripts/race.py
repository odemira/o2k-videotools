"""The race file: which recordings go in the video, where each is cut, and the description chapters."""
import sys
import tomllib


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


def _stamp(t) -> str:
    t = int(t)
    h, m, s = t // 3600, t // 60 % 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def chapters(race) -> list:
    return [f"{_stamp(off)} {h['name']}" for h, off in zip(race["heat"], offsets(race["heat"]))]


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "chapters":
        raise SystemExit("usage: race.py chapters RACE.toml")
    print("\n".join(chapters(load(sys.argv[2]))))
