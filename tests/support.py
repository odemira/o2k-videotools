"""Builders for the pure-algebra tests.

Nothing here touches a disk or a binary.  ``timeline.py``, ``concat.py`` and
``probe.plan_stream_map`` are pure functions over value objects, and the whole point of
that design is that their failure modes -- a sign error that truncates a stint, a map
derived from the wrong member -- are reproducible without media.

The :class:`~o2k.winexec.WinPath` values are constructed field-by-field on purpose:
``WinPath.from_linux`` shells out to ``wslpath`` for anything outside ``/mnt``, and a
pure test has no business forking a subprocess.
"""

from __future__ import annotations

from fractions import Fraction

from o2k.keyframes import Snap
from o2k.probe import AudioInfo, MediaInfo, StreamInfo, VideoInfo
from o2k.timeline import TimelineMember
from o2k.winexec import WinPath

#: 60000/1001 -- both real cameras, and every fixture.
FPS = Fraction(60000, 1001)
FRAME = 1001 / 60000
"""One frame, 0.016683...s."""

GRID = 1.001
"""The measured GoPro keyframe interval."""

HERO13_LAYOUT = ("hvc1", "mp4a", "tmcd", "gpmd")
HERO8_LAYOUT = ("avc1", "mp4a", "tmcd", "gpmd", "fdsc")
BROKEN_CHAPTER_LAYOUT = ("avc1", "mp4a", "tmcd", "fdsc")
"""Clip 0494 chapter 02: the final chapter lost gpmd, so index 3 is now fdsc."""

NO_AUDIO_LAYOUT = ("hvc1", "tmcd", "gpmd")
"""GX010373/374: no audio track at all, so gpmd sits at index 2."""


def winpath(name: str, directory: str = "D:/media") -> WinPath:
    """A ``WinPath`` for a file that need not exist.  No ``wslpath`` fork."""
    fwd = f"{directory.rstrip('/')}/{name}"
    drive = fwd[0].lower()
    rest = fwd[2:].lstrip("/")
    return WinPath(
        linux=f"/mnt/{drive}/{rest}",
        win=fwd.replace("/", "\\"),
        win_fwd=fwd,
    )


# --------------------------------------------------------------------------------------
# timeline members
# --------------------------------------------------------------------------------------


def members(
    *durations: float, names: list[str] | None = None, size: int | None = 1_000_000
) -> tuple[TimelineMember, ...]:
    """Lay files of the given durations end to end at 60000/1001."""
    out: list[TimelineMember] = []
    offset = 0.0
    for index, duration in enumerate(durations):
        name = names[index] if names else f"GX{index + 1:02d}0200.MP4"
        out.append(
            TimelineMember(
                path=winpath(name),
                duration=duration,
                offset=offset,
                frame_duration=FRAME,
                size=size,
                index=index,
            )
        )
        offset += duration
    return tuple(out)


def grid_snapper(grid: float = GRID, *, keyframes: dict[str, list[float]] | None = None):
    """A ``SnapFn`` that behaves like a probed ``n * 1.001 s`` keyframe grid.

    Returns ``kind="keyframe"`` so ``preflight.py`` accepts the resulting in-points, and
    ``None`` past the end of the file -- the honest "there is no keyframe left" answer
    that elides a segment rather than guessing a position.
    """

    def snap(member: TimelineMember, when: float) -> Snap | None:
        available = keyframes.get(member.name) if keyframes else None
        if available is None:
            n = 0
            available = []
            while n * grid < member.duration:
                available.append(round(n * grid, 6))
                n += 1
        for k in available:
            if k >= when - 1e-9:
                return Snap(requested=when, resolved=k, kind="keyframe", file=member.name)
        return None

    return snap


# --------------------------------------------------------------------------------------
# probed media
# --------------------------------------------------------------------------------------


