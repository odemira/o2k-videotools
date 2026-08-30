r"""YouTube retrieval: metadata, whole videos, chapters and time ranges.

The point of this module is **not** downloading.  It is not re-downloading.  Some of the
*Ode to Karting* source footage is gone from disk and the published upload is the only
copy left, so pulling a thirty-second overtake out of a two-hour endurance race has to
cost thirty seconds of transfer, not two hours.  Everything below is arranged around
that.

Every number and behaviour quoted here was **measured on this machine** against the
user's own channel with ``yt-dlp 2026.08.19`` and the scoop ``ffmpeg 9.0.1``.  Where a
measurement contradicts the obvious approach -- and several do -- the measurement wins.

Container
---------

**MKV, not MP4.**  This is the exact opposite of the GoPro rule, and for the exact
opposite reason.  ``docs/ffmpeg-invariants.md`` section 2 disqualifies Matroska for GoPro
output because it cannot carry the ``gpmd`` telemetry data stream.  There is no ``gpmd``
in a YouTube download -- there is nothing but video and audio -- so that objection does
not apply, while YouTube's top tiers are VP9/AV1 + Opus, which MP4 carries badly.
Measured: ``--merge-output-format mp4`` on a 2160p60 VP9 + Opus pair does **not**
re-encode on ffmpeg 9.0.1; it remuxes to a ``vp09``/``Opus`` MP4 in 14.5 s.  The file is
valid and ``ffprobe`` reads it, but ``vp09``-in-MP4 is not openable by Premiere Pro,
QuickTime or Windows' own players.  So :attr:`DownloadOptions.container` defaults to
``mkv`` and ``mp4`` is offered with a loud warning rather than forbidden.

Format selection -- the HLS trap
--------------------------------

The obvious selector, ``-f "bv*+ba/b" -S "res,fps,hdr:12,vcodec,br,acodec,asr"``,
**hangs** on this channel.  Measured on ``s17lTL-4-nc`` (2 h 19 m, 4K60): that sort picks
format **628**, which is ``m3u8_native`` HLS, because YouTube advertises the same 2160p60
VP9 encode twice -- once as a range-addressable ``https`` URL (itag 315, ``tbr`` 18477)
and once through an HLS manifest (itag 628, manifest ``tbr`` 28621).  ``br`` ranks the
inflated manifest bitrate first.  Handing that to ``--download-sections`` puts ffmpeg's
``hls`` demuxer into an infinite retry loop::

    [hls] keepalive request failed for '...index.m3u8/...seg.ts' with error:
          'Invalid argument' when opening url, retrying with new connection
    [https] Cannot reuse HTTP connection for different host: rr3---... != rr2---...

**0 bytes transferred in 180 s**, and it never terminates on its own.

The fix is to pin the protocol.  Note that the pin cannot be ``http_dash_segments``:
this channel exposes **no** ``http_dash_segments`` formats at all, so
``-f "bv*[protocol^=http_dash]+ba[protocol^=http_dash]"`` selects nothing and fails.
YouTube's range-addressable DASH representations are reported by yt-dlp with
``protocol == "https"``, so :data:`FORMAT_SELECTOR` pins ``protocol^=https`` and
deliberately offers **no HLS fallback** -- a fallback that silently hangs is worse than a
refusal.  :func:`preflight` additionally hard-blocks a section download whose resolved
format is ``m3u8``.

Does ``--download-sections`` really transfer only what is asked for?
--------------------------------------------------------------------

Yes, on the ``https`` formats -- measured directly from ffmpeg's own I/O counters rather
than inferred.  Pulling ``01:00:00``-``01:00:30`` from the 2 h 19 m 4K video::

    Statistics: 76201331 bytes read, 1 seeks
    3 connections, 3 requests, 0 retries, 0 reconnections, 1 redirect
    Range: bytes=0-            (header + cues, 49152 bytes read)
    Range: bytes=9790004365-   (one seek straight to the section)
    time=00:00:30.00

76.2 MB out of a 19.26 GB file: **0.396 % transferred for 0.360 % of the duration**, and
``duration x tbr`` predicts 69.29 MB, so the ratio is 1.10.  The whole run took 24.2 s
against a measured single-connection throughput of 4.19 MB/s -- the full file would have
taken 77 minutes.  ``curl`` confirms the server side independently:
``206 Partial Content``, ``Content-Range: bytes 10000000000-10001048575/19256268980``.

Sections are padded at the head, never the tail
-----------------------------------------------

yt-dlp drives sections with ``ffmpeg -ss <start> -t <len>`` **before** ``-i``, so ffmpeg
seeks back to the keyframe at or before ``start`` and copies from there.  You always get
*more* than you asked for, at the front:

===============================  ==========  =========  =========
request                          asked       delivered  head pad
===============================  ==========  =========  =========
``*01:00:00-01:00:10`` (2160p)   10.000 s    12.412 s   2.412 s
``*01:00:00-01:00:30`` (2160p)   30.000 s    32.428 s   2.428 s
``*00:05:00-00:05:20``  (480p)   20.000 s    29.991 s   9.991 s
===============================  ==========  =========  =========

The pad is constant per file (the two 2160p rows agree to one frame), which is what makes
``head_pad = delivered - requested`` a sound measurement, but it is **not small and not
predictable**: 9.99 s of pad on a 20 s request is a 50 % overhead.  Worse, the two streams
seek independently -- in the 480p case the container starts at the audio's seek point and
the first *video* packet sits 4.266 s into the file.  :class:`SectionOutcome` therefore
reports the delivered start for the container and for the video track separately, both
computed from a probe of the finished file, and never assumes the request was honoured
exactly.

Trimming that pad away: why the GoPro snap-up rule inverts here
---------------------------------------------------------------

``--force-keyframes-at-cuts`` is **off** and stays off: it forces a full re-encode of a
4K60 VP9 stream.  The lossless alternative is to cut on a probed keyframe, which is what
``timeline.build_plan`` does -- and its rule (invariants section 3) is *snap the inpoint
UP*.  That rule is correct for GoPro because there the user is **deleting dead time**, so
overshooting into the action is the safe direction.

Here the intent is inverted: the user is **targeting a moment**, so overshooting *loses*
it.  Measured on the 4K section file, the keyframes are at ``0.000`` and ``6.006`` while
the requested start sits at ``2.428`` -- snapping up would begin the clip **3.578 s after
the moment that was asked for**.  For a thirty-second overtake that is a ruined clip.

So the default is :data:`TRIM_NONE`: keep the pad, and *report* it, because a clip that
starts early is merely untidy while a clip that starts late is wrong.  :data:`TRIM_KEYFRAME`
runs the lossless single-pass trim through ``timeline.build_plan`` + ``concat.py`` for the
cases where an exact-ish head matters more, and refuses when the overshoot would exceed
:data:`MAX_SNAP_OVERSHOOT` rather than quietly cutting past the action.

Authentication
--------------

``--cookies-from-browser edge`` **fails on this machine whenever Edge is running**::

    ERROR: Could not copy Chrome cookie database.  (exit status 1)

Background ``msedgewebview2.exe`` processes hold ``User Data/Default/Network/Cookies``
open -- they persist with the Edge browser closed, so it is effectively always unreadable
even from the WSL side (``Permission denied``), so a copy-the-profile workaround does not
help either.  Eight ``msedge.exe`` processes were live during the measurement -- and this
app *itself* launches Edge (``msedge.exe --app=...``), so "Edge is running" is the normal
state.  Left unguarded, a cookie default would take down every single download.

The handling is therefore: cookies are still the **default**, but they are probed first
with a **free, entirely offline** check (a URL-less ``--cookies-from-browser <b>
--cookies <tmp>`` invocation exercises the extractor and touches no network, ~2 s), and a
failure downgrades to anonymous with a loud note instead of aborting.  A live download
that trips the cookie error anyway is retried once without cookies -- the failure happens
at startup, before any bytes, so the retry is cheap.  :class:`CookieSource` also accepts
an exported ``cookies.txt``, which is the only thing that works while Edge is open.

Two traps in yt-dlp's output channels
-------------------------------------

**``--print`` silently destroys non-ASCII.**  Measured: ``--print title`` for
``SWS Sprints @ KIP Palmela | 🚜 + 💥 = 🚀 in Final B and P17 to 🥇`` comes back as
``SWS Sprints @ KIP Palmela |  +  =  in Final B and P17 to`` -- every emoji dropped, no
error, exit 0.  ``PYTHONIOENCODING=utf-8`` and ``PYTHONUTF8=1`` do not help.  The real
filename on disk is fine; only the reporting channel is lossy, which is precisely the
kind of bug that renames a 19 GB file to the wrong thing.  ``--print-to-file`` writes
correct UTF-8 (with CRLF), and ``--dump-single-json`` is safe because yt-dlp emits
ASCII-escaped JSON.  **This module never uses ``--print``.**

**yt-dlp picks the wrong ffmpeg.**  Left alone it resolves ``ffmpeg`` from ``PATH`` and
finds ``c:\programdata\chocolatey\...\ffmpeg.exe``, which is **7.1.1-essentials** -- not
the ``9.0.1-full`` scoop build every measurement in ``docs/ffmpeg-invariants.md`` was
taken against.  ``--ffmpeg-location`` is passed on every invocation, pinned to
``winexec.binaries().ffmpeg``.

Cancellation
------------

``docs/ffmpeg-invariants.md`` section 10 says to write ``q\n`` to stdin.  **That does not
work here**: measured, yt-dlp does not forward stdin to the ffmpeg it spawns, and a
section download was still running 30 s after ``q``.  The process tree is also five deep
and crosses two shims::

    wsl relay -> yt-dlp.exe (scoop shim) -> yt-dlp.exe (real) -> yt-dlp.exe (child)
              -> ffmpeg.exe (shim) -> ffmpeg.exe (real, chocolatey)

A kill aimed only at direct children left four orphans holding a 281 MB partial file.
:meth:`DownloadJob.cancel` therefore goes straight to a PowerShell kill that matches on
the **work directory and the video id** -- both of which appear in every process in the
tree, including ffmpeg's output path -- expands the match to all descendants, and stops
them leaf-first.  A GoPro render can never be caught by that filter: it has neither
string in its command line.

Ownership and boundaries
------------------------

``winexec.py`` builds every Windows path (this module only ever reads ``.win`` off a
:class:`~o2k.winexec.WinPath`), ``concat.py`` writes the one ffconcat script the local
trim needs, and nothing here is ever run through a shell.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .concat import WORK_DIRNAME as CONCAT_WORK_DIRNAME
from .concat import sweep_work_dir, work_dir_for, write_script
from .jobs import Progress
from .keyframes import KeyframeIndex, Snap, default_index
from .probe import MediaInfo, ProbeError, parse_probe_json, probe_json
from .probecache import SQLITE_AVAILABLE, CacheKey, ProbeCache, cache_dir
from .timeline import RenderPlan, TimelineMember, build_plan
from .winexec import WinPath, binaries, popen, run

__all__ = [
    "AUDIO_ONLY_SELECTOR",
    "DEFAULT_DEST",
    "FORMAT_SELECTOR",
    "FORMAT_SORT",
    "MAX_SNAP_OVERSHOOT",
    "METADATA_CACHE_VERSION",
    "TRIM_KEYFRAME",
    "TRIM_NONE",
    "WORK_DIRNAME",
    "AuthError",
    "Chapter",
    "Check",
    "CookieSource",
    "DownloadError",
    "DownloadJob",
    "DownloadOptions",
    "DownloadRequest",
    "DownloadUnit",
    "FormatInfo",
    "MetadataCache",
    "MetadataError",
    "PreflightError",
    "Progress",
    "Section",
    "SectionOutcome",
    "Selection",
    "TrimResult",
    "UnitResult",
    "VideoMeta",
    "YouTubeError",
    "chapter_sections",
    "default_metadata_cache",
    "fetch_metadata",
    "format_timestamp",
    "list_partials",
    "parse_timestamp",
    "plan_download",
    "preflight",
    "probe_cookies",
    "reset_metadata_cache",
    "resolve_selection",
    "sweep_partials",
    "trim_locally",
]

log = logging.getLogger("o2k.youtube")


# --------------------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------------------

#: Settled default, configurable via :attr:`DownloadOptions.dest`.  Deliberately *not*
#: under ``/mnt/d/VideoMaking/GoPro/``: nothing in this repo may write there.
DEFAULT_DEST = "/mnt/d/VideoMaking/Ode to Karting"

#: Protocol-pinned, with no HLS fallback.  See the module docstring: an unpinned selector
#: chooses an ``m3u8_native`` format on this channel and then hangs forever inside
#: ``--download-sections``.  ``http_dash_segments`` is NOT the right pin -- this channel
#: publishes none.  yt-dlp labels YouTube's range-addressable DASH URLs ``https``.
FORMAT_SELECTOR = "bv*[protocol^=https]+ba[protocol^=https]/b[protocol^=https]"

AUDIO_ONLY_SELECTOR = "ba[protocol^=https]/b[protocol^=https]"

#: The user's sort string, kept verbatim.  One measured consequence worth knowing: ``br``
#: ranks ahead of ``acodec``, so on this channel it prefers itag 140 (AAC, 129 kbps) over
#: itag 251 (Opus, 93 kbps).  Move ``acodec`` before ``br`` to invert that.
FORMAT_SORT = "res,fps,hdr:12,vcodec,br,acodec,asr"

#: Mandatory writing to NTFS over 9p.  ``--trim-filenames`` counts **code points**, not
#: bytes and not UTF-16 units -- measured: ``--trim-filenames 40`` yields a 40-character
#: stem that is 51 UTF-8 bytes and 43 UTF-16 units for an emoji title.  Windows'
#: MAX_PATH counts UTF-16 units, so a flat 180 is not actually safe for a title made of
#: emoji; :func:`_trim_budget` derives the real number from the destination path.
FILENAME_TRIM_DEFAULT = 180

#: Windows MAX_PATH is 260 UTF-16 units including the terminating NUL.  Leave room for
#: the ``.part``/``.fNNN`` suffixes yt-dlp appends while working.
MAX_PATH_UNITS = 255
_PART_SUFFIX_UNITS = 24

#: Work directory under the destination.  ``.part`` files live here so a cancelled or
#: crashed run can resume, and so the publish step is a same-volume ``os.replace``.
WORK_DIRNAME = ".o2k-yt"

#: CLAUDE.md rule 5: nothing writes under the GoPro library.  A YouTube download landing
#: there would also be picked up by the next library scan.
FORBIDDEN_DEST_PREFIX = "/mnt/d/VideoMaking/GoPro"


def validate_dest(dest: WinPath) -> None:
    """Refuse a destination inside the GoPro library.

    Called by :func:`plan_download` *before* it creates anything, and again from
    :func:`preflight`.  The duplication is deliberate: preflight runs after planning, so
    on its own it could only report a directory that already existed.
    """
    if dest.linux.rstrip("/").startswith(FORBIDDEN_DEST_PREFIX):
        raise PreflightError(
            f"refusing to write into {dest.linux}: that tree holds irreplaceable GoPro "
            "sources and merged outputs, and the next library scan would try to read the "
            "download as footage."
        )

#: ``.<name>.o2k-<uuid>.partial.<ext>`` -- distinct from ``render.PARTIAL_RE``, which
#: matches ``.partial.mp4`` only, so the two sweeps never touch each other's files.
PARTIAL_RE = re.compile(
    r"^\..*\.o2k-(?P<job>[0-9a-fA-F-]{8,36})\.partial\.(?P<ext>mkv|mp4|webm|m4a|opus)$"
)

#: Bump when the metadata command line changes; it partitions the on-disk cache.
METADATA_CACHE_VERSION = 1

#: Metadata older than this is re-fetched.  Formats carry signed, expiring URLs (~6 h),
#: but chapters and duration do not, so a stale entry is still useful for planning.
METADATA_MAX_AGE = 6 * 3600

TRIM_NONE = "none"
"""Keep exactly what was delivered, pad included, and report the offset."""

TRIM_KEYFRAME = "keyframe"
"""Lossless single-pass trim onto a probed keyframe at or after the requested start."""

#: Refuse a keyframe trim that would start the clip more than this far past the request.
#: Measured worst case on a 4K section file: 3.578 s.  Silently losing that much of a
#: thirty-second overtake is the failure this constant exists to prevent.
MAX_SNAP_OVERSHOOT = 1.5

_METADATA_TIMEOUT = 180.0
_SIMULATE_TIMEOUT = 120.0
_COOKIE_PROBE_TIMEOUT = 90.0

#: How long the tree kill gets before we give up on the WSL-side relay too.
KILL_GRACE = 20.0

_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"

_STDERR_KEEP = 400

#: Unique prefix on our ``--progress-template`` line, so it cannot be confused with any
#: other yt-dlp output.
_PROGRESS_PREFIX = "O2KPROG"

_PROGRESS_TEMPLATE = (
    _PROGRESS_PREFIX
    + " status=%(progress.status)s db=%(progress.downloaded_bytes)s"
    " tb=%(progress.total_bytes)s tbe=%(progress.total_bytes_estimate)s"
    " spd=%(progress.speed)s eta=%(progress.eta)s frag=%(progress.fragment_index)s"
    " fragc=%(progress.fragment_count)s"
)

#: ``-progress pipe:2 -nostats`` on the *output* side of the ffmpeg yt-dlp spawns for a
#: section download.  Without this a section download reports **one** progress line, at
#: ``status=finished`` -- measured.  With it, ffmpeg emits the same ``total_size`` /
#: ``out_time_us`` key=value blocks that ``jobs.py`` already parses, so the UI gets one
#: progress model for renders and downloads alike.
_FFMPEG_PROGRESS_ARGS = "ffmpeg_o:-progress pipe:2 -nostats"

_KV_RE = re.compile(r"^([A-Za-z0-9_]+)=(.*)$")

_COOKIE_FAILURE_MARKERS = (
    "could not copy",
    "could not find",
    "failed to decrypt",
    "unsupported browser",
    "permission denied",
    "cookie database",
)


# --------------------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------------------


class YouTubeError(RuntimeError):
    """Base class for every failure raised by this module."""


class MetadataError(YouTubeError):
    """Metadata could not be fetched or parsed."""


class AuthError(YouTubeError):
    """Cookies were required and could not be obtained."""


class PreflightError(YouTubeError):
    """A hard-blocking preflight check failed.  Nothing was downloaded."""


class DownloadError(YouTubeError):
    """A download process failed, or wrote a file that did not verify."""


# --------------------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------------------


def parse_timestamp(value: str | float | int) -> float:
    """``90``/``1:30``/``00:01:30.500`` -> seconds.

    Accepts a bare number, ``MM:SS`` and ``HH:MM:SS``, with an optional fractional part.
    Raises rather than guessing: a mis-parsed timestamp is a silently wrong cut.
    """
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds < 0:
            raise YouTubeError(f"negative timestamp: {value!r}")
        return seconds
    text = str(value).strip()
    if not text:
        raise YouTubeError("empty timestamp")
    if text.lower() == "inf":
        raise YouTubeError("'inf' is only meaningful as a section end; use end=None")
    negative = text.startswith("-")
    if negative:
        raise YouTubeError(
            f"negative timestamp {text!r}: express 'from the end' with "
            "Section(..., from_end=True), not a negative number"
        )
    parts = text.split(":")
    if len(parts) > 3:
        raise YouTubeError(f"unparseable timestamp: {value!r}")
    try:
        numbers = [float(p) for p in parts]
    except ValueError as exc:
        raise YouTubeError(f"unparseable timestamp: {value!r}") from exc
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60.0 + number
    if seconds < 0:
        raise YouTubeError(f"negative timestamp: {value!r}")
    return seconds


def format_timestamp(seconds: float) -> str:
    """Seconds -> ``HH:MM:SS.mmm``, the form ``--download-sections`` accepts."""
    if seconds < 0:
        raise YouTubeError(f"cannot format a negative timestamp: {seconds}")
    whole = int(seconds)
    millis = round((seconds - whole) * 1000)
    if millis == 1000:  # rounding carried
        whole += 1
        millis = 0
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


# --------------------------------------------------------------------------------------
# value types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Chapter:
    """One entry of the cached ``chapters[]`` array.

    ``start``/``end`` come from the JSON as numbers.  The title is carried for display
    **only** -- never for selection.  Real titles on this channel contain emoji and
    ``｜`` (U+FF5C), and yt-dlp's own ``--download-sections`` chapter mode is a *regex*
    over the title, which is exactly the fragile path this module avoids.
    """

    index: int
    title: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def describe(self) -> str:  # pragma: no cover - display only
        return (
            f"{self.index + 1:>2}. {format_timestamp(self.start)}"
            f"-{format_timestamp(self.end)} ({self.duration:7.1f}s)  {self.title}"
        )


@dataclass(frozen=True, slots=True)
class FormatInfo:
    """One available format, as advertised in the cached metadata."""

    format_id: str
    ext: str
    protocol: str
    vcodec: str
    acodec: str
    width: int | None
    height: int | None
    fps: float | None
    tbr: float | None
    """Average bitrate in kbit/s, as advertised.  Used to plan bytes, never to cut."""

    filesize: int | None
    format_note: str

    @property
    def has_video(self) -> bool:
        return bool(self.vcodec) and self.vcodec != "none"

    @property
    def has_audio(self) -> bool:
        return bool(self.acodec) and self.acodec != "none"

    @property
    def is_hls(self) -> bool:
        """``m3u8``/``m3u8_native``.  A section download on one of these hangs."""
        return "m3u8" in self.protocol

    @property
    def is_range_addressable(self) -> bool:
        """A plain ``https`` URL, which YouTube serves with HTTP Range.

        Measured: ``206 Partial Content`` with an exact ``Content-Range`` on a byte
        offset 10 GB into a 19.26 GB file.
        """
        return self.protocol.startswith("https") or self.protocol.startswith("http_dash")

    def bytes_for(self, seconds: float) -> int:
        """``duration x tbr``.  An estimate, and labelled as one everywhere it is used."""
        if not self.tbr or seconds <= 0:
            return 0
        return int(self.tbr * 1000.0 * seconds / 8.0)

    def describe(self) -> str:  # pragma: no cover - display only
        size = f"{self.filesize / 1024**3:.2f} GiB" if self.filesize else "?"
        res = f"{self.width}x{self.height}" if self.width else "audio only"
        return (
            f"{self.format_id:>5}  {self.ext:5} {res:>11} {self.fps or '':>5} "
            f"{self.vcodec[:14]:14} {self.acodec[:10]:10} {self.tbr or 0:9.1f}k "
            f"{self.protocol:14} {size:>10}"
        )


@dataclass(frozen=True, slots=True)
class VideoMeta:
    """Everything downstream needs, extracted once from one metadata fetch."""

    video_id: str
    title: str
    duration: float
    uploader: str
    channel: str
    channel_id: str
    upload_date: str
    webpage_url: str
    availability: str
    is_live: bool
    chapters: tuple[Chapter, ...]
    formats: tuple[FormatInfo, ...]
    fetched_at: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def has_chapters(self) -> bool:
        return bool(self.chapters)

    @property
    def age(self) -> float:
        return time.time() - self.fetched_at if self.fetched_at else float("inf")

    @property
    def urls_probably_expired(self) -> bool:
        """Format URLs are signed and expire; chapters and duration do not."""
        return self.age > METADATA_MAX_AGE

    def chapter(self, number: int) -> Chapter:
        """1-based chapter lookup, because that is how the UI numbers them."""
        if not self.chapters:
            raise YouTubeError(f"{self.video_id}: this video has no chapters")
        if number < 1 or number > len(self.chapters):
            raise YouTubeError(
                f"{self.video_id}: chapter {number} does not exist; "
                f"there are {len(self.chapters)} (1-{len(self.chapters)})"
            )
        return self.chapters[number - 1]

    def describe(self) -> str:  # pragma: no cover - display only
        lines = [
            f"{self.title}",
            f"  id {self.video_id}  {format_timestamp(self.duration)}  "
            f"{self.uploader}  {self.availability}",
        ]
        lines += [f"  {c.describe()}" for c in self.chapters]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Section:
    """One requested span, in the source video's own timeline.

    ``from_end`` expresses ``--download-sections "*-00:02:00-inf"`` -- the last two
    minutes -- which is a distinct thing from a negative number and is kept distinct so
    nothing downstream has to guess.
    """

    start: float
    end: float | None = None
    """``None`` means "to the end of the video" (``inf`` in the section spec)."""

    from_end: bool = False
    """``start`` (and ``end``) are measured backwards from the end of the video."""

    label: str = ""
    """Human name -- a chapter title, or ``"last 2m"``.  Display only."""

    chapter_index: int | None = None

    def resolved(self, duration: float) -> tuple[float, float]:
        """Absolute ``(start, end)`` in the source timeline, clamped to the video."""
        if duration <= 0:
            raise YouTubeError("cannot resolve a section against a zero-length video")
        if self.from_end:
            start = duration - self.start
            end = duration if self.end is None else duration - self.end
        else:
            start = self.start
            end = duration if self.end is None else self.end
        start = max(0.0, min(start, duration))
        end = max(0.0, min(end, duration))
        if end <= start:
            raise YouTubeError(
                f"section {self.describe()} resolves to {start:.3f}-{end:.3f}, "
                "which is empty or reversed"
            )
        return start, end

    def duration_for(self, duration: float) -> float:
        start, end = self.resolved(duration)
        return end - start

    def spec(self, duration: float) -> str:
        """The ``--download-sections`` argument.

        The negative form is emitted verbatim for ``from_end`` rather than resolved to
        absolute times: yt-dlp computes it against the true duration, which is a better
        source of truth than our cached copy if the two ever disagree.
        """
        if self.from_end:
            tail = "inf" if self.end is None else f"-{format_timestamp(self.end)}"
            return f"*-{format_timestamp(self.start)}-{tail}"
        start, end = self.resolved(duration)
        end_text = "inf" if self.end is None else format_timestamp(end)
        return f"*{format_timestamp(start)}-{end_text}"

    def describe(self) -> str:  # pragma: no cover - display only
        if self.from_end:
            head = f"last {self.start:.0f}s"
        else:
            end = "end" if self.end is None else format_timestamp(self.end)
            head = f"{format_timestamp(self.start)}-{end}"
        return f"{head}{' (' + self.label + ')' if self.label else ''}"


@dataclass(frozen=True, slots=True)
class CookieSource:
    """Where cookies come from, and whether they are known to work.

    Default is ``browser="edge"``, per the user's request -- some target videos on their
    own channel are unlisted, and cookies also reduce bot-check failures.  It is probed
    before use because on this machine it fails outright whenever Edge is running, which
    is essentially always (see the module docstring).
    """

    browser: str | None = "edge"
    profile: str | None = None
    """Optional profile name or directory, e.g. a copy made while Edge was closed."""

    cookie_file: str | None = None
    """An exported ``cookies.txt``.  The only thing that works with Edge open."""

    enabled: bool = True

    @classmethod
    def disabled(cls) -> CookieSource:
        return cls(browser=None, enabled=False)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.browser or self.cookie_file)

    def args(self) -> list[str]:
        """argv fragment.  A cookie file wins over a browser if both are set."""
        if not self.active:
            return []
        if self.cookie_file:
            return ["--cookies", WinPath.of(self.cookie_file).win]
        spec = self.browser or ""
        if self.profile:
            spec = f"{spec}:{self.profile}"
        return ["--cookies-from-browser", spec]

    def describe(self) -> str:  # pragma: no cover - display only
        if not self.active:
            return "anonymous (no cookies)"
        if self.cookie_file:
            return f"cookies from file {self.cookie_file}"
        return f"cookies from browser {self.browser}{':' + self.profile if self.profile else ''}"


@dataclass(frozen=True, slots=True)
class CookieStatus:
    """Result of the offline cookie probe."""

    source: CookieSource
    usable: bool
    message: str = ""

    @property
    def effective(self) -> CookieSource:
        """The source to actually use: the original, or a disabled one."""
        return self.source if self.usable else CookieSource.disabled()


@dataclass(frozen=True, slots=True)
class DownloadOptions:
    """Everything the user can turn on or off for one retrieval."""

    dest: str = DEFAULT_DEST
    container: str = "mkv"
    """``mkv`` (default, correct) or ``mp4`` (compatible-looking, actually worse)."""

    format_selector: str = FORMAT_SELECTOR
    format_sort: str = FORMAT_SORT
    audio_only: bool = False

    cookies: CookieSource = field(default_factory=CookieSource)
    overwrite: bool = False
    """Off by default.  Nothing here silently replaces an existing file."""

    trim: str = TRIM_NONE
    """:data:`TRIM_NONE` or :data:`TRIM_KEYFRAME` -- see the module docstring."""

    split_chapters: bool = False
    """One file per chapter, from a single whole-video pass."""

    output_template: str = "%(title)s [%(id)s].%(ext)s"
    trim_filenames: int = FILENAME_TRIM_DEFAULT
    limit_rate: str | None = None
    concurrent_fragments: int = 1
    extra_args: tuple[str, ...] = ()
    """Escape hatch for experiments.  Never populated by the app."""

    @property
    def is_mp4(self) -> bool:
        return self.container.lower() in ("mp4", "m4v")

    def selector(self) -> str:
        return AUDIO_ONLY_SELECTOR if self.audio_only else self.format_selector


@dataclass(frozen=True, slots=True)
class Selection:
    """Which formats yt-dlp resolved for this request, decided offline.

    Resolved by asking yt-dlp itself against the *cached* metadata
    (``--load-info-json --simulate``): reimplementing its selector here would be a
    second, subtly different implementation of the one thing that must not be guessed.
    """

    format_id: str
    formats: tuple[FormatInfo, ...]

    @property
    def video(self) -> FormatInfo | None:
        return next((f for f in self.formats if f.has_video), None)

    @property
    def audio(self) -> FormatInfo | None:
        return next((f for f in self.formats if f.has_audio and not f.has_video), None)

    @property
    def any_hls(self) -> bool:
        return any(f.is_hls for f in self.formats)

    @property
    def all_range_addressable(self) -> bool:
        return bool(self.formats) and all(f.is_range_addressable for f in self.formats)

    @property
    def tbr(self) -> float:
        return sum(f.tbr or 0.0 for f in self.formats)

    def bytes_for(self, seconds: float) -> int:
        return sum(f.bytes_for(seconds) for f in self.formats)

    @property
    def full_bytes(self) -> int:
        known = [f.filesize for f in self.formats if f.filesize]
        return sum(known) if len(known) == len(self.formats) else 0

    def describe(self) -> str:  # pragma: no cover - display only
        return " + ".join(
            f"{f.format_id} ({f.protocol}, {f.vcodec if f.has_video else f.acodec}, "
            f"{f.tbr or 0:.0f}k)"
            for f in self.formats
        ) or self.format_id


@dataclass(frozen=True, slots=True)
class DownloadUnit:
    """One output file.  A whole video, one section, or one chapter."""

    index: int
    kind: str
    """``full`` | ``section`` | ``split-chapters``."""

    section: Section | None
    output_dir: WinPath
    """Destination directory.  The final filename is whatever yt-dlp sanitises to."""

    work_dir: WinPath
    """Where ``.part`` files and the finished-but-unpublished file live."""

    planned_bytes: int
    planned_duration: float
    label: str = ""

    @property
    def is_section(self) -> bool:
        return self.section is not None


@dataclass(frozen=True, slots=True)
class DownloadRequest:
    """A fully resolved retrieval, ready for :func:`preflight` and :class:`DownloadJob`."""

    meta: VideoMeta
    selection: Selection
    units: tuple[DownloadUnit, ...]
    options: DownloadOptions
    cookies: CookieStatus
    info_json: WinPath | None = None
    """Cached metadata on disk, reused with ``--load-info-json`` where it is safe to."""

    @property
    def planned_bytes(self) -> int:
        return sum(u.planned_bytes for u in self.units)

    @property
    def planned_duration(self) -> float:
        return sum(u.planned_duration for u in self.units)

    @property
    def has_sections(self) -> bool:
        return any(u.is_section for u in self.units)

    @property
    def dest(self) -> WinPath:
        return self.units[0].output_dir

    def describe(self) -> str:  # pragma: no cover - display only
        lines = [
            f"{self.meta.title}  [{self.meta.video_id}]",
            f"  formats: {self.selection.describe()}",
            f"  auth:    {self.cookies.effective.describe()}",
            f"  dest:    {self.dest.linux}",
            f"  plan:    {len(self.units)} file(s), "
            f"{self.planned_duration:.0f}s, ~{self.planned_bytes / 1024**2:.0f} MiB",
        ]
        for unit in self.units:
            span = unit.section.describe() if unit.section else "whole video"
            lines.append(f"    [{unit.index + 1}] {unit.kind}: {span}")
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class SectionOutcome:
    """What a section download actually delivered, measured from the finished file.

    Never assume the request was honoured: yt-dlp seeks with ``ffmpeg -ss`` before
    ``-i``, so the head is padded back to a keyframe by an amount that is constant per
    file but ranged from 2.4 s to 10.0 s across the videos measured here, and the video
    and audio tracks seek independently.
    """

    requested_start: float
    requested_end: float
    delivered_duration: float
    """Container duration of the file that was written."""

    video_first_pts: float
    """First video packet's pts inside the delivered file.  Often > 0."""

    @property
    def requested_duration(self) -> float:
        return self.requested_end - self.requested_start

    @property
    def head_pad(self) -> float:
        """Extra content at the front.  The tail is accurate; measured twice."""
        return max(0.0, self.delivered_duration - self.requested_duration)

    @property
    def actual_start(self) -> float:
        """Source timestamp of file offset 0."""
        return max(0.0, self.requested_end - self.delivered_duration)

    @property
    def actual_video_start(self) -> float:
        """Source timestamp of the first *video* frame, which may be later still."""
        return self.actual_start + self.video_first_pts

    @property
    def local_offset_of_request(self) -> float:
        """Where the requested start sits inside the delivered file."""
        return max(0.0, self.requested_start - self.actual_start)

    def describe(self) -> str:  # pragma: no cover - display only
        return (
            f"asked {format_timestamp(self.requested_start)}"
            f"-{format_timestamp(self.requested_end)} "
            f"({self.requested_duration:.3f}s); got {self.delivered_duration:.3f}s "
            f"starting at {format_timestamp(self.actual_start)} "
            f"({-self.head_pad:+.3f}s), first video frame at "
            f"{format_timestamp(self.actual_video_start)}"
        )


