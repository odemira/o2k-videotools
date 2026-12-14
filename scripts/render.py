"""Everything that runs ffmpeg on footage: contact sheets, the render, the copy to the card."""
import argparse
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import lensmap
import race as racefile
from ff import FFMPEG, duration, probe, win

STAGING = Path("/mnt/c/Users/Pedro/AppData/Local/Temp/o2k-staging")
OUT_SIZE = (3840, 2160)
# Measured on this machine: AMD encoder works, NVENC and QuickSync do not.
# 60 Mbps is YouTube's range for 4K60 SDR uploads; constant-quality (qp 22/24) gave
# ~300 Mbps on real footage, three times the GoPro original.
ENCODERS = [
    ("hevc_amf", ["-quality", "quality", "-rc", "vbr_peak", "-b:v", "60M", "-maxrate", "80M"]),
    ("libx265", ["-crf", "24", "-preset", "medium", "-maxrate", "80M", "-bufsize", "160M"]),
]


def pick_encoder():
    for name, args in ENCODERS:
        test = [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=640x360:r=30",
                "-c:v", name, *args, "-f", "null", "-"]
        if subprocess.run(test, capture_output=True).returncode == 0:
            return name, args
    raise SystemExit("no working HEVC encoder")


def segments(card, files, start, end) -> list:
    """(path, ss, to) for each chapter that the cut start..end of the joined recording touches.

    Each file is seeked on its own: -ss on a concat list decodes from the very start
    (measured: 162 s to reach 120 s, against 2.8 s for a direct seek).
    """
    out, base = [], 0.0
    for f in files:
        d = duration(card / f)
        a, b = max(start - base, 0.0), min(end - base, d)
        if a < b:
            out.append((card / f, a, b))
        base += d
    return out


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


def render_argv(segs, encoder, enc_args, out="out.mp4") -> list:
    """segs: (windows_path, ss, to). Run with cwd=STAGING: other files named here are relative to it."""
    argv = [FFMPEG, "-hide_banner", "-y"]
    for path, ss, to in segs:
        argv += ["-hwaccel", "d3d11va", "-ss", str(ss), "-to", str(to), "-i", str(path)]
    n = len(segs)
    argv += ["-i", "xmap.pgm", "-i", "ymap.pgm"]
    pads = "".join(f"[{i}:v:0][{i}:a:0]" for i in range(n))
    graph = (
        f"{pads}concat=n={n}:v=1:a=1[cv][ca];[cv]format=yuv444p[c4];"
        f"[c4][{n}:v][{n + 1}:v]remap,format=yuv420p[v]"
    )
    return argv + [
        "-filter_complex", graph, "-map", "[v]", "-map", "[ca]",
        "-c:v", encoder, *enc_args, "-tag:v", "hvc1",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out,
    ]


def check_cuts(card, heats):
    """Every heat's start..end must lie inside its recording: the HUD and chapters trust them."""
    for h in heats:
        total = sum(duration(card / f) for f in h["files"])
        if not 0 <= h["start"] < h["end"] <= total + 0.05:
            raise SystemExit(f"heat {h['name']!r}: start {h['start']} / end {h['end']} do not fit "
                             f"its recording of {total:.1f} s")


def stage(race, card, out_size=OUT_SIZE, final=True):
    """Check the sources and the card, write what the render reads into STAGING, return its segments."""
    heats = race["heat"]
    sw, sh = check_sources(card, heats)
    check_cuts(card, heats)
    dst = card / "o2k" / f"{out_name(race)}.mp4"
    if final and dst.exists():
        raise SystemExit(f"{dst} already exists; rename or remove it yourself first")
    files = [card / f for h in heats for f in h["files"]]
    kept = sum(h["end"] - h["start"] for h in heats)
    # the output is never bigger per second than the GoPro original
    need = sum(f.stat().st_size for f in files) * kept / sum(duration(f) for f in files)
    if shutil.disk_usage(card).free < need:
        raise SystemExit(f"the card needs about {need / 1e9:.1f} GB free for the output")
    STAGING.mkdir(parents=True, exist_ok=True)
    lensmap.write_maps(*out_size, sw, sh, STAGING / "xmap.pgm", STAGING / "ymap.pgm")
    return [(win(p), ss, to) for h in heats for p, ss, to in segments(card, h["files"], h["start"], h["end"])]


