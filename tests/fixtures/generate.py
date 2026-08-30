#!/usr/bin/env python3
"""Generate the synthetic GoPro-shaped test media for o2k-videotools.

Run standalone:

    python tests/fixtures/generate.py            # build if missing / stale
    python tests/fixtures/generate.py --force    # rebuild everything
    python tests/fixtures/generate.py --verify   # ffprobe report, no build

Everything lands in ``tests/fixtures/generated/`` (gitignored).  Nothing here
ever reads or writes ``/mnt/d/VideoMaking/GoPro/``.

What the fixtures reproduce (see ``docs/ffmpeg-invariants.md``):

* frame rate ``60000/1001`` with keyframes on an exact ``n * 1.001 s`` grid;
* ``has_b_frames == 0``;
* stream layout ``video, mp4a, tmcd, gpmd[, fdsc]`` in that order, with the
  ``gpmd`` handler named ``GoPro MET`` -- so ``-map 0 -c copy -copy_unknown``
  fails on the fixtures for the same reason it fails on the real cameras;
* GoPro filename grammar ``(GH|GX) + 2-digit chapter + 4-digit clip``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gopro_mp4 import (
    add_data_tracks,
    fdsc_track,
    gpmd_track,
    gpmf_payload,
    tmcd_track,
)

# --------------------------------------------------------------------------
# Environment
# --------------------------------------------------------------------------

FFMPEG = os.environ.get("O2K_FFMPEG", "/mnt/c/Users/Pedro/scoop/shims/ffmpeg.exe")
FFPROBE = os.environ.get("O2K_FFPROBE", "/mnt/c/Users/Pedro/scoop/shims/ffprobe.exe")

ROOT = Path(__file__).resolve().parent / "generated"
VERSION_FILE = ROOT / ".fixture-version"

# Bump to force a rebuild on every checkout.
FIXTURE_VERSION = "4"

FPS_NUM, FPS_DEN = 60000, 1001
GOP = 60  # 60 frames @ 60000/1001 == exactly 1.001 s
KEYFRAME_INTERVAL = 1.001

# The real library contains this shape (a yt-dlp output living beside sources).
PATHOLOGICAL_NAME = "SWS Sprints @ KIP Palmela ｜ 🚜 + 💥 = 🚀 Final B.MP4"


def win(path: Path | str) -> str:
    """Windows path for the Windows ffmpeg binaries.

    Only this module does this, and only for fixture generation -- production
    code must go through ``src/o2k/winexec.py``.
    """
    return subprocess.run(
        ["wslpath", "-w", str(path)], capture_output=True, text=True, check=True
    ).stdout.strip()


# --------------------------------------------------------------------------
# Clip specification
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    """A camera-shaped encoding profile."""

    name: str
    vcodec: str  # "hevc" | "h264"
    width: int
    height: int
    fps_num: int = FPS_NUM
    fps_den: int = FPS_DEN
    has_fdsc: bool = False  # HERO8 only
    has_gpmd: bool = True
    has_tmcd: bool = True

    @property
    def encoder(self) -> str:
        return {"hevc": "libx265", "h264": "libx264"}[self.vcodec]

    @property
    def expected_streams(self) -> list[str]:
        out = [self.vcodec, "aac"]
        if self.has_tmcd:
            out.append("tmcd")
        if self.has_gpmd:
            out.append("gpmd")
        if self.has_fdsc:
            out.append("fdsc")
        return out


# 4-stream, hevc/hvc1 -- HERO13 Black shape.
HERO13 = Profile("hero13", "hevc", 640, 360)
# 5-stream, h264/avc1 -- HERO8 BLACK shape (the extra track is `fdsc`).
HERO8 = Profile("hero8", "h264", 480, 270, has_fdsc=True)

# Negative-test variants: each differs from HERO13 in exactly one dimension.
ALT_RESOLUTION = Profile("alt_resolution", "hevc", 512, 288)
ALT_CODEC = Profile("alt_codec", "h264", 640, 360)
ALT_FRAMERATE = Profile("alt_framerate", "hevc", 640, 360, fps_num=30000, fps_den=1001)
# Bare video+audio -- used for the pathological-filename clips, where the point
# is path handling, not media structure.
BARE = Profile("bare", "h264", 256, 144, has_fdsc=False, has_gpmd=False, has_tmcd=False)


@dataclass
class Clip:
    path: Path
    profile: Profile
    frames: int
    hue: int = 0
    tone_hz: int = 440
    creation_time: str = "2025-11-04T10:34:57.000000Z"
    start_timecode_frame: int = 0
    device_name: bytes = b"Fixture HERO"
    note: str = ""
    extras: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return self.frames * self.profile.fps_den / self.profile.fps_num


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------


def _encode(clip: Clip) -> None:
    p = clip.profile
    gop = GOP if p.fps_num == FPS_NUM else GOP // 2  # keep the 1.001 s grid at 30k/1001
    duration = clip.duration
    params = (
        f"bframes=0:keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0"
        + (":log-level=none" if p.encoder == "libx265" else "")
    )
    argv = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi",
        "-i", f"testsrc2=s={p.width}x{p.height}:r={p.fps_num}/{p.fps_den}:d={duration:.6f},"
              f"hue=h={clip.hue}",
        "-f", "lavfi",
        # Audio is cut ~20 ms short of the video so each chapter ends with a small
        # audio GAP, as the real cameras do (invariant #6), rather than an overlap.
        "-i", f"sine=frequency={clip.tone_hz}:sample_rate=48000:"
              f"duration={max(duration - 0.02, 0.05):.6f}",
        "-map", "0:v", "-map", "1:a",
        "-c:v", p.encoder, "-preset", "ultrafast", "-crf", "40", "-pix_fmt", "yuv420p",
        f"-{'x265' if p.encoder == 'libx265' else 'x264'}-params", params,
        "-force_key_frames", f"expr:eq(mod(n,{gop}),0)",
        "-video_track_timescale", str(p.fps_num),
        "-c:a", "aac", "-b:a", "24k", "-ac", "2", "-ar", "48000",
        "-metadata", f"creation_time={clip.creation_time}",
    ]
    if p.vcodec == "hevc":
        argv += ["-tag:v", "hvc1"]
    # No +faststart: moov MUST stay last so the data tracks can be spliced in.
    argv += ["-f", "mp4", win(clip.path)]

    clip.path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(argv, check=True, capture_output=True)

    tracks = []
    if p.has_tmcd:
        tracks.append(
            tmcd_track(
                clip.frames,
                clip.start_timecode_frame,
                timescale=p.fps_num,
                frame_duration=p.fps_den,
                fps_rounded=round(p.fps_num / p.fps_den),
            )
        )
    if p.has_gpmd:
        seconds = max(1, round(duration / KEYFRAME_INTERVAL))
        tracks.append(
            gpmd_track([gpmf_payload(i, clip.device_name) for i in range(seconds)])
        )
    if p.has_fdsc:
        tracks.append(fdsc_track(clip.frames, timescale=p.fps_num,
                                 sample_duration=p.fps_den))
    if tracks:
        data = clip.path.read_bytes()
        clip.path.write_bytes(add_data_tracks(data, tracks))


def _encode_lrv(src_clip: Clip, path: Path) -> None:
    """A card-shaped ``.LRV`` proxy: real MP4, low resolution, no telemetry."""
    argv = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi",
        "-i", f"testsrc2=s=128x72:r={FPS_NUM}/{FPS_DEN}:d={src_clip.duration:.6f}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "45", "-pix_fmt", "yuv420p",
        "-x264-params", "bframes=0", "-an", "-f", "mp4", win(path),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(argv, check=True, capture_output=True)


def _encode_thm(path: Path) -> None:
    """A card-shaped ``.THM`` thumbnail (JPEG)."""
    argv = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=s=160x120:d=0.1", "-frames:v", "1",
        "-f", "mjpeg", win(path),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(argv, check=True, capture_output=True)


# --------------------------------------------------------------------------
# The catalogue
# --------------------------------------------------------------------------

# The HERO8 reports the SAME creation_time for distinct clips.  CLAUDE.md:
# "Never order by creation_time".  These fixtures make that trap reproducible.
HERO8_BROKEN_CTIME = "2024-10-26T09:12:00.000000Z"


def catalogue() -> list[Clip]:
    lib = ROOT / "library"
    card = ROOT / "card" / "DCIM" / "100GOPRO"
    mism = ROOT / "mismatch"
    path = ROOT / "pathological"

    d1 = lib / "2025-11-04" / "HERO13 Black 2"
    d2 = lib / "2025-11-04" / "HERO8 BLACK 1"
    d3 = lib / "2025-11-05" / "HERO13 Black 2"
    d4 = lib / "2025-11-06" / "Càmera ｜ 🚜 Two"

    clips: list[Clip] = []

    # -- library: one clip in three chapters, plus two more clip numbers ----
    clips += [
        Clip(d1 / "GX010200.MP4", HERO13, 240, hue=0, tone_hz=440,
             creation_time="2025-11-04T10:34:57.000000Z", start_timecode_frame=2_500,
             note="clip 0200 chapter 01"),
        Clip(d1 / "GX020200.MP4", HERO13, 240, hue=40, tone_hz=494,
             creation_time="2025-11-04T10:35:01.000000Z", start_timecode_frame=2_740,
             note="clip 0200 chapter 02 -- seam with 01"),
        Clip(d1 / "GX030200.MP4", HERO13, 120, hue=80, tone_hz=523,
             creation_time="2025-11-04T10:35:05.000000Z", start_timecode_frame=2_980,
             note="clip 0200 chapter 03 -- short tail chapter"),
        Clip(d1 / "GX010201.MP4", HERO13, 240, hue=120, tone_hz=587,
             creation_time="2025-11-04T10:40:00.000000Z", start_timecode_frame=20_000,
             note="clip 0201, single chapter -- consecutive with 0200"),
        Clip(d1 / "GX010203.MP4", HERO13, 240, hue=160, tone_hz=659,
             creation_time="2025-11-04T11:05:00.000000Z", start_timecode_frame=40_000,
             note="clip 0203 -- numbering GAP after 0201 (session boundary material)"),
        # Decoys: previous merge outputs sitting beside the sources.  These are
        # real, playable MP4s -- they must be excluded by the FILENAME grammar,
        # not by being unreadable.
        Clip(d1 / "endurance.MP4", HERO13, 60, hue=200, tone_hz=330,
             note="DECOY previous merge output -- must not be discovered"),
        Clip(d1 / "sprintcup.MP4", HERO13, 60, hue=220, tone_hz=349,
             note="DECOY previous merge output -- must not be discovered"),
    ]

    # -- library: HERO8, 5 streams, identical creation_time across clips ----
    clips += [
        Clip(d2 / "GH010414.MP4", HERO8, 240, hue=260, tone_hz=392,
             creation_time=HERO8_BROKEN_CTIME, start_timecode_frame=1_000,
             device_name=b"HERO8 Fixture",
             note="HERO8 shape, 5 streams; creation_time deliberately duplicated"),
        Clip(d2 / "GH020414.MP4", HERO8, 180, hue=300, tone_hz=415,
             creation_time=HERO8_BROKEN_CTIME, start_timecode_frame=1_240,
             device_name=b"HERO8 Fixture",
             note="HERO8 chapter 02; SAME creation_time as chapter 01"),
    ]

    # -- library: a clip with a missing MIDDLE chapter ----------------------
    clips += [
        Clip(d3 / "GX010300.MP4", HERO13, 180, hue=20, tone_hz=440,
             creation_time="2025-11-05T09:00:00.000000Z",
             note="clip 0300 chapter 01"),
        Clip(d3 / "GX030300.MP4", HERO13, 180, hue=60, tone_hz=466,
             creation_time="2025-11-05T09:00:08.000000Z",
             note="clip 0300 chapter 03 -- chapter 02 is deliberately ABSENT"),
    ]

    # -- library: pathological camera-directory name ------------------------
    clips += [
        Clip(d4 / "GX010500.MP4", HERO13, 120, hue=340, tone_hz=698,
             creation_time="2025-11-06T14:00:00.000000Z",
             note="camera folder name has spaces, U+FF5C and an emoji"),
    ]

    # -- card-shaped tree ---------------------------------------------------
    clips += [
        Clip(card / "GX010700.MP4", HERO13, 180, hue=10, tone_hz=440,
             creation_time="2025-11-07T08:00:00.000000Z", note="card clip 0700 ch 01"),
        Clip(card / "GX020700.MP4", HERO13, 180, hue=50, tone_hz=466,
             creation_time="2025-11-07T08:00:08.000000Z", note="card clip 0700 ch 02"),
        Clip(card / "GX010701.MP4", HERO13, 180, hue=90, tone_hz=494,
             creation_time="2025-11-07T08:01:00.000000Z", note="card clip 0701"),
        Clip(card / "endurance.MP4", HERO13, 60, hue=240, tone_hz=330,
             note="DECOY on the card"),
    ]

    # -- signature-mismatch set --------------------------------------------
    clips += [
        Clip(mism / "base.MP4", HERO13, 120, hue=0,
             note="reference: hevc 640x360 60000/1001, 4 streams"),
        Clip(mism / "resolution.MP4", ALT_RESOLUTION, 120, hue=0, note="differs by RESOLUTION"),
        Clip(mism / "codec.MP4", ALT_CODEC, 120, hue=0, note="differs by CODEC (h264)"),
        Clip(mism / "framerate.MP4", ALT_FRAMERATE, 60, hue=0,
             note="differs by FRAME RATE (30000/1001)"),
        Clip(mism / "streams5.MP4", HERO8, 120, hue=0,
             note="differs by STREAM COUNT (5 vs 4) -- HERO8 vs HERO13"),
    ]

    # -- pathological filenames --------------------------------------------
    clips += [
        Clip(path / PATHOLOGICAL_NAME, BARE, 60, hue=0,
             note="mirrors a real file in the library: spaces, @, U+FF5C, emoji, +, ="),
        Clip(path / "clip with spaces.MP4", BARE, 60, hue=30, note="plain spaces"),
        Clip(path / "it's a lap.MP4", BARE, 60, hue=60,
             note="embedded single quote -- ffconcat must escape it as '\\''"),
        Clip(path / "🥇 podium.MP4", BARE, 60, hue=90, note="leading emoji"),
        Clip(path / "dir with spaces" / "nested ｜ dir" / "GX010900.MP4", HERO13, 60,
             hue=120, note="pathological DIRECTORY components, GoPro-legal filename"),
    ]

    return clips


# --------------------------------------------------------------------------
# Build / cache
# --------------------------------------------------------------------------


def _version_changed() -> bool:
    if not ROOT.is_dir() or not VERSION_FILE.is_file():
        return True
    return VERSION_FILE.read_text().strip() != FIXTURE_VERSION


def _stale() -> bool:
    """True if anything is missing or the version marker moved."""
    return _version_changed() or any(not c.path.is_file() for c in catalogue())


def build(force: bool = False) -> Path:
    """Build the fixture tree if missing or stale.  Returns the root.

    A ``FIXTURE_VERSION`` change rebuilds everything: the generator's semantics
    may have moved even where the filenames did not.  A merely missing file is
    regenerated on its own.
    """
    force = force or _version_changed()
    if force and ROOT.exists():
        shutil.rmtree(ROOT)
    if not force and not _stale():
        return ROOT

    for exe in (FFMPEG, FFPROBE):
        if not Path(exe).exists():
            raise RuntimeError(f"ffmpeg binary not found: {exe} (set O2K_FFMPEG/O2K_FFPROBE)")

    ROOT.mkdir(parents=True, exist_ok=True)
    clips = catalogue()
    for i, clip in enumerate(clips, 1):
        if clip.path.is_file() and not force:
            continue
        print(f"[{i:2d}/{len(clips)}] {clip.path.relative_to(ROOT)}", file=sys.stderr)
        _encode(clip)

    card = ROOT / "card" / "DCIM" / "100GOPRO"
    lrv = card / "GX010700.LRV"
    thm = card / "GX010700.THM"
    if force or not lrv.is_file():
        _encode_lrv(clips[0], lrv)
    if force or not thm.is_file():
        _encode_thm(thm)

    VERSION_FILE.write_text(FIXTURE_VERSION + "\n")
    return ROOT


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------


def probe(path: Path) -> dict:
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-of", "json", "-show_streams", "-show_format", win(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    # ffprobe 9.x duplicates streams in csv output; json + .streams only.
    return json.loads(out)


def keyframe_times(path: Path) -> list[float]:
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
         "-show_entries", "frame=pts_time", "-of", "csv=p=0", win(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return [float(line.split(",")[0]) for line in out.splitlines() if line.strip()]


def stream_summary(path: Path) -> list[str]:
    """``['hevc', 'aac', 'tmcd', 'gpmd']`` -- codec name, or tag for data tracks."""
    out = []
    for s in probe(path)["streams"]:
        if s.get("codec_type") == "data":
            out.append(s.get("codec_tag_string"))
        else:
            out.append(s.get("codec_name"))
    return out


def verify(clips: list[Clip] | None = None) -> list[dict]:
    clips = clips or catalogue()
    report = []
    for clip in clips:
        info = probe(clip.path)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        gpmd = next(
            (s for s in info["streams"] if s.get("codec_tag_string") == "gpmd"), None
        )
        kf = keyframe_times(clip.path)
        report.append({
            "path": str(clip.path.relative_to(ROOT)),
            "bytes": clip.path.stat().st_size,
            "streams": stream_summary(clip.path),
            "codec": v["codec_name"],
            "tag": v["codec_tag_string"],
            "size": f'{v["width"]}x{v["height"]}',
            "r_frame_rate": v["r_frame_rate"],
            "has_b_frames": v.get("has_b_frames"),
            "nb_frames": v.get("nb_frames"),
            "keyframes": kf,
            "keyframe_grid_ok": all(
                abs(t - round(t / KEYFRAME_INTERVAL) * KEYFRAME_INTERVAL) < 1e-6 for t in kf
            ),
            "gpmd_handler": (gpmd or {}).get("tags", {}).get("handler_name"),
            "gpmd_codec": (gpmd or {}).get("codec_name"),
            "note": clip.note,
        })
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="delete and rebuild everything")
    ap.add_argument("--verify", action="store_true", help="probe and report, do not build")
    args = ap.parse_args(argv)

    if not args.verify:
        build(force=args.force)

    if args.verify or args.force:
        bad = 0
        for row in verify():
            flag = ""
            if row["has_b_frames"] != 0:
                flag += " !B-FRAMES"
            if not row["keyframe_grid_ok"]:
                flag += " !KEYFRAME-GRID"
            bad += bool(flag)
            print(
                f'{row["path"]:<58} {row["bytes"]:>7}B  {row["codec"]}/{row["tag"]} '
                f'{row["size"]} {row["r_frame_rate"]} b={row["has_b_frames"]} '
                f'streams={row["streams"]} gpmd={row["gpmd_handler"]} '
                f'kf={row["keyframes"]}{flag}'
            )
        if bad:
            print(f"\n{bad} fixture(s) FAILED structural checks", file=sys.stderr)
            return 1
        print(f"\n{len(catalogue())} fixtures OK -> {ROOT}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