@dataclass(frozen=True, slots=True)
class TrimResult:
    """Outcome of the optional lossless local trim."""

    applied: bool
    output: WinPath | None
    requested_start: float
    resolved_start: float
    """Source timestamp actually cut to.  Always a probed keyframe when applied."""

    duration: float = 0.0
    snaps: tuple[Snap, ...] = ()
    message: str = ""

    @property
    def overshoot(self) -> float:
        return self.resolved_start - self.requested_start


@dataclass(frozen=True, slots=True)
class UnitResult:
    """One finished (or abandoned) output file."""

    unit: int
    kind: str
    status: str
    outputs: tuple[WinPath, ...] = ()
    sizes: tuple[int, ...] = ()
    size: int = 0
    duration: float = 0.0
    section: SectionOutcome | None = None
    trim: TrimResult | None = None
    message: str = ""
    verification: tuple[str, ...] = ()

    @property
    def published(self) -> bool:
        return self.status in ("completed", "skipped")


@dataclass(slots=True)
class JobResult:
    job_id: str
    status: str
    units: tuple[UnitResult, ...] = ()
    elapsed: float = 0.0
    messages: tuple[str, ...] = ()
    stderr_tail: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    @property
    def outputs(self) -> tuple[WinPath, ...]:
        return tuple(p for u in self.units for p in u.outputs if u.published)

    def describe(self) -> str:  # pragma: no cover - display only
        lines = [f"job {self.job_id}: {self.status} in {self.elapsed:.1f}s"]
        for unit in self.units:
            mark = "->" if unit.published else "..."
            for offset, path in enumerate(unit.outputs):
                size = unit.sizes[offset] if offset < len(unit.sizes) else unit.size
                lines.append(f"  {mark} {path.name}  {size / 1024**2:.1f} MiB")
            if unit.section is not None:
                lines.append(f"     {unit.section.describe()}")
            if unit.trim is not None and unit.trim.message:
                lines.append(f"     trim: {unit.trim.message}")
            if unit.message:
                lines.append(f"     {unit.message}")
        lines += [f"  ! {m}" for m in self.messages]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Check:
    """One preflight verdict.  ``severity == 'block'`` means nothing will run."""

    code: str
    severity: str
    message: str

    @property
    def blocking(self) -> bool:
        return self.severity == "block"

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"[{self.severity}] {self.message}"