def finish(staged, out_dir, name) -> Path:
    """Copy the staged video to the card and verify it. Never overwrites."""
    dst = out_dir / f"{name}.mp4"
    if not (out_dir.parent / "DCIM").is_dir():
        raise SystemExit(f"{out_dir.parent} has no DCIM folder; is the card mounted?")
    if dst.exists():
        raise SystemExit(f"{dst} already exists; not overwriting")
    out_dir.mkdir(exist_ok=True)
    size = staged.stat().st_size
    if shutil.disk_usage(out_dir).free < size:
        raise SystemExit(f"the card needs {size / 1e9:.1f} GB free; free some space and run finish again")
    part = out_dir / f"{name}.part.mp4"  # the final name appears only once the copy is verified
    try:
        shutil.copyfile(staged, part)
        if part.stat().st_size != size or abs(duration(part) - duration(staged)) > 0.1:
            raise SystemExit("the copy on the card does not match the render. Run finish again")
        part.rename(dst)
    finally:
        part.unlink(missing_ok=True)
    return dst


def clean():
    shutil.rmtree(STAGING, ignore_errors=True)


def recordings(card) -> dict:
    """{day: {recording number: [chapter files in order, relative to the card]}}.

    The day is the file's date on the card (the camera's clock). GoPro names are
    GX + 2-digit chapter + 4-digit recording number.
    """
    out = {}
    for f in sorted(card.glob("DCIM/*/G[HX]*.MP4")):
        m = re.fullmatch(r"G[HX](\d{2})(\d{4})\.MP4", f.name)
        if m:
            day = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d")
            out.setdefault(day, {}).setdefault(m.group(2), []).append((m.group(1), str(f.relative_to(card))))
    return {day: {rec: [name for _, name in sorted(chs)] for rec, chs in sorted(recs.items())}
            for day, recs in sorted(out.items())}


def proxy(path) -> Path:
    """The camera's low-res copy of a clip (GX010163.MP4 -> GL010163.LRV) if it is on the card."""
    lrv = path.with_name("GL" + path.name[2:]).with_suffix(".LRV")
    return lrv if lrv.exists() else path


def sheets(card, files, start, end, fps, prefix):
    (STAGING / "sheets").mkdir(parents=True, exist_ok=True)
    total = sum(duration(card / f) for f in files)
    start, end = start or 0.0, total if end is None else end
    segs = segments(card, files, start, end)
    argv = [FFMPEG, "-v", "error", "-y"]
    for path, ss, to in segs:
        argv += ["-ss", str(ss), "-to", str(to), "-i", win(proxy(path))]
    pads = "".join(f"[{i}:v:0]" for i in range(len(segs)))
    argv += ["-filter_complex", f"{pads}concat=n={len(segs)}:v=1:a=0,fps={fps},scale=480:-2,tile=6x5",
             "-q:v", "4", f"sheets/{prefix}_%03d.jpg"]
    subprocess.run(argv, cwd=STAGING, check=True)
    print(f"{STAGING}/sheets/{prefix}_NNN.jpg: sheet N, cell k (left to right, top to bottom, both from 1) "
          f"is at {start} + ((N-1)*30 + k-1) / {fps} seconds")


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
    sub.add_parser("list").add_argument("--card", type=Path, required=True)
    a = ap.parse_args()

    if a.cmd == "clean":
        clean()
    elif a.cmd == "list":
        for day, recs in recordings(a.card).items():
            print(day)
            for rec, files in recs.items():
                secs = int(sum(duration(a.card / f) for f in files))
                print(f"  {rec}  {secs // 60:3d}:{secs % 60:02d}  {' '.join(files)}")
    elif a.cmd == "sheets":
        sheets(a.card, a.files, a.start, a.end, a.fps, a.prefix)
    elif a.cmd == "finish":
        print(finish(STAGING / "out.mp4", a.card / "o2k", out_name(racefile.load(a.race))))
    else:
        race = racefile.load(a.race)
        if a.preview is not None:
            race["heat"] = [dict(race["heat"][0], start=a.preview, end=a.preview + 20)]
        out = "out.mp4" if a.preview is None else "preview.mp4"  # finish only ever copies out.mp4
        try:
            segs = stage(race, a.card, final=a.preview is None)
            enc, args = pick_encoder()
            subprocess.run(render_argv(segs, enc, args, out), cwd=STAGING, check=True)
        except BaseException:
            clean()
            raise
        print(STAGING / out)
