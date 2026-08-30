"""ffprobe wrapper.

**Parse ``-of json`` only.**  ffprobe 9.x emits every stream *twice* in ``-of csv``
because of the new ``[STREAM_GROUP]`` section, so all extraction here reads ``.streams``
from the JSON document.

Two fields are load-bearing for the concat demuxer:

* :attr:`MediaInfo.stream_layout` -- the concat demuxer maps every later file *by index*
  off the first file.  A layout mismatch inside a group does not error; it silently
  routes packets to the wrong output tracks.
* :attr:`MediaInfo.gpmd_index` -- **probed, never assumed.**  It happens to be 3 on both
  cameras today.  That is a coincidence, not a guarantee.

:class:`CopySignature` is the stream-copy compatibility test.  The real discriminator is
the **video extradata hash**: identical extradata means the decoder configuration record
is byte-identical, so a single ``stsd`` entry covers the whole concatenation.  The other
fields are kept so a human-readable "why these two cannot merge" explanation can be
produced from a mismatch.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from .probecache import CacheKey, ProbeCache, default_cache
from .winexec import WinPath, binaries, run

__all__ = [
    "GPMD_TAG",
    "PROBE_VERSION",
    "TMCD_TAG",
    "AudioInfo",
    "CopySignature",
    "MapIssue",
    "MediaInfo",
    "ProbeError",
    "StreamMapError",
    "StreamMapPlan",
    "VideoInfo",
    "ffprobe_argv",
    "parse_probe_json",
    "plan_stream_map",
    "probe",
    "probe_json",
    "probe_many",
]

log = logging.getLogger("o2k.probe")

#: Bump whenever the ffprobe command line below changes.  It is part of the cache key,
#: so a bump invalidates every stored blob without a migration.
PROBE_VERSION = 1

GPMD_TAG = "gpmd"
TMCD_TAG = "tmcd"
FDSC_TAG = "fdsc"

#: Handler name GoPro writes on the GPMF telemetry track.
GPMD_HANDLER = "gopro met"

_PROBE_TIMEOUT = 120.0


class ProbeError(RuntimeError):
    """ffprobe failed, or produced output we cannot use."""


class StreamMapError(ProbeError):
    """A group of members cannot be mapped by index without guessing.

    Raised rather than guessed: a wrong ``-map`` silently routes packets into the wrong
    output track, which is exactly the failure mode this module exists to prevent.
    """


# --------------------------------------------------------------------------------------
# small parsers
# --------------------------------------------------------------------------------------


def _fraction(value: Any, default: Fraction = Fraction(0)) -> Fraction:
    """Parse ``"60000/1001"`` / ``"1/60000"`` / ``"0/0"`` into a :class:`Fraction`."""
    if value is None:
        return default
    text = str(value).strip()
    if not text or text == "N/A":
        return default
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            denominator = int(den)
            if denominator == 0:
                return default
            return Fraction(int(num), denominator)
        return Fraction(text)
    except (ValueError, ZeroDivisionError, ArithmeticError):
        return default


def _int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "N/A":
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return None


def _float(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "N/A":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _crc(extradata_hash: Any) -> str | None:
    """Normalise ``"CRC32:8485404e"`` -> ``"8485404e"``.  ``None`` when absent."""
    text = _str(extradata_hash)
    if text is None:
        return None
    _, _, tail = text.rpartition(":")
    return (tail or text).lower()


def _tags(node: Mapping[str, Any]) -> dict[str, str]:
    tags = node.get("tags")
    if not isinstance(tags, Mapping):
        return {}
    return {str(k).lower(): str(v) for k, v in tags.items()}


# --------------------------------------------------------------------------------------
# value types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VideoInfo:
    index: int
    codec: str
    codec_tag: str
    width: int
    height: int
    pix_fmt: str | None
    profile: str | None
    level: int | None
    avg_frame_rate: Fraction
    r_frame_rate: Fraction
    time_base: Fraction
    extradata_hash: str | None
    """CRC32 of the decoder configuration record.  The stream-copy discriminator."""
    has_b_frames: int | None
    nb_frames: int | None
    duration: float | None
    bit_rate: int | None
    handler_name: str | None

    @property
    def fps(self) -> float:
        return float(self.avg_frame_rate)

    @property
    def dimensions(self) -> tuple[int, int]:
        return (self.width, self.height)


@dataclass(frozen=True, slots=True)
class AudioInfo:
    index: int
    codec: str
    codec_tag: str
    sample_rate: int | None
    channels: int | None
    channel_layout: str | None
    sample_fmt: str | None
    profile: str | None
    time_base: Fraction
    extradata_hash: str | None
    duration: float | None
    bit_rate: int | None
    handler_name: str | None


@dataclass(frozen=True, slots=True)
class StreamInfo:
    """Thin record for every stream, in index order."""

    index: int
    codec_type: str
    codec_name: str | None
    codec_tag: str
    handler_name: str | None
    extradata_hash: str | None


@dataclass(frozen=True, slots=True)
class MediaInfo:
    """Everything the pipeline needs to know about one source file."""

    path: WinPath
    duration: float | None
    bit_rate: int | None
    size: int | None
    format_name: str | None
    major_brand: str | None
    creation_time: str | None
    firmware: str | None

    video: VideoInfo | None
    audio: AudioInfo | None
    streams: tuple[StreamInfo, ...]

    stream_layout: tuple[str, ...]
    """``codec_tag_string`` per stream, in index order.

    ``('avc1', 'mp4a', 'tmcd', 'gpmd', 'fdsc')`` on the HERO8;
    ``('hvc1', 'mp4a', 'tmcd', 'gpmd')`` on the HERO13.
    """

    gpmd_index: int | None
    """Probed index of the GPMF telemetry track.  Never assume this."""

    tmcd_index: int | None
    """Probed index of the timecode track.  It is deliberately *not* mapped: it carries a
    -3.34 s packet that ``-avoid_negative_ts make_zero`` would use to shift the whole
    output."""

    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    # -- derived ------------------------------------------------------------------------

    @property
    def has_gpmd(self) -> bool:
        return self.gpmd_index is not None

    @property
    def nb_streams(self) -> int:
        return len(self.streams)

    @property
    def is_hevc(self) -> bool:
        return bool(self.video and self.video.codec == "hevc")

    def copy_signature(self) -> CopySignature:
        return CopySignature.from_media(self)

    # NOTE: there is deliberately no per-file ``map_args()``.  The concat demuxer builds
    # its stream list from the FIRST file and maps every later file BY INDEX, so a map
    # derived from one member is unsafe by construction.  Use
    # :func:`plan_stream_map(members)` instead -- invariants doc section 11.


@dataclass(frozen=True, slots=True)
class CopySignature:
    """Stream-copy compatibility fingerprint.

    Two files can be joined by the concat demuxer under ``-c copy`` iff their signatures
    are equal.  Equality of :attr:`video_extradata_hash` is the substantive test -- it
    means the SPS/PPS (or HEVC config record) is byte-identical, so one ``stsd`` entry
    describes both.  The remaining fields exist to explain a mismatch to a human.
    """

    vcodec: str | None
    width: int | None
    height: int | None
    pix_fmt: str | None
    profile: str | None
    level: int | None
    video_extradata_hash: str | None
    time_base: Fraction | None
    avg_frame_rate: Fraction | None

    acodec: str | None
    sample_rate: int | None
    channels: int | None
    audio_extradata_hash: str | None

    stream_layout: tuple[str, ...]

    @classmethod
    def from_media(cls, info: MediaInfo) -> CopySignature:
        video, audio = info.video, info.audio
        return cls(
            vcodec=video.codec if video else None,
            width=video.width if video else None,
            height=video.height if video else None,
            pix_fmt=video.pix_fmt if video else None,
            profile=video.profile if video else None,
            level=video.level if video else None,
            video_extradata_hash=video.extradata_hash if video else None,
            time_base=video.time_base if video else None,
            avg_frame_rate=video.avg_frame_rate if video else None,
            acodec=audio.codec if audio else None,
            sample_rate=audio.sample_rate if audio else None,
            channels=audio.channels if audio else None,
            audio_extradata_hash=audio.extradata_hash if audio else None,
            stream_layout=info.stream_layout,
        )

    # -- explanation --------------------------------------------------------------------

    def differences(self, other: CopySignature) -> tuple[str, ...]:
        """Human-readable reasons these two cannot be stream-copied together."""
        labels = (
            ("vcodec", "video codec"),
            ("width", "width"),
            ("height", "height"),
            ("pix_fmt", "pixel format"),
            ("profile", "video profile"),
            ("level", "video level"),
            ("video_extradata_hash", "video decoder config (extradata CRC32)"),
            ("time_base", "video time base"),
            ("avg_frame_rate", "frame rate"),
            ("acodec", "audio codec"),
            ("sample_rate", "audio sample rate"),
            ("channels", "audio channels"),
            ("audio_extradata_hash", "audio decoder config (extradata CRC32)"),
            ("stream_layout", "stream layout"),
        )
        out: list[str] = []
        for attribute, label in labels:
            mine = getattr(self, attribute)
            theirs = getattr(other, attribute)
            if mine != theirs:
                out.append(f"{label}: {_render(mine)} vs {_render(theirs)}")
        return tuple(out)

    def compatible_with(self, other: CopySignature) -> bool:
        return self == other


def _render(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, tuple):
        return ",".join(str(v) for v in value)
    return str(value)


# --------------------------------------------------------------------------------------
# group stream mapping
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MapIssue:
    """One structured, non-fatal finding from :func:`plan_stream_map`.

    ``preflight.py`` consumes these directly: turn a code into a hard block or a surfaced
    warning from :attr:`code` and :attr:`severity` alone -- nothing here needs
    re-deriving from the members.
    """

    code: str
    """Stable identifier: ``gpmd_missing`` | ``gpmd_index_mismatch`` | ``no_audio`` |
    ``layout_mismatch``."""

    severity: str
    """``"warning"`` (something was dropped or is unusual) or ``"info"``."""

    message: str
    """One line, already naming the offending members.  Safe to show a user verbatim."""

    members: tuple[str, ...]
    """File names of the members responsible, in group order."""


@dataclass(frozen=True, slots=True)
class StreamMapPlan:
    """The ``-map`` arguments for one concat group, derived from **all** its members.

    Built only by :func:`plan_stream_map`.  ``map_args`` is ready to splice into the
    ffmpeg command line; every index in it was probed and cross-checked against every
    member of the group.
    """

    map_args: tuple[str, ...]
    video_index: int
    audio_index: int | None
    gpmd_index: int | None
    """Index actually mapped for telemetry, or ``None`` when telemetry was dropped."""
    gpmd_dropped: bool
    """True when at least one member forced telemetry to be dropped for the whole group."""
    issues: tuple[MapIssue, ...]
    members: tuple[str, ...]
    """File names of every member, in group order."""

    @property
    def has_gpmd(self) -> bool:
        return self.gpmd_index is not None

    @property
    def warnings(self) -> tuple[MapIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    def issue(self, code: str) -> MapIssue | None:
        return next((i for i in self.issues if i.code == code), None)

    def as_list(self) -> list[str]:
        """``map_args`` as a fresh mutable list, for building a command line."""
        return list(self.map_args)


def _name_list(names: Sequence[str], cap: int = 6) -> str:
    """Join file names for a message, capped so one issue stays a readable line."""
    if len(names) <= cap:
        return ", ".join(names)
    return ", ".join(names[:cap]) + f", +{len(names) - cap} more"


def plan_stream_map(members: Sequence[MediaInfo]) -> StreamMapPlan:
    """Derive one ``-map`` set for a whole concat group.

    The concat demuxer builds its stream list from the **first** file and maps every
    later file **by index**.  A map taken from one member therefore silently reroutes
    packets whenever a later member's layout differs -- measured in this library on
    clips ``0494`` (2025-03-08) and ``0500`` (2025-04-06), whose *final* chapters lost
    their ``gpmd`` track, putting ``fdsc`` at index 3.  ``-map 0:3`` there would splice
    chapter 1's telemetry together with the later chapters' ``fdsc`` into a single output
    track claiming to be telemetry.  See invariants doc section 11.

    Policy:

    * ``gpmd`` is mapped **only if every member has it at the same index**.
    * Otherwise it is dropped for the whole group, with a :class:`MapIssue` naming the
      exact members that broke it.  Chapters of one clip are a single continuous
      recording, so refusing to merge is not an option -- dropping telemetry loudly is.
    * Video must be index 0 and audio index 1 in **every** member; otherwise this raises
      :class:`StreamMapError` rather than guessing.
    * Every index comes from the probe.  ``0:v`` / ``0:a`` shorthand is never used: it
      silently maps nothing when a stream type is absent, which is the real case on
      ``GX010373``/``GX010374`` (layout ``('hvc1','tmcd','gpmd')``, no audio at all).
    """
    ordered = list(members)
    if not ordered:
        raise StreamMapError("cannot plan a stream map for an empty group")

    names = tuple(m.path.name for m in ordered)
    issues: list[MapIssue] = []

    # -- video must be index 0 everywhere ---------------------------------------------
    no_video = tuple(m.path.name for m in ordered if m.video is None)
    if no_video:
        raise StreamMapError(f"no video stream in: {', '.join(no_video)}")
    misplaced_video = tuple(
        f"{m.path.name}@{m.video.index}" for m in ordered if m.video is not None and m.video.index != 0
    )
    if misplaced_video:
        raise StreamMapError(
            "video is not stream index 0 in every member, refusing to map by index: "
            + ", ".join(misplaced_video)
        )
    video_index = 0

    # -- audio must be absent everywhere, or index 1 everywhere ------------------------
    with_audio = tuple(m for m in ordered if m.audio is not None)
    if with_audio and len(with_audio) != len(ordered):
        without = tuple(m.path.name for m in ordered if m.audio is None)
        raise StreamMapError(
            "some members have an audio stream and some do not, refusing to map by "
            f"index: missing audio in {', '.join(without)}"
        )
    misplaced_audio = tuple(
        f"{m.path.name}@{m.audio.index}" for m in with_audio if m.audio is not None and m.audio.index != 1
    )
    if misplaced_audio:
        raise StreamMapError(
            "audio is not stream index 1 in every member, refusing to map by index: "
            + ", ".join(misplaced_audio)
        )
    audio_index: int | None = 1 if with_audio else None
    if audio_index is None:
        issues.append(
            MapIssue(
                code="no_audio",
                severity="warning",
                message=(
                    f"no audio track in {'this recording' if len(ordered) == 1 else 'these recordings'}: "
                    f"{', '.join(names)}; the output will be video"
                    + (" + telemetry" if any(m.gpmd_index is not None for m in ordered) else "")
                    + " only"
                ),
                members=names,
            )
        )

    # -- telemetry: unanimous index, or dropped for the whole group ---------------------
    missing_gpmd = tuple(m.path.name for m in ordered if m.gpmd_index is None)
    gpmd_indices = {m.gpmd_index for m in ordered if m.gpmd_index is not None}
    gpmd_index: int | None = None

    if missing_gpmd:
        issues.append(
            MapIssue(
                code="gpmd_missing",
                severity="warning",
                message=(
                    "telemetry dropped for the whole group: no gpmd track in "
                    f"{_name_list(missing_gpmd)}"
                    f" ({len(missing_gpmd)} of {len(ordered)} member"
                    f"{'s' if len(ordered) != 1 else ''}). The concat demuxer maps later "
                    "files by index, so mapping gpmd here would splice another track's "
                    "packets into the telemetry output."
                ),
                members=missing_gpmd,
            )
        )
    elif len(gpmd_indices) > 1:
        detail = _name_list([f"{m.path.name}@{m.gpmd_index}" for m in ordered])
        issues.append(
            MapIssue(
                code="gpmd_index_mismatch",
                severity="warning",
                message=(
                    "telemetry dropped for the whole group: gpmd sits at different "
                    f"stream indices across members ({detail}), and the concat demuxer "
                    "maps later files by index."
                ),
                members=names,
            )
        )
    else:
        gpmd_index = gpmd_indices.pop()

    # -- informational: layouts differing without breaking the map ----------------------
    by_layout: dict[tuple[str, ...], list[str]] = {}
    for m in ordered:
        by_layout.setdefault(m.stream_layout, []).append(m.path.name)
    if len(by_layout) > 1:
        # Group by layout rather than listing every member: an 11-chapter clip would
        # otherwise produce an unreadable line.
        detail = "; ".join(
            f"({','.join(layout)}) in {_name_list(group, 3)}" for layout, group in by_layout.items()
        )
        issues.append(
            MapIssue(
                code="layout_mismatch",
                severity="warning",
                message=f"members do not share one stream layout: {detail}",
                members=names,
            )
        )

    args: list[str] = ["-map", f"0:{video_index}"]
    if audio_index is not None:
        args += ["-map", f"0:{audio_index}"]
    if gpmd_index is not None:
        args += ["-map", f"0:{gpmd_index}"]

    return StreamMapPlan(
        map_args=tuple(args),
        video_index=video_index,
        audio_index=audio_index,
        gpmd_index=gpmd_index,
        gpmd_dropped=bool(missing_gpmd) or len(gpmd_indices) > 1,
        issues=tuple(issues),
        members=names,
    )


# --------------------------------------------------------------------------------------
# probing
# --------------------------------------------------------------------------------------


def ffprobe_argv(win_path: str) -> list[str]:
    """The canonical probe command.  ``-of json`` only; see module docstring."""
    return binaries().ffprobe.argv(
        "-v",
        "error",
        "-of",
        "json",
        "-show_streams",
        "-show_format",
        "-show_data_hash",
        "CRC32",
        win_path,
    )


def probe_json(path: WinPath | str | os.PathLike[str], *, timeout: float = _PROBE_TIMEOUT) -> dict[str, Any]:
    """Run ffprobe against one file and return the parsed JSON document (uncached)."""
    wp = WinPath.of(path)
    try:
        proc = run(ffprobe_argv(wp.win), timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"{wp.name}: ffprobe timed out after {timeout}s") from exc
    except OSError as exc:
        raise ProbeError(f"{wp.name}: cannot run ffprobe: {exc}") from exc
    if proc.returncode != 0:
        raise ProbeError(
            f"{wp.name}: ffprobe exited {proc.returncode}: {(proc.stderr or '').strip()[:600]}"
        )
    try:
        document = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise ProbeError(f"{wp.name}: ffprobe returned unparseable JSON: {exc}") from exc
    if not isinstance(document, dict) or "streams" not in document:
        raise ProbeError(f"{wp.name}: ffprobe JSON has no 'streams' key")
    return document


def parse_probe_json(document: Mapping[str, Any], path: WinPath) -> MediaInfo:
    """Turn a raw ffprobe JSON document into a :class:`MediaInfo`."""
    raw_streams = document.get("streams")
    if not isinstance(raw_streams, list):
        raise ProbeError(f"{path.name}: ffprobe JSON has no stream list")
    # Sort by index: the concat demuxer maps by index, so index order is the only order
    # that means anything here.
    ordered = sorted(
        (s for s in raw_streams if isinstance(s, Mapping)),
        key=lambda s: _int(s.get("index")) or 0,
    )

    streams: list[StreamInfo] = []
    video: VideoInfo | None = None
    audio: AudioInfo | None = None
    gpmd_index: int | None = None
    tmcd_index: int | None = None

    for node in ordered:
        index = _int(node.get("index"))
        if index is None:
            continue
        codec_type = (_str(node.get("codec_type")) or "unknown").lower()
        codec_tag = (_str(node.get("codec_tag_string")) or "").lower()
        tags = _tags(node)
        handler = tags.get("handler_name")
        extradata = _crc(node.get("extradata_hash"))

        streams.append(
            StreamInfo(
                index=index,
                codec_type=codec_type,
                codec_name=_str(node.get("codec_name")),
                codec_tag=codec_tag,
                handler_name=handler,
                extradata_hash=extradata,
            )
        )

        # gpmd / tmcd resolution: tag first, handler name as a fallback.  Never assume an
        # index -- it is 3 on both cameras today, and that is a coincidence.
        if codec_tag == GPMD_TAG or (
            gpmd_index is None and handler and handler.strip().lower() == GPMD_HANDLER
        ):
            if gpmd_index is None:
                gpmd_index = index
        if codec_tag == TMCD_TAG and tmcd_index is None:
            tmcd_index = index

        if video is None and codec_type == "video":
            video = VideoInfo(
                index=index,
                codec=(_str(node.get("codec_name")) or "").lower(),
                codec_tag=codec_tag,
                width=_int(node.get("width")) or 0,
                height=_int(node.get("height")) or 0,
                pix_fmt=_str(node.get("pix_fmt")),
                profile=_str(node.get("profile")),
                level=_int(node.get("level")),
                avg_frame_rate=_fraction(node.get("avg_frame_rate")),
                r_frame_rate=_fraction(node.get("r_frame_rate")),
                time_base=_fraction(node.get("time_base")),
                extradata_hash=extradata,
                has_b_frames=_int(node.get("has_b_frames")),
                nb_frames=_int(node.get("nb_frames")),
                duration=_float(node.get("duration")),
                bit_rate=_int(node.get("bit_rate")),
                handler_name=handler,
            )
        elif audio is None and codec_type == "audio":
            audio = AudioInfo(
                index=index,
                codec=(_str(node.get("codec_name")) or "").lower(),
                codec_tag=codec_tag,
                sample_rate=_int(node.get("sample_rate")),
                channels=_int(node.get("channels")),
                channel_layout=_str(node.get("channel_layout")),
                sample_fmt=_str(node.get("sample_fmt")),
                profile=_str(node.get("profile")),
                time_base=_fraction(node.get("time_base")),
                extradata_hash=extradata,
                duration=_float(node.get("duration")),
                bit_rate=_int(node.get("bit_rate")),
                handler_name=handler,
            )

    fmt = document.get("format")
    fmt = fmt if isinstance(fmt, Mapping) else {}
    fmt_tags = _tags(fmt)

    return MediaInfo(
        path=path,
        duration=_float(fmt.get("duration")),
        bit_rate=_int(fmt.get("bit_rate")),
        size=_int(fmt.get("size")),
        format_name=_str(fmt.get("format_name")),
        major_brand=fmt_tags.get("major_brand"),
        creation_time=fmt_tags.get("creation_time"),
        firmware=fmt_tags.get("firmware"),
        video=video,
        audio=audio,
        streams=tuple(streams),
        stream_layout=tuple(s.codec_tag for s in streams),
        gpmd_index=gpmd_index,
        tmcd_index=tmcd_index,
        raw=dict(document),
    )


def _resolve_cache(cache: ProbeCache | None, use_cache: bool) -> ProbeCache | None:
    if not use_cache:
        return None
    return cache if cache is not None else default_cache(PROBE_VERSION)


def probe(
    path: WinPath | str | os.PathLike[str],
    *,
    cache: ProbeCache | None = None,
    use_cache: bool = True,
    timeout: float = _PROBE_TIMEOUT,
) -> MediaInfo:
    """Probe one file, using the on-disk cache unless told otherwise."""
    return probe_many([path], cache=cache, use_cache=use_cache, timeout=timeout)[0]


def probe_many(
    paths: Sequence[WinPath | str | os.PathLike[str]] | Iterable[WinPath | str | os.PathLike[str]],
    *,
    cache: ProbeCache | None = None,
    use_cache: bool = True,
    timeout: float = _PROBE_TIMEOUT,
    on_progress: Callable[[int, int, WinPath], None] | None = None,
) -> list[MediaInfo]:
    """Probe a batch of files, in input order.

    Cache lookup is a single batched query, not one per file, so a warm scan of the whole
    library costs a couple of sqlite round trips instead of ~450 ffprobe launches.

    ``on_progress(done, total, path)`` is called after each file.  A cold scan of the
    library is ~60 s at ~150 ms/file, so a caller with a UI needs this; a warm scan
    fires the same callbacks in well under a second.  Exceptions raised by the callback
    are deliberately not caught -- a broken progress reporter should be loud, and it
    cannot corrupt anything here.
    """
    resolved = [WinPath.of(p) for p in paths]
    if not resolved:
        return []

    store = _resolve_cache(cache, use_cache)

    keys: list[CacheKey | None] = []
    for wp in resolved:
        if store is None:
            keys.append(None)
            continue
        try:
            st = os.stat(wp.linux)
        except OSError as exc:
            raise ProbeError(f"{wp.linux}: cannot stat: {exc}") from exc
        keys.append(CacheKey(win_path=wp.win, size=st.st_size, mtime_ns=st.st_mtime_ns))

    cached: dict[CacheKey, dict[str, Any]] = {}
    if store is not None:
        present = [k for k in keys if k is not None]
        if present:
            cached = store.get_many(present)

    fresh: list[tuple[CacheKey | None, Mapping[str, Any]]] = []
    out: list[MediaInfo] = []
    total = len(resolved)
    for done, (wp, key) in enumerate(zip(resolved, keys, strict=True), start=1):
        document: Mapping[str, Any] | None = cached.get(key) if key is not None else None
        if document is None:
            document = probe_json(wp, timeout=timeout)
            fresh.append((key, document))
        out.append(parse_probe_json(document, wp))
        if on_progress is not None:
            on_progress(done, total, wp)

    if store is not None and fresh:
        store.put_many((k, d) for k, d in fresh if k is not None)

    return out