# --------------------------------------------------------------------------------------
# metadata cache
# --------------------------------------------------------------------------------------


def _metadata_cache_path() -> str:
    """``<cache_dir>/youtube.sqlite`` or ``.json``, matching the available backend.

    ``probecache`` auto-selects the JSON backend when the interpreter has no ``sqlite3``
    extension module -- which is the case for the pyenv 3.11.1 on this machine.  Naming
    the file after the backend that will actually be used keeps that visible instead of
    leaving a ``.sqlite`` file full of JSON.
    """
    return os.path.join(cache_dir(), "youtube.sqlite" if SQLITE_AVAILABLE else "youtube.json")


class MetadataCache:
    """Video metadata on disk, keyed by video id.

    Thin wrapper over :class:`~o2k.probecache.ProbeCache`, which already has the two
    behaviours that matter: it degrades to warn-and-continue on any backend failure, and
    it falls back from sqlite to a single atomically-rewritten JSON file when the
    interpreter has no ``sqlite3``.  The ``(size, mtime_ns)`` half of the probe cache key
    is meaningless for a remote video, so it is pinned to ``(0, 0)`` and freshness is
    carried inside the payload as ``fetched_at`` instead.
    """

    def __init__(self, store: ProbeCache | None = None) -> None:
        self._store = store if store is not None else ProbeCache(
            path=_metadata_cache_path(), probe_version=METADATA_CACHE_VERSION
        )

    @staticmethod
    def _key(video_id: str) -> CacheKey:
        return CacheKey(win_path=f"youtube:{video_id}", size=0, mtime_ns=0)

    def get(self, video_id: str) -> dict[str, Any] | None:
        payload = self._store.get(self._key(video_id))
        if payload is None:
            return None
        document = payload.get("info")
        if not isinstance(document, dict):
            return None
        document = dict(document)
        document.setdefault("_o2k_fetched_at", payload.get("fetched_at", 0.0))
        return document

    def put(self, video_id: str, document: Mapping[str, Any]) -> None:
        self._store.put(
            self._key(video_id), {"fetched_at": time.time(), "info": dict(document)}
        )
        self._store.flush()

    def invalidate(self, video_id: str) -> None:
        self._store.invalidate(self._key(video_id))

    def close(self) -> None:
        self._store.close()

    @property
    def backend(self) -> str:
        return self._store.backend


_metadata_cache: MetadataCache | None = None
_metadata_lock = threading.Lock()


def default_metadata_cache() -> MetadataCache:
    """Process-wide metadata cache singleton."""
    global _metadata_cache
    if _metadata_cache is None:
        with _metadata_lock:
            if _metadata_cache is None:
                _metadata_cache = MetadataCache()
    return _metadata_cache


def reset_metadata_cache() -> None:
    """Close and drop the singleton.  For tests."""
    global _metadata_cache
    with _metadata_lock:
        if _metadata_cache is not None:
            _metadata_cache.close()
        _metadata_cache = None


# --------------------------------------------------------------------------------------
# metadata
# --------------------------------------------------------------------------------------

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_URL_ID_RE = re.compile(
    r"(?:youtu\.be/|[?&]v=|/embed/|/shorts/|/live/)([A-Za-z0-9_-]{11})"
)


