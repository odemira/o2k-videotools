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