def media_info(
    name: str,
    *,
    layout: tuple[str, ...] = HERO13_LAYOUT,
    codec: str = "hevc",
    width: int = 5312,
    height: int = 2988,
    fps: Fraction = FPS,
    extradata: str = "0xdeadbeef",
    duration: float = 4.004,
    size: int = 1_000_000,
    creation_time: str | None = "2025-11-04T10:34:57.000000Z",
    profile: str = "Main",
    directory: str = "D:/media",
) -> MediaInfo:
    """One probed file, shaped like the real cameras.

    ``layout`` drives everything index-sensitive: the audio stream is present iff
    ``mp4a`` is in it, and ``gpmd_index``/``tmcd_index`` come from its positions -- never
    from a hardcoded 3, which is a coincidence on both cameras and false on five real
    files.
    """
    path = winpath(name, directory)
    streams: list[StreamInfo] = []
    video: VideoInfo | None = None
    audio: AudioInfo | None = None
    gpmd_index: int | None = None
    tmcd_index: int | None = None

    for index, tag in enumerate(layout):
        codec_type = {
            "hvc1": "video",
            "avc1": "video",
            "mp4a": "audio",
        }.get(tag, "data")
        handler = "GoPro MET" if tag == "gpmd" else None
        streams.append(
            StreamInfo(
                index=index,
                codec_type=codec_type,
                codec_name={"hvc1": codec, "avc1": codec, "mp4a": "aac"}.get(tag, "bin_data"),
                codec_tag=tag,
                handler_name=handler,
                extradata_hash=extradata if codec_type == "video" else None,
            )
        )
        if codec_type == "video":
            video = VideoInfo(
                index=index,
                codec=codec,
                codec_tag=tag,
                width=width,
                height=height,
                pix_fmt="yuv420p",
                profile=profile,
                level=153,
                avg_frame_rate=fps,
                r_frame_rate=fps,
                time_base=Fraction(1, 60000),
                extradata_hash=extradata,
                has_b_frames=0,
                nb_frames=round(duration * float(fps)),
                duration=duration,
                bit_rate=100_000_000,
                handler_name="GoPro AVC" if codec == "h264" else "GoPro H.265",
            )
        elif codec_type == "audio":
            audio = AudioInfo(
                index=index,
                codec="aac",
                codec_tag=tag,
                sample_rate=48000,
                channels=2,
                channel_layout="stereo",
                sample_fmt="fltp",
                profile="LC",
                time_base=Fraction(1, 48000),
                extradata_hash="0x1234abcd",
                duration=duration,
                bit_rate=189_000,
                handler_name="GoPro AAC",
            )
        if tag == "gpmd" and gpmd_index is None:
            gpmd_index = index
        if tag == "tmcd" and tmcd_index is None:
            tmcd_index = index

    return MediaInfo(
        path=path,
        duration=duration,
        bit_rate=100_000_000,
        size=size,
        format_name="mov,mp4,m4a,3gp,3g2,mj2",
        major_brand="mp41",
        creation_time=creation_time,
        firmware="H24.01.02.32.00",
        video=video,
        audio=audio,
        streams=tuple(streams),
        stream_layout=layout,
        gpmd_index=gpmd_index,
        tmcd_index=tmcd_index,
        raw={},
    )


# --------------------------------------------------------------------------------------
# discovered files
# --------------------------------------------------------------------------------------


def source_file(
    name: str,
    *,
    camera: str = "HERO8 BLACK 1",
    date=None,
    size: int = 1_000_000,
    directory: str = "D:/media",
):
    """A :class:`~o2k.discover.SourceFile` for a file that need not exist.

    Lets ``grouping.build_clips`` be driven over shapes the media fixtures deliberately
    do not contain -- notably clip 0494, whose final chapters put ``fdsc`` where ``gpmd``
    used to be.
    """
    import datetime as dt

    from o2k.discover import ClipName, SourceFile

    parsed = ClipName.parse(name)
    assert parsed is not None, name
    path = winpath(name, directory)
    return SourceFile(
        path=path,
        name=parsed,
        camera=camera,
        date=date if date is not None else dt.date(2025, 3, 8),
        date_source="folder",
        size=size,
        mtime_ns=1_700_000_000_000_000_000,
        origin="library",
        root=winpath("", directory),
    )