def video_id_from(url: str) -> str | None:
    """Best-effort id extraction, used only to look in the cache before the network."""
    text = str(url).strip()
    if _VIDEO_ID_RE.match(text):
        return text
    match = _URL_ID_RE.search(text)
    return match.group(1) if match else None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _text(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def parse_metadata(document: Mapping[str, Any]) -> VideoMeta:
    """Turn one ``--dump-single-json`` document into a :class:`VideoMeta`.

    Chapters are read as **numbers** from ``chapters[]``.  Nothing here ever matches on a
    title: the titles on this channel contain emoji and ``｜`` and are display data only.
    """
    video_id = _text(document.get("id"))
    if not video_id:
        raise MetadataError("metadata has no video id")
    if document.get("_type") == "playlist" or "entries" in document:
        raise MetadataError(
            f"{video_id or 'input'} is a playlist, not a single video. "
            "Resolve the entries first and fetch each one."
        )

    duration = _number(document.get("duration")) or 0.0

    chapters: list[Chapter] = []
    raw_chapters = document.get("chapters")
    if isinstance(raw_chapters, list):
        for index, node in enumerate(raw_chapters):
            if not isinstance(node, Mapping):
                continue
            start = _number(node.get("start_time"))
            end = _number(node.get("end_time"))
            if start is None:
                continue
            if end is None:
                # The last chapter sometimes omits end_time; the video's end is the
                # only defensible value, and it is a number rather than a guess.
                end = duration
            chapters.append(
                Chapter(
                    index=index,
                    title=_text(node.get("title"), f"Chapter {index + 1}"),
                    start=float(start),
                    end=float(end),
                )
            )

    formats: list[FormatInfo] = []
    raw_formats = document.get("formats")
    if isinstance(raw_formats, list):
        for node in raw_formats:
            if not isinstance(node, Mapping):
                continue
            format_id = _text(node.get("format_id"))
            if not format_id:
                continue
            formats.append(
                FormatInfo(
                    format_id=format_id,
                    ext=_text(node.get("ext")),
                    protocol=_text(node.get("protocol")),
                    vcodec=_text(node.get("vcodec"), "none"),
                    acodec=_text(node.get("acodec"), "none"),
                    width=_int_or_none(node.get("width")),
                    height=_int_or_none(node.get("height")),
                    fps=_number(node.get("fps")),
                    tbr=_number(node.get("tbr")),
                    filesize=_int_or_none(node.get("filesize"))
                    or _int_or_none(node.get("filesize_approx")),
                    format_note=_text(node.get("format_note")),
                )
            )

    return VideoMeta(
        video_id=video_id,
        title=_text(document.get("title"), video_id),
        duration=duration,
        uploader=_text(document.get("uploader")),
        channel=_text(document.get("channel")),
        channel_id=_text(document.get("channel_id")),
        upload_date=_text(document.get("upload_date")),
        webpage_url=_text(document.get("webpage_url"), f"https://www.youtube.com/watch?v={video_id}"),
        availability=_text(document.get("availability"), "unknown"),
        is_live=bool(document.get("is_live")),
        chapters=tuple(chapters),
        formats=tuple(formats),
        fetched_at=_number(document.get("_o2k_fetched_at")) or 0.0,
        raw=dict(document),
    )


def metadata_argv(url: str, cookies: CookieSource) -> list[str]:
    """The canonical metadata command.

    ``--dump-single-json`` is the **only** yt-dlp output channel in this module that
    carries non-ASCII intact, because yt-dlp emits ASCII-escaped JSON.  ``--print``
    silently drops every emoji (measured); never substitute it.
    """
    return binaries().yt_dlp.argv(
        "--dump-single-json",
        "--no-download",
        "--no-warnings",
        "--no-playlist",
        *cookies.args(),
        url,
    )


def fetch_metadata(
    url: str,
    *,
    cache: MetadataCache | None = None,
    refresh: bool = False,
    cookies: CookieSource | None = None,
    max_age: float = METADATA_MAX_AGE,
    timeout: float = _METADATA_TIMEOUT,
) -> VideoMeta:
    """Fetch metadata once and cache it; every later operation reads the cache.

    Chapter listing, the format menu and range validation all go through
    :class:`VideoMeta` and never touch the network again.  A cached entry older than
    ``max_age`` is refreshed because the format URLs inside it are signed and expire --
    but if the refresh *fails*, the stale copy is returned with a warning rather than
    losing the chapter list to a transient network error.
    """
    store = cache if cache is not None else default_metadata_cache()
    hinted_id = video_id_from(url)

    if not refresh and hinted_id:
        document = store.get(hinted_id)
        if document is not None:
            meta = parse_metadata(document)
            if meta.age <= max_age:
                log.debug("metadata cache hit for %s (%.0fs old)", hinted_id, meta.age)
                return meta
            log.info(
                "metadata for %s is %.1f h old; refreshing (signed URLs expire)",
                hinted_id,
                meta.age / 3600.0,
            )

    source = cookies if cookies is not None else CookieSource()
    try:
        document = _run_metadata(url, source, timeout)
    except MetadataError as exc:
        if hinted_id:
            stale = store.get(hinted_id)
            if stale is not None:
                log.warning(
                    "metadata fetch for %s failed (%s); using the cached copy. "
                    "Format URLs in it may have expired.",
                    hinted_id,
                    exc,
                )
                return parse_metadata(stale)
        raise

    meta = parse_metadata(document)
    store.put(meta.video_id, document)
    return replace(meta, fetched_at=time.time())


def _run_metadata(url: str, cookies: CookieSource, timeout: float) -> dict[str, Any]:
    """One metadata invocation, retried without cookies if the cookie jar is the problem."""
    attempts: list[CookieSource] = [cookies]
    if cookies.active:
        attempts.append(CookieSource.disabled())

    last: MetadataError | None = None
    first_error = ""
    for attempt, source in enumerate(attempts):
        argv = metadata_argv(url, source)
        try:
            proc = run(argv, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise MetadataError(f"yt-dlp timed out after {timeout}s fetching {url}") from exc
        except OSError as exc:
            raise MetadataError(f"cannot run yt-dlp: {exc}") from exc

        stderr = (proc.stderr or "").strip()
        if proc.returncode == 0 and (proc.stdout or "").strip():
            try:
                document = json.loads(proc.stdout)
            except ValueError as exc:
                raise MetadataError(f"yt-dlp returned unparseable JSON for {url}: {exc}") from exc
            if not isinstance(document, dict):
                raise MetadataError(f"yt-dlp returned a non-object for {url}")
            if attempt > 0:
                log.warning(
                    "cookies were unusable (%s); metadata fetched anonymously instead",
                    first_error or "no detail",
                )
            return document

        last = MetadataError(
            f"yt-dlp exited {proc.returncode} fetching {url}: {stderr[:600] or '(no stderr)'}"
        )
        if not _looks_like_cookie_failure(stderr):
            break
        first_error = _first_line(stderr)
        log.warning("cookie extraction failed; retrying anonymously: %s", first_error)

    raise last if last is not None else MetadataError(f"yt-dlp produced nothing for {url}")


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0].strip() if text.strip() else ""


def _looks_like_cookie_failure(stderr: str) -> bool:
    low = stderr.lower()
    if "cookie" not in low and "browser" not in low:
        return False
    return any(marker in low for marker in _COOKIE_FAILURE_MARKERS)


# --------------------------------------------------------------------------------------
# authentication
# --------------------------------------------------------------------------------------


def probe_cookies(
    source: CookieSource | None = None, *, timeout: float = _COOKIE_PROBE_TIMEOUT
) -> CookieStatus:
    """Decide, **offline and for free**, whether cookies will work this session.

    Measured: invoking yt-dlp with ``--cookies-from-browser <b> --cookies <tmp>`` and
    **no URL** runs the cookie extractor to completion and touches no network.  It exits
    2 (missing URL) either way, so the verdict comes from the jar file being written and
    from the extractor's own error text -- not from the exit status.

    A negative verdict is never fatal: it downgrades to anonymous.  That matters because
    ``--cookies-from-browser edge`` fails whenever Edge is running, and this app launches
    Edge itself.
    """
    src = source if source is not None else CookieSource()
    if not src.active:
        return CookieStatus(source=src, usable=False, message="cookies disabled")

    if src.cookie_file:
        path = WinPath.of(src.cookie_file)
        if not path.is_file():
            return CookieStatus(
                source=src, usable=False, message=f"cookie file not found: {path.linux}"
            )
        try:
            if path.stat().st_size <= 0:
                return CookieStatus(
                    source=src, usable=False, message=f"cookie file is empty: {path.linux}"
                )
        except OSError as exc:
            return CookieStatus(source=src, usable=False, message=f"cookie file unreadable: {exc}")
        return CookieStatus(source=src, usable=True, message=f"cookie file {path.name}")

    tmp_dir = tempfile.mkdtemp(prefix="o2k-cookie-")
    jar = WinPath.from_linux(os.path.join(tmp_dir, "jar.txt"))
    try:
        argv = binaries().yt_dlp.argv(*src.args(), "--cookies", jar.win, "--simulate")
        try:
            proc = run(argv, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return CookieStatus(source=src, usable=False, message=f"cookie probe failed: {exc}")
        stderr = (proc.stderr or "") + (proc.stdout or "")
        wrote_jar = jar.is_file() and jar.stat().st_size > 0
        if wrote_jar and not _looks_like_cookie_failure(stderr):
            return CookieStatus(source=src, usable=True, message=src.describe())
        detail = _first_line(stderr) or "no cookie jar was written"
        return CookieStatus(
            source=src,
            usable=False,
            message=(
                f"{src.describe()} is not usable right now: {detail}. "
                "Measured cause on this machine: the Edge profile's cookie database is "
                "held open by background msedgewebview2.exe processes, which other "
                "Windows apps keep alive. It stays locked with the Edge browser fully "
                "closed -- verified, so closing Edge does not help. Export a cookies.txt "
                "and pass it as CookieSource(cookie_file=...). Continuing anonymously."
            ),
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# --------------------------------------------------------------------------------------
# format selection
# --------------------------------------------------------------------------------------


def _write_info_json(meta: VideoMeta, directory: WinPath) -> WinPath:
    """Persist the cached metadata so yt-dlp can be driven offline from it."""
    target = directory.joinpath(f"{meta.video_id}.info.json")
    document = {k: v for k, v in meta.raw.items() if k != "_o2k_fetched_at"}
    tmp = f"{target.linux}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target.linux)
    return target


def _print_to_file(argv_extra: Sequence[str], template: str, work_dir: WinPath) -> list[str]:
    """Run yt-dlp with ``--print-to-file`` and read the result back as UTF-8.

    ``--print`` is never used: measured, it drops every non-ASCII character from
    stdout with no error, which would silently corrupt any filename it reported.
    ``--print-to-file`` writes correct UTF-8, with CRLF line endings, and **appends** --
    so the target is removed first.
    """
    sink = work_dir.joinpath(f"o2k-print-{uuid.uuid4().hex[:8]}.txt")
    try:
        os.unlink(sink.linux)
    except OSError:
        pass
    argv = binaries().yt_dlp.argv(
        *argv_extra, "--print-to-file", template, sink.win, "--simulate"
    )
    try:
        proc = run(argv, timeout=_SIMULATE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise YouTubeError(f"yt-dlp simulation failed: {exc}") from exc
    try:
        with open(sink.linux, encoding="utf-8", errors="replace") as handle:
            lines = [line.rstrip("\r\n") for line in handle if line.strip()]
    except FileNotFoundError:
        raise YouTubeError(
            f"yt-dlp wrote no output for {template!r} (exit {proc.returncode}): "
            f"{(proc.stderr or '').strip()[:400]}"
        ) from None
    finally:
        try:
            os.unlink(sink.linux)
        except OSError:
            pass
    return lines


def resolve_selection(
    meta: VideoMeta, options: DownloadOptions, info_json: WinPath, work_dir: WinPath
) -> Selection:
    """Ask yt-dlp which formats its own selector picks, using the cached metadata.

    Offline (``--load-info-json``), ~1.7 s measured.  Deliberately not reimplemented
    here: a second, subtly different copy of yt-dlp's format sorter is exactly the kind
    of divergence that would pick a hanging HLS format without anyone noticing.
    """
    try:
        lines = _print_to_file(
            [
                "--load-info-json", info_json.win,
                "--no-warnings",
                "-f", options.selector(),
                "-S", options.format_sort,
            ],
            "%(format_id)s",
            work_dir,
        )
    except YouTubeError as exc:
        lines = []
        if "not available" not in str(exc).lower():
            raise
    if not lines:
        protocols = sorted({f.protocol for f in meta.formats if f.protocol})
        raise PreflightError(
            f"{meta.video_id}: the format selector {options.selector()!r} matched "
            f"nothing. The formats this video actually advertises use protocols "
            f"{protocols}. In particular there are no 'http_dash_segments' formats "
            "here, so a 'protocol^=http_dash' pin can never match -- YouTube's "
            "range-addressable DASH representations are reported by yt-dlp with "
            "protocol 'https', which is what FORMAT_SELECTOR pins."
        )
    format_id = lines[-1]
    by_id = {f.format_id: f for f in meta.formats}
    chosen = tuple(by_id[part] for part in format_id.split("+") if part in by_id)
    return Selection(format_id=format_id, formats=chosen)


# --------------------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------------------


def chapter_sections(meta: VideoMeta, numbers: Iterable[int] | None = None) -> tuple[Section, ...]:
    """Chapters as :class:`Section` objects, derived **numerically** from the cache.

    ``numbers`` is 1-based; ``None`` means every chapter.  The chapter title never enters
    the download command -- yt-dlp's own chapter mode is a regex over titles that contain
    emoji and ``｜`` (U+FF5C), which is precisely the fragility this replaces.
    """
    if not meta.chapters:
        raise YouTubeError(f"{meta.video_id}: this video has no chapters")
    wanted = list(numbers) if numbers is not None else list(range(1, len(meta.chapters) + 1))
    out: list[Section] = []
    for number in wanted:
        chapter = meta.chapter(number)
        out.append(
            Section(
                start=chapter.start,
                end=chapter.end,
                label=chapter.title,
                chapter_index=chapter.index,
            )
        )
    return tuple(out)


def _trim_budget(directory: WinPath, options: DownloadOptions) -> int:
    """Largest ``--trim-filenames`` that cannot overflow Windows' MAX_PATH.

    ``--trim-filenames`` counts **code points** (measured: ``--trim-filenames 40`` on an
    emoji title gives a 40-character stem that is 51 UTF-8 bytes and 43 UTF-16 units),
    Windows counts **UTF-16 units**, and an emoji is one code point but two UTF-16
    units.  A flat 180 is therefore not safe for a title made of emoji -- and these
    titles are.  Halving the remaining budget is the only bound that holds for *any*
    title.

    ``directory`` must be the **work** directory, not the destination: the file exists
    there, one or two levels deeper, before it is ever published, so the longer path is
    the one that has to fit.
    """
    prefix_units = len(directory.win.encode("utf-16-le")) // 2 + 1  # + path separator
    available = MAX_PATH_UNITS - prefix_units - _PART_SUFFIX_UNITS - len(options.container) - 1
    return max(24, min(options.trim_filenames, available // 2))


_TITLE_FIELD_RE = re.compile(r"%\(title\)s")
_SECTION_TITLE_RE = re.compile(r"%\(section_title\)s")


def budgeted_template(template: str, budget: int, *, overhead: int = 0) -> str:
    """Bound the *title* field so the video id survives truncation.

    ``--trim-filenames`` chops the whole name from the right, which lands in the middle
    of the ``[<id>]`` suffix -- observed: ``... 🥇 - 003 Round III [3JH_mBHVwS.m4a``.
    yt-dlp's own field slicing (``%(title).60s``) cuts the title instead, so the id and
    the extension always survive.  ``--trim-filenames`` stays on as a backstop.
    """
    # ``" [<11-char id>]"`` plus the longest extension in play (``.webm``).
    fixed = overhead + len(" [XXXXXXXXXXX]") + len(".webm")
    room = max(8, budget - fixed)
    out = _TITLE_FIELD_RE.sub(f"%(title).{room}s", template)
    return _SECTION_TITLE_RE.sub(f"%(section_title).{max(8, room // 2)}s", out)


#: Chapter files are named id-first so that truncation can only ever eat the chapter
#: title, never the identity of the file.
CHAPTER_TEMPLATE = "chapter:%(id)s - %(section_number)02d %(section_title)s.%(ext)s"


def plan_download(
    url_or_meta: str | VideoMeta,
    *,
    options: DownloadOptions | None = None,
    sections: Sequence[Section] | None = None,
    chapters: Sequence[int] | None = None,
    cache: MetadataCache | None = None,
    refresh: bool = False,
) -> DownloadRequest:
    """Resolve one retrieval into a fully-decided :class:`DownloadRequest`.

    Everything that needs the network happens here, once: the metadata fetch (cached) and
    the offline format resolution.  :func:`preflight` and :class:`DownloadJob` re-derive
    nothing.
    """
    opts = options if options is not None else DownloadOptions()
    status = probe_cookies(opts.cookies)
    if not status.usable and opts.cookies.active:
        log.warning("%s", status.message)

    if isinstance(url_or_meta, VideoMeta):
        meta = url_or_meta
    else:
        meta = fetch_metadata(
            url_or_meta, cache=cache, refresh=refresh, cookies=status.effective
        )

    dest = WinPath.of(opts.dest)
    # Guard BEFORE creating anything.  `preflight()` also refuses this destination, but it
    # runs after this function, and the `os.makedirs` below would already have put a
    # directory inside the GoPro tree -- so the later check could never actually prevent
    # it.  CLAUDE.md rule 5: nothing writes under the library, ever.
    validate_dest(dest)
    work_dir = dest.joinpath(WORK_DIRNAME, meta.video_id)
    os.makedirs(work_dir.linux, exist_ok=True)
    info_json = _write_info_json(meta, work_dir)
    selection = resolve_selection(meta, opts, info_json, work_dir)

    requested: list[Section] = list(sections or ())
    if chapters is not None:
        requested.extend(chapter_sections(meta, chapters))

    units: list[DownloadUnit] = []
    if opts.split_chapters:
        if requested:
            raise YouTubeError(
                "--split-chapters splits the whole video; it cannot be combined with "
                "explicit sections or chapter numbers in one pass"
            )
        units.append(
            DownloadUnit(
                index=0,
                kind="split-chapters",
                section=None,
                output_dir=dest,
                work_dir=work_dir,
                planned_bytes=selection.full_bytes or selection.bytes_for(meta.duration),
                planned_duration=meta.duration,
                label=f"{len(meta.chapters)} chapters",
            )
        )
    elif not requested:
        units.append(
            DownloadUnit(
                index=0,
                kind="full",
                section=None,
                output_dir=dest,
                work_dir=work_dir,
                planned_bytes=selection.full_bytes or selection.bytes_for(meta.duration),
                planned_duration=meta.duration,
                label="whole video",
            )
        )
    else:
        for index, section in enumerate(requested):
            span = section.duration_for(meta.duration)
            units.append(
                DownloadUnit(
                    index=index,
                    kind="section",
                    section=section,
                    output_dir=dest,
                    work_dir=work_dir.joinpath(f"s{index:02d}"),
                    planned_bytes=selection.bytes_for(span),
                    planned_duration=span,
                    label=section.label or section.describe(),
                )
            )

    return DownloadRequest(
        meta=meta,
        selection=selection,
        units=tuple(units),
        options=opts,
        cookies=status,
        info_json=info_json,
    )


# --------------------------------------------------------------------------------------
# preflight
#
# Every check here is hard-blocking or an explicit warning; there is no skip flag.  The
# whole point is to fail before a 19 GB transfer rather than after one.
# --------------------------------------------------------------------------------------


def preflight(request: DownloadRequest, *, raise_on_block: bool = True) -> tuple[Check, ...]:
    """Validate a request.  Raises :class:`PreflightError` on any blocking finding."""
    checks: list[Check] = []
    meta = request.meta
    opts = request.options
    selection = request.selection

    def block(code: str, message: str) -> None:
        checks.append(Check(code, "block", message))

    def warn(code: str, message: str) -> None:
        checks.append(Check(code, "warning", message))

    def note(code: str, message: str) -> None:
        checks.append(Check(code, "info", message))

    # -- binaries ------------------------------------------------------------------
    try:
        registry = binaries()
        ffmpeg = registry.ffmpeg
        ffprobe = registry.ffprobe
        ytdlp = registry.yt_dlp
        note(
            "binaries",
            f"yt-dlp {ytdlp.version}, ffmpeg {ffmpeg.version}, ffprobe {ffprobe.version} "
            f"(pinned via --ffmpeg-location; yt-dlp would otherwise pick up "
            f"chocolatey's 7.1.1 from PATH)",
        )
    except Exception as exc:
        block("binaries", f"required Windows binaries are not usable: {exc}")

    # -- the video itself ----------------------------------------------------------
    if meta.duration <= 0:
        block("duration", f"{meta.video_id}: metadata reports no duration; cannot plan cuts")
    if meta.is_live:
        block(
            "is_live",
            f"{meta.video_id} is a live stream. Section downloads seek with HTTP Range "
            "against a fixed-length file; a live manifest has neither.",
        )

    # -- format selection ----------------------------------------------------------
    if not selection.formats:
        block(
            "no_format",
            f"the selector {opts.selector()!r} resolved to {selection.format_id!r}, "
            "which does not correspond to any advertised format",
        )
    else:
        note("format", f"selected {selection.describe()}")

    if request.has_sections and selection.any_hls:
        block(
            "hls_section",
            "the resolved format is HLS (m3u8). MEASURED on this channel: a "
            "--download-sections request against an m3u8 format puts ffmpeg's hls "
            "demuxer into an endless 'keepalive request failed ... Invalid argument' "
            "retry loop -- 0 bytes transferred in 180 s, and it never exits. Pin an "
            "https format (the default FORMAT_SELECTOR does).",
        )
    elif request.has_sections and not selection.all_range_addressable:
        block(
            "not_range_addressable",
            f"format {selection.format_id} uses protocol(s) "
            f"{sorted({f.protocol for f in selection.formats})}, which are not HTTP "
            "Range addressable. A section download would transfer the whole file.",
        )
    elif request.has_sections:
        whole = selection.full_bytes
        wanted = request.planned_bytes
        saving = (
            f" instead of the {whole / 1024**3:.2f} GiB whole video "
            f"({100.0 * wanted / whole:.2f}% of it)"
            if whole > 0
            else ""
        )
        note(
            "range_ok",
            f"sections transfer only the bytes needed: about "
            f"{wanted / 1024**2:.0f} MiB{saving}. Measured on this channel with "
            "ffmpeg's own I/O counters: 76,201,331 bytes read, 1 seek, 3 requests "
            "for a 30 s slice of a 19.26 GB file, ratio 1.10 against duration x tbr.",
        )

    # -- container -----------------------------------------------------------------
    if opts.is_mp4:
        warn(
            "mp4_container",
            "--mp4 was requested. YouTube's best tiers here are VP9 (+Opus or AAC). "
            "Measured on ffmpeg 9.0.1: this does NOT re-encode, it remuxes to a "
            "vp09/Opus MP4 -- but vp09-in-MP4 will not open in Premiere Pro, QuickTime "
            "or Windows' players. MKV carries the same streams and plays everywhere "
            "that matters. There is no gpmd here, so the GoPro MP4-only rule "
            "(invariants section 2) does not apply.",
        )
    elif opts.container.lower() != "mkv":
        block("container", f"unsupported container {opts.container!r}; use 'mkv' or 'mp4'")

    # -- sections ------------------------------------------------------------------
    for unit in request.units:
        section = unit.section
        if section is None:
            continue
        try:
            start, end = section.resolved(meta.duration)
        except YouTubeError as exc:
            block("section_range", str(exc))
            continue
        if end - start < 0.2:
            block(
                "section_too_short",
                f"section {section.describe()} is {end - start:.3f}s long. A section "
                "shorter than the source keyframe interval yields a file that is almost "
                "entirely seek-back padding.",
            )
        if start >= meta.duration - 0.001:
            block(
                "section_past_end",
                f"section {section.describe()} starts at or past the end of the video "
                f"({format_timestamp(meta.duration)})",
            )
        if section.chapter_index is not None:
            note(
                "chapter",
                f"chapter {section.chapter_index + 1} resolved numerically to "
                f"{format_timestamp(start)}-{format_timestamp(end)} "
                f"(title not used for matching)",
            )

    if opts.split_chapters and meta.has_chapters:
        note(
            "split_chapters",
            f"--split-chapters downloads the whole video once and writes "
            f"{len(meta.chapters)} chapter files **plus** the unsplit original -- that "
            "is yt-dlp's behaviour and it is kept, because silently discarding a "
            "download the user already paid for would be worse.",
        )
    if opts.split_chapters and not meta.has_chapters:
        block(
            "no_chapters",
            f"{meta.video_id} has no chapters, so --split-chapters would produce "
            "one file identical to the whole video",
        )

    # -- destination ---------------------------------------------------------------
    dest = request.dest
    try:
        validate_dest(dest)
    except PreflightError as exc:
        block("forbidden_dest", str(exc))
    try:
        os.makedirs(dest.linux, exist_ok=True)
    except OSError as exc:
        block("dest_unwritable", f"cannot create destination {dest.linux}: {exc}")
    else:
        if not os.access(dest.linux, os.W_OK):
            block("dest_unwritable", f"destination is not writable: {dest.linux}")

    # -- disk space ----------------------------------------------------------------
    planned = request.planned_bytes
    if planned > 0:
        try:
            usage = shutil.disk_usage(dest.linux)
        except OSError as exc:
            warn("disk_space", f"could not check free space on {dest.linux}: {exc}")
        else:
            headroom = 1.25 if request.has_sections else 2.1
            needed = int(planned * headroom)
            if usage.free < needed:
                block(
                    "disk_space",
                    f"{dest.linux} has {usage.free / 1024**3:.1f} GiB free but the plan "
                    f"needs about {needed / 1024**3:.1f} GiB "
                    f"({planned / 1024**3:.1f} GiB of media plus room for the separate "
                    "video and audio streams yt-dlp downloads before merging)",
                )
            else:
                note(
                    "disk_space",
                    f"{usage.free / 1024**3:.1f} GiB free, plan needs "
                    f"~{needed / 1024**3:.1f} GiB",
                )

    # -- filename length -----------------------------------------------------------
    work = request.units[0].work_dir
    budget = _trim_budget(work, opts)
    if budget < opts.trim_filenames:
        note(
            "filename_trim",
            f"--trim-filenames lowered from {opts.trim_filenames} to {budget} "
            f"(measured against the work directory {work.win}, which is where the file "
            "is written before it is published): "
            "the option counts code points but Windows MAX_PATH counts UTF-16 units, "
            "and every emoji in these titles costs two",
        )
    if budget <= 24:
        block(
            "dest_too_deep",
            f"the working path {work.win} is so long that no safe filename budget "
            "remains under Windows' 260-unit MAX_PATH. Choose a shallower destination.",
        )

    # -- overwrite -----------------------------------------------------------------
    if not opts.overwrite:
        for existing in _predict_outputs(request):
            if existing.exists():
                block(
                    "exists",
                    f"{existing.linux} already exists. Pass overwrite=True to replace it.",
                )

    # -- trim policy ---------------------------------------------------------------
    if opts.trim == TRIM_KEYFRAME:
        note(
            "trim",
            "local keyframe trim requested: the clip will start at the first probed "
            "keyframe at or after the requested time, which can be up to one GOP late "
            f"(measured 3.578 s on a 4K section). Refused above {MAX_SNAP_OVERSHOOT}s.",
        )
    elif request.has_sections:
        note(
            "trim",
            "no local trim: the delivered file keeps the seek-back padding at the head "
            "(measured 2.4-10.0 s) and the exact offset is reported afterwards. "
            "Starting early is untidy; starting late loses the moment.",
        )
    if opts.trim not in (TRIM_NONE, TRIM_KEYFRAME):
        block("trim_mode", f"unknown trim mode {opts.trim!r}")

    # -- auth ----------------------------------------------------------------------
    if opts.cookies.active and not request.cookies.usable:
        warn("cookies", request.cookies.message)
        if meta.availability not in ("public", "unknown", ""):
            block(
                "cookies_required",
                f"{meta.video_id} is {meta.availability} and cookies are unavailable "
                f"({_first_line(request.cookies.message)}). The download would fail "
                "partway. Close Edge or supply an exported cookies.txt.",
            )
    elif request.cookies.usable:
        note("cookies", request.cookies.message)

    blockers = [c for c in checks if c.blocking]
    if blockers and raise_on_block:
        raise PreflightError(
            f"{len(blockers)} preflight check(s) failed; nothing was downloaded.\n  - "
            + "\n  - ".join(c.message for c in blockers)
        )
    return tuple(checks)


def _predict_outputs(request: DownloadRequest) -> tuple[WinPath, ...]:
    """Best-effort final paths, for the overwrite check.

    Resolved through ``--print-to-file`` because ``--print`` mangles these filenames.
    Failure to predict is not fatal -- the publish step re-checks with the real name.
    """
    if request.info_json is None:
        return ()
    opts = request.options
    try:
        lines = _print_to_file(
            [
                "--load-info-json", request.info_json.win,
                "--no-warnings",
                "-f", opts.selector(),
                "-S", opts.format_sort,
                "--merge-output-format", opts.container,
                "--windows-filenames",
                "--trim-filenames", str(_trim_budget(request.dest, opts)),
                "-o", budgeted_template(
                    opts.output_template, _trim_budget(request.units[0].work_dir, opts)
                ),
            ],
            "%(filename)s",
            request.units[0].work_dir,
        )
    except YouTubeError as exc:
        log.debug("could not predict output name: %s", exc)
        return ()
    if not lines:
        return ()
    name = os.path.basename(lines[-1])
    stem, ext = os.path.splitext(name)
    if not ext:
        ext = f".{opts.container}"
    out: list[WinPath] = []
    for unit in request.units:
        if unit.kind == "split-chapters":
            return ()  # N unknown names; the publish step checks each one
        suffix = _unit_suffix(request, unit)
        out.append(request.dest.joinpath(f"{stem}{suffix}{ext}"))
    return tuple(out)


def _unit_suffix(request: DownloadRequest, unit: DownloadUnit) -> str:
    """Distinguishing suffix for a section's output file, built from numbers only."""
    section = unit.section
    if section is None:
        return ""
    start, end = section.resolved(request.meta.duration)
    if section.chapter_index is not None:
        return f" - ch{section.chapter_index + 1:02d}"
    return f" - {_compact(start)}-{_compact(end)}"


def _compact(seconds: float) -> str:
    whole = round(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:d}h{minutes:02d}m{secs:02d}s" if hours else f"{minutes:d}m{secs:02d}s"


# --------------------------------------------------------------------------------------
# partial sweeping
# --------------------------------------------------------------------------------------


def list_partials(directory: WinPath | str | os.PathLike[str]) -> list[WinPath]:
    """Every ``.<name>.o2k-<uuid>.partial.<ext>`` in ``directory``."""
    target = WinPath.of(directory)
    try:
        entries = os.listdir(target.linux)
    except OSError:
        return []
    return [target.joinpath(e) for e in sorted(entries) if PARTIAL_RE.match(e)]


def sweep_partials(
    directory: WinPath | str | os.PathLike[str],
    *,
    max_age: float = 24 * 3600,
    keep: Sequence[str] = (),
    dry_run: bool = False,
) -> list[WinPath]:
    """Delete stale partials from a crashed run.  ``.part`` files are never touched.

    ``.part`` is yt-dlp's own resume mechanism -- deleting one throws away however much
    of a 19 GB transfer already completed.
    """
    removed: list[WinPath] = []
    now = time.time()
    keep_ids = set(keep)
    for path in list_partials(directory):
        match = PARTIAL_RE.match(path.name)
        if match and match.group("job") in keep_ids:
            continue
        try:
            if now - os.path.getmtime(path.linux) < max_age:
                continue
            if not dry_run:
                os.unlink(path.linux)
        except OSError as exc:
            log.warning("could not sweep %s: %s", path.linux, exc)
            continue
        removed.append(path)
    return removed


# --------------------------------------------------------------------------------------
# the job
# --------------------------------------------------------------------------------------

ProgressFn = Callable[[Progress], None]
LogFn = Callable[[str], None]


def _ps_like(text: str) -> str:
    r"""Escape a literal for a PowerShell ``-like`` pattern.

    ``-like`` is a wildcard match, so ``*``, ``?`` and ``[`` in the string would change
    the pattern's meaning.  Destination folder names here really can contain ``[`` --
    the default output template is ``%(title)s [%(id)s].%(ext)s`` -- and a mis-escaped
    pattern in a *kill* command is not a bug worth having.  ``'`` is doubled for the
    surrounding single-quoted PowerShell string.
    """
    out = []
    for char in text:
        if char in "*?[]`":
            out.append("`" + char)
        elif char == "'":
            out.append("''")
        else:
            out.append(char)
    return "".join(out)


def _float_or(value: str, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class DownloadJob:
    """Runs one :class:`DownloadRequest` to completion, unit by unit.

    Deliberately the same shape as :class:`o2k.jobs.RenderJob` so the UI has one model:
    two dedicated drain threads (never ``communicate()``, which blocks and whose full
    stderr buffer deadlocks the child), :class:`o2k.jobs.Progress` samples on the
    stdout/stderr threads, a cooperative ``cancel()``, verification with a cheap ffprobe
    and an atomic same-volume publish.

    The two places it *has* to differ from ``RenderJob`` are both measured facts, not
    style choices:

    * **``q\\n`` on stdin does nothing** -- yt-dlp does not forward stdin to the ffmpeg
      it spawns.  Cancellation goes straight to a targeted PowerShell tree kill.
    * **Progress arrives on two channels** -- yt-dlp's own ``--progress-template`` for a
      whole-video download, and ffmpeg's ``-progress`` key=value blocks for a section
      download, because a section download emits exactly one yt-dlp progress line (at
      ``status=finished``).  Both are normalised into the same ``Progress``.
    """

    def __init__(
        self,
        request: DownloadRequest,
        *,
        job_id: str | None = None,
        on_progress: ProgressFn | None = None,
        on_log: LogFn | None = None,
        grace: float = KILL_GRACE,
        index: KeyframeIndex | None = None,
    ) -> None:
        self.request = request
        self.job_id = job_id or uuid.uuid4().hex[:12]
        self.on_progress = on_progress
        self.on_log = on_log
        self.grace = grace
        self.index = index if index is not None else default_index()
        self.state = "pending"

        self._cancel = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.Lock()
        self._stderr: list[str] = []
        self._messages: list[str] = []
        self._done_bytes = 0
        self._done_duration = 0.0
        self._started = 0.0
        self._latest: Progress | None = None
        self._fields: dict[str, str] = {}
        self._last_out_time = 0.0
        self._last_speed = 0.0

    # -- public ------------------------------------------------------------------------

    @property
    def latest(self) -> Progress | None:
        return self._latest

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        """Stop the download.  Thread-safe; may be called from a UI thread.

        There is no polite phase.  ``docs/ffmpeg-invariants.md`` section 10 prescribes
        ``q\\n`` on stdin for a direct ffmpeg render, but measured here, yt-dlp does not
        pass stdin through to its ffmpeg child: a section download was still running
        thirty seconds later, and a kill aimed only at direct children left four orphaned
        Windows processes holding a 281 MB partial file.
        """
        if self._cancel.is_set():
            return
        self._cancel.set()
        self.state = "cancelling"
        self._note("cancellation requested; stopping the yt-dlp/ffmpeg process tree")
        self._kill_tree()

    def run(self) -> JobResult:
        """Download every unit in order.  Blocking; returns a :class:`JobResult`."""
        self._started = time.time()
        self.state = "running"
        results: list[UnitResult] = []
        status = "completed"

        sweep_partials(self.request.dest, keep=(self.job_id,))
        for unit in self.request.units:
            sweep_work_dir(unit.work_dir.joinpath(CONCAT_WORK_DIRNAME), keep=(self.job_id,))

        for unit in self.request.units:
            if self._cancel.is_set():
                status = "cancelled"
                break
            try:
                result = self._run_unit(unit)
            except DownloadError as exc:
                self._note(str(exc))
                results.append(
                    UnitResult(
                        unit=unit.index, kind=unit.kind, status="failed", message=str(exc)
                    )
                )
                status = "failed"
                break
            results.append(result)
            if result.status == "cancelled":
                status = "cancelled"
                break
            self._done_bytes += result.size
            self._done_duration += result.duration

        if status == "completed" and self._cancel.is_set():
            status = "cancelled"
        self.state = status
        try:
            self.index.flush()
        except Exception:  # pragma: no cover - a cache flush must never fail a job
            log.debug("keyframe cache flush failed", exc_info=True)
        return JobResult(
            job_id=self.job_id,
            status=status,
            units=tuple(results),
            elapsed=time.time() - self._started,
            messages=tuple(self._messages),
            stderr_tail=tuple(self._stderr[-40:]),
        )

    # -- one unit ----------------------------------------------------------------------

    def _run_unit(self, unit: DownloadUnit) -> UnitResult:
        os.makedirs(unit.work_dir.linux, exist_ok=True)
        argv = self._argv_for(unit)
        log.info("download unit %d (%s): %s", unit.index + 1, unit.kind, unit.label)
        log.debug("argv: %s", argv)

        code, cookie_trouble = self._spawn(argv, unit)
        if cookie_trouble and not self._cancel.is_set() and code != 0:
            # The cookie failure happens at startup, before any bytes move, so a retry
            # costs ~2 s.  Measured: --cookies-from-browser edge exits 1 immediately
            # because background msedgewebview2.exe processes hold the profile's cookie
            # database open -- and they persist with the Edge browser closed.
            self._note(
                "cookies were unusable for this download; retrying anonymously. "
                "Unlisted or private videos will still fail -- supply an "
                "exported cookies.txt."
            )
            argv = self._argv_for(unit, force_anonymous=True)
            code, _ = self._spawn(argv, unit)

        if self._cancel.is_set():
            return UnitResult(
                unit=unit.index,
                kind=unit.kind,
                status="cancelled",
                message=(
                    "stopped early. Any .part file in "
                    f"{unit.work_dir.linux} is kept: it is yt-dlp's resume point."
                ),
            )
        if code != 0:
            tail = "\n".join(self._stderr[-12:])
            raise DownloadError(
                f"yt-dlp exited {code} for unit {unit.index + 1} ({unit.label}). "
                f"Partial data kept in {unit.work_dir.linux}\n{tail}"
            )

        produced = self._collect(unit)
        if not produced:
            raise DownloadError(
                f"yt-dlp exited 0 but wrote no finished file in {unit.work_dir.linux}"
            )

        outcome: SectionOutcome | None = None
        checks: list[str] = []
        total_size = 0
        total_duration = 0.0
        for path in produced:
            info, notes = self._verify(path, unit)
            checks.extend(notes)
            total_size += path.stat().st_size
            duration = float(info.duration or 0.0)
            total_duration += duration
            if unit.section is not None:
                start, end = unit.section.resolved(self.request.meta.duration)
                outcome = SectionOutcome(
                    requested_start=start,
                    requested_end=end,
                    delivered_duration=duration,
                    video_first_pts=self._first_video_pts(path),
                )
                log.info("%s", outcome.describe())
                if self.on_log is not None:
                    try:
                        self.on_log(outcome.describe())
                    except Exception:  # pragma: no cover
                        log.debug("log callback raised", exc_info=True)

        trim: TrimResult | None = None
        if unit.section is not None and self.request.options.trim == TRIM_KEYFRAME:
            trim = self._trim(produced[0], outcome)
            if trim.applied and trim.output is not None:
                produced = [trim.output]
                total_size = trim.output.stat().st_size
                total_duration = trim.duration
            self._note(trim.message)

        sizes = tuple(path.stat().st_size for path in produced)
        published = tuple(self._publish(path, unit) for path in produced)
        return UnitResult(
            unit=unit.index,
            kind=unit.kind,
            status="completed",
            outputs=published,
            sizes=sizes,
            size=total_size,
            duration=total_duration,
            section=outcome,
            trim=trim,
            verification=tuple(checks),
        )

    # -- the command line --------------------------------------------------------------

    def _argv_for(self, unit: DownloadUnit, *, force_anonymous: bool = False) -> list[str]:
        """Build the yt-dlp argv for one unit.

        Every flag here that is not obvious is load-bearing; see the module docstring for
        the measurement behind each.
        """
        request = self.request
        opts = request.options
        meta = request.meta
        cookies = (
            CookieSource.disabled() if force_anonymous else request.cookies.effective
        )

        # The work directory, not the destination: that is where the file is written
        # first and it is the deeper of the two paths.
        budget = _trim_budget(unit.work_dir, opts)
        argv = binaries().yt_dlp.argv(
            "--no-warnings",
            "--newline",
            "--no-playlist",
            # yt-dlp otherwise resolves `ffmpeg` off PATH and finds chocolatey's
            # 7.1.1-essentials, not the scoop 9.0.1-full every measurement in
            # docs/ffmpeg-invariants.md was taken against.
            "--ffmpeg-location", binaries().ffmpeg.path.win,
            # Mandatory writing to NTFS over 9p.  --trim-filenames counts code points,
            # Windows MAX_PATH counts UTF-16 units, and an emoji costs two -- so the
            # number comes from _trim_budget(), not from a constant.
            "--windows-filenames",
            "--trim-filenames", str(budget),
            # .part files ARE the resume mechanism; never --no-part.
            "--continue",
            "--part",
            "-P", unit.work_dir.win,
            "-o", budgeted_template(opts.output_template, budget, overhead=len(_unit_suffix(request, unit))),
            "-f", opts.selector(),
            "-S", opts.format_sort,
            "--progress-template", _PROGRESS_TEMPLATE,
        )

        if not opts.audio_only:
            argv += ["--merge-output-format", opts.container]

        if unit.section is not None:
            argv += ["--download-sections", unit.section.spec(meta.duration)]
            # NOT --force-keyframes-at-cuts: it forces a full re-encode of a 4K60 VP9
            # stream.  The head padding it would remove is reported instead, and can be
            # trimmed losslessly afterwards.
            argv += ["--downloader-args", _FFMPEG_PROGRESS_ARGS]
        if unit.kind == "split-chapters":
            argv += ["--split-chapters", "-o", budgeted_template(CHAPTER_TEMPLATE, budget)]

        if opts.limit_rate:
            argv += ["--limit-rate", opts.limit_rate]
        if opts.concurrent_fragments > 1:
            argv += ["--concurrent-fragments", str(opts.concurrent_fragments)]

        argv += cookies.args()
        argv += list(opts.extra_args)
        argv.append(meta.webpage_url)
        return argv

    # -- process supervision -----------------------------------------------------------

    def _spawn(self, argv: Sequence[str], unit: DownloadUnit) -> tuple[int, bool]:
        """Run one yt-dlp invocation with both pipes drained on their own threads."""
        self._fields = {}
        cookie_flag: list[bool] = [False]
        try:
            proc = popen(argv)
        except OSError as exc:
            raise DownloadError(f"cannot start yt-dlp: {exc}") from exc
        with self._proc_lock:
            self._proc = proc

        out_thread = threading.Thread(
            target=self._drain, args=(proc.stdout, unit, cookie_flag),
            name="o2k-yt-stdout", daemon=True,
        )
        err_thread = threading.Thread(
            target=self._drain, args=(proc.stderr, unit, cookie_flag),
            name="o2k-yt-stderr", daemon=True,
        )
        out_thread.start()
        err_thread.start()

        code = self._wait(proc)
        out_thread.join(timeout=10.0)
        err_thread.join(timeout=10.0)
        with self._proc_lock:
            self._proc = None
        return code, cookie_flag[0]

    def _wait(self, proc: subprocess.Popen[str]) -> int:
        deadline: float | None = None
        while True:
            try:
                return proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
            if self._cancel.is_set():
                if deadline is None:
                    deadline = time.time() + self.grace
                elif time.time() > deadline:
                    # The Windows side is already being killed; if the WSL relay itself
                    # is wedged, drop it too so we do not block a UI thread forever.
                    proc.kill()
                    try:
                        return proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                        return -1

    def _kill_tree(self) -> None:
        """PowerShell kill of our yt-dlp/ffmpeg tree, matched by work dir + video id.

        The tree is five processes deep and crosses two scoop shims, so matching only
        direct children orphans the real workers.  The work directory is the one string
        that appears in every member of the tree: yt-dlp carries it as ``-P``, and the
        ffmpeg it spawns carries it inside its output path.  A GoPro render's command
        line contains neither, so it can never be caught here -- which is why the match
        is on the path and not on the process name alone.

        Verified: with a 4-minute section download mid-transfer, this stopped the whole
        tree in 1.2 s and left **zero** surviving ``yt-dlp.exe``/``ffmpeg.exe``
        processes, where killing only direct children had previously left four orphans
        holding a 281 MB file.  The ``.part`` file is deliberately kept.
        """
        work = _ps_like(self.request.units[0].work_dir.parent.win)
        script = f"""
$names = @('yt-dlp.exe','ffmpeg.exe')
$all = Get-CimInstance Win32_Process | Where-Object {{ $_.Name -in $names }}
$seed = $all | Where-Object {{ $_.CommandLine -and $_.CommandLine -like '*{work}*' }}
$targets = @{{}}
foreach ($p in $seed) {{ $targets[$p.ProcessId] = $p }}
for ($i = 0; $i -lt 6; $i++) {{
    $added = $false
    foreach ($p in $all) {{
        if (-not $targets.ContainsKey($p.ProcessId) -and $targets.ContainsKey($p.ParentProcessId)) {{
            $targets[$p.ProcessId] = $p
            $added = $true
        }}
    }}
    if (-not $added) {{ break }}
}}
$targets.Values | Sort-Object -Property ParentProcessId -Descending |
    ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}
Write-Output $targets.Count
"""
        try:
            proc = run(
                [_POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script], timeout=90
            )
            count = (proc.stdout or "").strip().splitlines()
            self._note(f"stopped {count[-1] if count else '?'} Windows process(es)")
        except Exception as exc:  # pragma: no cover - environment dependent
            self._note(f"targeted kill failed: {exc}")

    # -- draining ----------------------------------------------------------------------

    def _drain(self, stream: Any, unit: DownloadUnit, cookie_flag: list[bool]) -> None:
        """Keep one pipe empty and classify every line.

        Both pipes carry a mixture: our ``--progress-template`` lines, ffmpeg's
        ``-progress`` key=value blocks, and ordinary log text.  A full pipe buffer
        deadlocks the child, so this never stops reading early.
        """
        if stream is None:  # pragma: no cover - defensive
            return
        try:
            for raw in stream:
                line = raw.rstrip()
                if not line:
                    continue
                if line.startswith(_PROGRESS_PREFIX):
                    self._ytdlp_progress(line, unit)
                    continue
                match = _KV_RE.match(line)
                if match and match.group(1) in _FFMPEG_KEYS:
                    self._ffmpeg_progress(match.group(1), match.group(2).strip(), unit)
                    continue
                self._stderr.append(line)
                if len(self._stderr) > _STDERR_KEEP:
                    del self._stderr[:-_STDERR_KEEP]
                if _looks_like_cookie_failure(line):
                    cookie_flag[0] = True
                log.debug("yt-dlp: %s", line)
                if self.on_log is not None:
                    try:
                        self.on_log(line)
                    except Exception:  # pragma: no cover
                        log.debug("log callback raised", exc_info=True)
        except (OSError, ValueError):  # pragma: no cover - pipe torn down
            pass

    def _ffmpeg_progress(self, key: str, value: str, unit: DownloadUnit) -> None:
        """Accumulate one ffmpeg key=value block (section downloads).

        ``out_time_us``, never ``out_time_ms``: the ``_ms`` key carries microseconds too
        (confirmed again on ffmpeg 9.0.1 -- both read ``-8559000`` on the same sample),
        so reading it as milliseconds inflates every position by 1000x.

        That sample is also negative, which is not a bug: a section download's timeline
        starts inside the seek-back padding, before the requested start.  Position is
        surfaced raw; the fraction is byte-driven, which is what ``jobs.py`` does too.
        """
        self._fields[key] = value
        if key != "progress":
            return
        fields = self._fields
        self._fields = {} if value != "end" else fields
        total_size = int(_float_or(fields.get("total_size", "0")))
        out_time = _float_or(fields.get("out_time_us", "0")) / 1_000_000.0
        self._last_out_time = out_time
        self._last_speed = _float_or(fields.get("speed", "0").rstrip("x").strip())
        self._emit(
            unit,
            out_time=out_time,
            total_size=total_size,
            speed=_float_or(fields.get("speed", "0").rstrip("x").strip()),
            fps=_float_or(fields.get("fps", "0")),
            frame=int(_float_or(fields.get("frame", "0"))),
            bitrate=fields.get("bitrate", "N/A"),
        )

    def _ytdlp_progress(self, line: str, unit: DownloadUnit) -> None:
        """Parse one ``--progress-template`` line (whole-video downloads).

        A section download emits exactly one of these, at ``status=finished`` -- measured
        -- which is why ffmpeg's own progress is injected as well.
        """
        fields: dict[str, str] = {}
        for token in line[len(_PROGRESS_PREFIX):].strip().split():
            if "=" in token:
                key, _, value = token.partition("=")
                fields[key] = value
        downloaded = int(_float_or(fields.get("db", "0")))
        total = _float_or(fields.get("tb", "0")) or _float_or(fields.get("tbe", "0"))
        # A section download reports here only once, at status=finished, after ffmpeg
        # has already reported the real position.  Carrying it forward keeps the final
        # sample from reading 0.00s / 0.00x, which looks like a failure.
        self._emit(
            unit,
            out_time=self._last_out_time,
            total_size=downloaded,
            speed=self._last_speed,
            fps=0.0,
            frame=0,
            bitrate=f"{_float_or(fields.get('spd', '0')) * 8 / 1000:.0f}kbits/s",
            planned_override=int(total) if total else 0,
        )

    def _emit(
        self,
        unit: DownloadUnit,
        *,
        out_time: float,
        total_size: int,
        speed: float,
        fps: float,
        frame: int,
        bitrate: str,
        planned_override: int = 0,
    ) -> None:
        planned_bytes = self.request.planned_bytes
        if planned_override and len(self.request.units) == 1:
            # yt-dlp knows the real total for a whole-file download; prefer it over our
            # duration x tbr estimate once it is available.
            planned_bytes = max(planned_bytes, planned_override)
        progress = Progress(
            unit=unit.index,
            unit_count=len(self.request.units),
            out_time=out_time,
            total_size=total_size,
            speed=speed,
            fps=fps,
            frame=frame,
            bitrate=bitrate,
            elapsed=time.time() - self._started,
            done_bytes=self._done_bytes + total_size,
            done_duration=self._done_duration + max(0.0, out_time),
            planned_bytes=planned_bytes,
            planned_duration=self.request.planned_duration,
        )
        self._latest = progress
        if self.on_progress is not None:
            try:
                self.on_progress(progress)
            except Exception:  # pragma: no cover - a UI callback must not kill a job
                log.debug("progress callback raised", exc_info=True)

    # -- results -----------------------------------------------------------------------

    def _collect(self, unit: DownloadUnit) -> list[WinPath]:
        """Finished media files in the work dir, newest last.

        Read off the filesystem rather than parsed out of yt-dlp's stdout: ``--print``
        destroys the emoji in these filenames, and the ``after_move`` template is one
        more thing to keep in step with the post-processor chain.  ``.part``,
        ``.ytdl`` and the cached ``info.json`` are skipped.
        """
        try:
            entries = sorted(os.listdir(unit.work_dir.linux))
        except OSError as exc:
            raise DownloadError(f"cannot list {unit.work_dir.linux}: {exc}") from exc
        out: list[WinPath] = []
        for name in entries:
            if name.endswith((".part", ".ytdl", ".info.json", ".txt", ".tmp")):
                continue
            path = unit.work_dir.joinpath(name)
            if path.is_file() and path.stat().st_size > 0:
                out.append(path)
        return out

    def _verify(self, path: WinPath, unit: DownloadUnit) -> tuple[MediaInfo, list[str]]:
        """Cheap post-download probe.  Raises rather than publishing a bad file."""
        try:
            document = probe_json(path)
        except ProbeError as exc:
            raise DownloadError(
                f"{path.name}: cannot be probed after writing -- the container index is "
                f"missing or unreadable. Kept at {path.linux}. {exc}"
            ) from exc
        info = parse_probe_json(document, path)
        problems: list[str] = []
        # NOT info.stream_layout: that is codec_tag_string, which Matroska does not
        # carry -- it reads '[0][0][0][0]' for every stream in an mkv.
        notes = [
            "streams "
            + str(tuple(f"{s.codec_type}:{s.codec_name}" for s in info.streams))
        ]

        if not self.request.options.audio_only and info.video is None:
            problems.append("no video stream in the downloaded file")
        if info.audio is None:
            problems.append("no audio stream in the downloaded file")
        duration = float(info.duration or 0.0)
        if duration <= 0:
            problems.append("the downloaded file reports no duration")
        notes.append(f"duration {duration:.3f}s")

        if unit.section is not None and duration > 0:
            start, end = unit.section.resolved(self.request.meta.duration)
            requested = end - start
            if duration < requested - 0.5:
                problems.append(
                    f"got {duration:.3f}s but asked for {requested:.3f}s -- the section "
                    "is short, which means the transfer was truncated"
                )
            elif duration > requested * 3 + 15:
                # The head pad is real and can be large (measured up to 10 s), but a file
                # several times the requested length means the range was ignored and the
                # whole video came down.
                problems.append(
                    f"got {duration:.3f}s for a {requested:.3f}s request -- the range "
                    "was not honoured; check that the resolved format is not HLS"
                )

        if problems:
            raise DownloadError(
                f"{path.name} failed verification and was NOT published. It is kept at "
                f"{path.linux} as evidence.\n  - " + "\n  - ".join(problems)
            )
        return info, notes

    def _first_video_pts(self, path: WinPath) -> float:
        """pts of the first video packet.  Often > 0 in a section file.

        Measured: on a 480p section the container starts at the audio track's seek point
        and the first video packet sits 4.266 s in, so the two streams do not share a
        start.  Reporting only the container start would misstate where the picture
        actually begins.
        """
        argv = binaries().ffprobe.argv(
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time",
            "-read_intervals", "%+1",
            "-of", "json",
            path.win,
        )
        try:
            proc = run(argv, timeout=60)
            packets = json.loads(proc.stdout or "{}").get("packets") or []
        except (OSError, subprocess.SubprocessError, ValueError):
            return 0.0
        for packet in packets:
            value = _number(packet.get("pts_time"))
            if value is not None:
                return max(0.0, value)
        return 0.0

    def _trim(self, path: WinPath, outcome: SectionOutcome | None) -> TrimResult:
        """Lossless local trim of the seek-back padding, via ``timeline.build_plan``."""
        if outcome is None:
            return TrimResult(
                applied=False, output=None, requested_start=0.0, resolved_start=0.0,
                message="no section outcome to trim against",
            )
        return trim_locally(
            path,
            outcome,
            index=self.index,
            job_id=self.job_id,
            container=self.request.options.container,
        )

    def _publish(self, path: WinPath, unit: DownloadUnit) -> WinPath:
        """Atomic same-volume ``os.replace`` from the work dir into the destination."""
        stem, ext = os.path.splitext(path.name)
        suffix = _unit_suffix(self.request, unit) if unit.kind == "section" else ""
        final = unit.output_dir.joinpath(f"{stem}{suffix}{ext}")
        if final.exists() and not self.request.options.overwrite:
            raise DownloadError(
                f"{final.linux} already exists and overwrite is off. The finished file "
                f"is kept at {path.linux}."
            )
        try:
            os.replace(path.linux, final.linux)
        except OSError as exc:
            raise DownloadError(
                f"could not publish {path.linux} as {final.linux}: {exc}. "
                "The downloaded file is intact under its temp name."
            ) from exc
        log.info("published %s", final.linux)
        return final

    def _note(self, message: str) -> None:
        if not message:
            return
        self._messages.append(message)
        log.info("%s", message)
        if self.on_log is not None:
            try:
                self.on_log(message)
            except Exception:  # pragma: no cover
                log.debug("log callback raised", exc_info=True)


_FFMPEG_KEYS = frozenset(
    {
        "frame", "fps", "bitrate", "total_size", "out_time_us", "out_time_ms",
        "out_time", "dup_frames", "drop_frames", "speed", "progress",
    }
)


# --------------------------------------------------------------------------------------
# local trimming
# --------------------------------------------------------------------------------------


def trim_locally(
    path: WinPath,
    outcome: SectionOutcome,
    *,
    index: KeyframeIndex | None = None,
    job_id: str | None = None,
    container: str = "mkv",
    max_overshoot: float = MAX_SNAP_OVERSHOOT,
) -> TrimResult:
    """Cut the seek-back padding off a delivered section, losslessly, in one pass.

    The cut math is ``timeline.build_plan`` -- the same algebra the GoPro renderer uses,
    with the same rule: **the inpoint snaps UP onto a probed keyframe**, because an
    unsnapped inpoint makes the concat demuxer seek backwards and emit negative
    timestamps (invariants section 3), and section 16 shows that failure is invisible in
    the finished file.

    What differs is the *judgement* about the result.  For GoPro the user is deleting
    dead time, so snapping up is free.  Here they are targeting a moment, so snapping up
    costs them the front of it -- measured at 3.578 s on a 4K section file whose
    keyframes sat at 0.000 and 6.006 with the requested start at 2.428.  This function
    therefore refuses above ``max_overshoot`` and leaves the padded file alone rather
    than silently cutting past the action.
    """
    keyframes = index if index is not None else default_index()
    local_target = outcome.local_offset_of_request
    if local_target <= 0.001:
        return TrimResult(
            applied=False,
            output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            message="nothing to trim: the delivered file already starts on the request",
        )

    try:
        info = parse_probe_json(probe_json(path), path)
    except ProbeError as exc:
        return TrimResult(
            applied=False, output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            message=f"trim skipped: {path.name} could not be probed ({exc})",
        )

    members = (
        TimelineMember(
            path=path,
            duration=float(info.duration or outcome.delivered_duration),
            offset=0.0,
            frame_duration=1.0 / float(info.video.avg_frame_rate)
            if info.video is not None and info.video.avg_frame_rate
            else 1.0 / 60.0,
            size=info.size,
            index=0,
        ),
    )

    snap = keyframes.snap_up(path, local_target, duration=members[0].duration)
    if snap is None:
        return TrimResult(
            applied=False, output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            message=(
                f"trim skipped: no keyframe at or after {local_target:.3f}s in "
                f"{path.name}. No cut position is ever invented."
            ),
        )
    overshoot = outcome.actual_start + snap.resolved - outcome.requested_start
    if overshoot > max_overshoot:
        return TrimResult(
            applied=False, output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            snaps=(snap,),
            message=(
                f"trim refused: the nearest keyframe at or after the requested start is "
                f"{overshoot:.3f}s late (limit {max_overshoot:.3f}s), so trimming would "
                f"cut off the first {overshoot:.3f}s of what you asked for. Keeping the "
                f"file as delivered -- it starts {outcome.head_pad:.3f}s early at "
                f"{format_timestamp(outcome.actual_start)}."
            ),
        )

    def _snapper(member: TimelineMember, when: float) -> Snap | None:
        return keyframes.snap_up(member.path, when, duration=member.duration, name=member.name)

    plan: RenderPlan = build_plan(
        members, [(snap.resolved, members[0].duration)], snap_up=_snapper
    )
    if not plan.segments:
        return TrimResult(
            applied=False, output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            snaps=(snap,),
            message="trim skipped: the plan produced no segments",
        )

    identifier = job_id or uuid.uuid4().hex[:12]
    work = work_dir_for(path)
    script = write_script(
        plan.segments,
        work,
        identifier,
        suffix="-trim",
        header=(
            f"o2k youtube trim of {path.name}\n"
            f"requested source start {format_timestamp(outcome.requested_start)}, "
            f"cutting at local {snap.resolved:.3f}s "
            f"(source {format_timestamp(outcome.actual_start + snap.resolved)})"
        ),
    )
    partial = path.with_name(f".{path.stem}.o2k-{identifier}.partial.{container}")
    argv = binaries().ffmpeg.argv(
        "-hide_banner",
        "-loglevel", "warning",
        "-y",
        "-nostats",
        "-f", "concat",
        "-safe", "0",
        "-i", script.win,
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-c", "copy",
        # Safe unconditionally here, unlike the GoPro render where it is safe only
        # because `tmcd` is unmapped (invariants section 4): a YouTube download has no
        # tmcd track at all, and nothing but one video and one audio stream.
        "-avoid_negative_ts", "make_zero",
        "-f", "matroska" if container == "mkv" else "mp4",
        partial.win,
    )
    proc = run(argv, timeout=3600)
    if proc.returncode != 0 or not partial.exists():
        try:
            os.unlink(partial.linux)
        except OSError:
            pass
        return TrimResult(
            applied=False, output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            snaps=(snap,),
            message=(
                f"trim failed (ffmpeg exit {proc.returncode}); keeping the delivered "
                f"file: {(proc.stderr or '').strip()[:300]}"
            ),
        )

    try:
        trimmed = parse_probe_json(probe_json(partial), partial)
    except ProbeError as exc:
        return TrimResult(
            applied=False, output=path,
            requested_start=outcome.requested_start,
            resolved_start=outcome.actual_start,
            duration=outcome.delivered_duration,
            snaps=(snap,),
            message=f"trim produced an unreadable file, kept the original: {exc}",
        )
    os.replace(partial.linux, path.linux)
    resolved = outcome.actual_start + snap.resolved
    return TrimResult(
        applied=True,
        output=path,
        requested_start=outcome.requested_start,
        resolved_start=resolved,
        duration=float(trimmed.duration or 0.0),
        snaps=(snap,),
        message=(
            f"trimmed {snap.resolved:.3f}s of seek-back padding: the clip now starts at "
            f"{format_timestamp(resolved)} ({overshoot:+.3f}s from the request), "
            f"{trimmed.duration or 0.0:.3f}s long"
        ),
    )


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def _build_parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(
        prog="o2k-yt",
        description="Fetch a YouTube video, a chapter, or a time range, losslessly.",
    )
    parser.add_argument("url", help="video URL or 11-character id")
    parser.add_argument("-d", "--dest", default=DEFAULT_DEST)
    parser.add_argument("--info", action="store_true", help="print metadata and exit")
    parser.add_argument("--chapters", action="store_true", help="list chapters and exit")
    parser.add_argument("--formats", action="store_true", help="list formats and exit")
    parser.add_argument(
        "-c", "--chapter", action="append", type=int, metavar="N",
        help="download chapter N (1-based); repeatable",
    )
    parser.add_argument(
        "-r", "--range", action="append", metavar="START-END",
        help="download a time range, e.g. 01:00:00-01:00:30; repeatable",
    )
    parser.add_argument(
        "--last", metavar="DURATION",
        help="download the last DURATION of the video, e.g. 2:00",
    )
    parser.add_argument("--split-chapters", action="store_true")
    parser.add_argument(
        "--mp4", action="store_true",
        help="force MP4 (see the warning: vp09-in-MP4 will not open in Premiere)",
    )
    parser.add_argument("--audio-only", action="store_true")
    parser.add_argument("--no-cookies", action="store_true")
    parser.add_argument("--cookies-file", metavar="PATH")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--trim", choices=(TRIM_NONE, TRIM_KEYFRAME), default=TRIM_NONE,
        help="trim the section's seek-back padding to a keyframe (may start late)",
    )
    parser.add_argument("--refresh", action="store_true", help="ignore cached metadata")
    parser.add_argument("--dry-run", action="store_true", help="plan and preflight only")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def _parse_range(text: str) -> Section:
    """``01:00:00-01:00:30`` -> :class:`Section`.  ``-inf`` end is allowed."""
    body = text.strip()
    # Split on the last '-' that is not inside a timestamp; timestamps use ':' only.
    if body.count("-") != 1:
        raise YouTubeError(f"range must be START-END, got {text!r}")
    head, _, tail = body.partition("-")
    start = parse_timestamp(head)
    end = None if tail.strip().lower() == "inf" else parse_timestamp(tail)
    return Section(start=start, end=end)


def main(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - CLI wiring
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-7s %(name)s: %(message)s",
    )

    cookies = CookieSource.disabled() if args.no_cookies else CookieSource(
        browser=args.browser, cookie_file=args.cookies_file
    )

    if args.info or args.chapters or args.formats:
        meta = fetch_metadata(args.url, refresh=args.refresh, cookies=cookies)
        if args.formats:
            for fmt in meta.formats:
                print(fmt.describe())
        else:
            print(meta.describe())
        return 0

    sections: list[Section] = []
    for text in args.range or ():
        sections.append(_parse_range(text))
    if args.last:
        sections.append(Section(start=parse_timestamp(args.last), from_end=True,
                                label=f"last {args.last}"))

    options = DownloadOptions(
        dest=args.dest,
        container="mp4" if args.mp4 else "mkv",
        audio_only=args.audio_only,
        cookies=cookies,
        overwrite=args.overwrite,
        trim=args.trim,
        split_chapters=args.split_chapters,
    )
    request = plan_download(
        args.url, options=options, sections=sections or None,
        chapters=args.chapter, refresh=args.refresh,
    )
    print(request.describe())
    checks = preflight(request, raise_on_block=not args.dry_run)
    for check in checks:
        if check.severity != "info" or args.verbose:
            print(f"  {check}")
    if args.dry_run:
        return 1 if any(c.blocking for c in checks) else 0

    def show(progress: Progress) -> None:
        print("\r" + progress.describe(), end="", flush=True)

    job = DownloadJob(request, on_progress=show)
    try:
        result = job.run()
    except KeyboardInterrupt:
        job.cancel()
        result = JobResult(job_id=job.job_id, status="cancelled")
    print()
    print(result.describe())
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
