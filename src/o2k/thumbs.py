"""Thumbnail strips around merge seams, and the small helpers the cut UI needs.

The user picks cut points by dragging over a strip of **real frames** taken from around
each merge seam.  Two things therefore matter more than anything else here:

1. **Every emitted frame carries its exact virtual-timeline timestamp.**  Nothing in this
   module multiplies a frame index by an assumed interval.  Each JPEG's time is the
   *measured* presentation timestamp of the packet it was decoded from, read back from
   ffmpeg as an integer in the source stream's own time base and cross-checked against
   ``keyframes.py``.  A thumbnail whose time is a guess is worse than no thumbnail.
2. **Speed.**  Strips are re-cut constantly while the user browses, on the slowest device
   in the machine.

Measured on this machine, 2026-08, against the real library
(``ffmpeg 9.0.1-full_build-www.gyan.dev``, sources on ``D:``):

============================================================  ==========  ==========
60 s strip, 320 px wide, ``-q:v 6``                           HERO8 h264  HERO13 hevc
============================================================  ==========  ==========
``-skip_frame nokey`` alone (the recipe in the invariants doc)  4.0-6.5 s   6.0-8.1 s
``-discard:v nokey`` as well (what this module does)            0.6-1.0 s   0.9-1.5 s
second call, served from the on-disk cache                     ~0.001 s    ~0.001 s
============================================================  ==========  ==========

Three findings from that work contradict, or materially extend,
``docs/ffmpeg-invariants.md`` section 8.  They are recorded next to the code that depends
on them and summarised here:

* **``-skip_frame nokey`` is not the lever.**  It stops the *decoder* wasting time on
  inter frames, but the *demuxer* still reads every packet off the platter, and reading
  is the whole cost: a 60 s window of 4K HEVC is ~700 MB.  ``-discard:v nokey`` is what
  makes the demuxer skip those packets, and it is worth 4-7x.  Discarding audio and data
  as well (``-discard:a all -discard:d all``) is worth another ~40% on the HERO8, whose
  ``gpmd``/``tmcd``/``fdsc`` packets are interleaved through the file.  Curiously the
  *unqualified* ``-discard nokey`` is much **slower** than ``-discard:v nokey`` (5-11 s
  vs 0.9-2.7 s on the same file) -- always qualify the stream.
* **The published 0.4 s / 3.3 s figures are warm-cache numbers.**  With
  ``-skip_frame nokey`` alone, the identical window costs 6.07 s cold and 1.31 s on an
  immediate repeat.  Any strip figure quoted without stating cache state is meaningless.
* **The documented command line produces zero frames on this footage.**  The HEVC video is
  full-range, and the mjpeg encoder refuses it::

      [mjpeg] Non full-range YUV is non-standard, set strict_std_compliance to at most
              unofficial to use it.
      [out#0/image2] Nothing was written into output file ...

  ``format=yuvj420p`` in the filter chain is mandatory, not cosmetic.

And one negative result worth keeping: **do not parallelise strip extraction.**  Splitting
a 60 s window into 4 concurrent 15 s ffmpeg runs took 9.2 s against 6.0 s serial, and 6
concurrent runs took 14.3 s.  The drive punishes concurrent seeks.  All extraction here is
funnelled through one gate, with interactive requests given priority over pre-warming.

Everything this module returns is plain data -- floats, strings, tuples -- with
``as_dict()`` on the aggregates.  The web layer never needs to know ffmpeg exists.
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import statistics
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

from .keyframes import GRID_SECONDS, GridReport, KeyframeError, KeyframeIndex, default_index
from .probe import MediaInfo, ProbeError, probe_many
from .probecache import cache_dir
from .timeline import TimelineMember, members_from_media
from .winexec import WinPath, binaries, popen, run

__all__ = [
    "THUMB_CACHE_VERSION",
    "CacheEntry",
    "CacheReport",
    "ExtractionError",
    "LoudnessPoint",
    "LoudnessTrace",
    "PlayerHandle",
    "PrewarmProgress",
    "PrewarmTask",
    "ProxyDecision",
    "Seam",
    "Strip",
    "SuggestedRegion",
    "Thumb",
    "ThumbCache",
    "ThumbSpec",
    "Thumbnailer",
    "ThumbsError",
    "proxies_from_sources",
    "thumb_cache_dir",
    "thumbnailer_for_media",
]

log = logging.getLogger("o2k.thumbs")


# --------------------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------------------


class ThumbsError(RuntimeError):
    """Base class for every failure raised by this module."""


class ExtractionError(ThumbsError):
    """An ffmpeg strip extraction failed, or produced output we cannot trust."""


# --------------------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------------------

#: Bump when the extraction command line or the cache layout changes.  It is part of every
#: cache key, so a bump orphans old entries rather than mixing them in.  ``prune()``
#: reclaims them.
THUMB_CACHE_VERSION = 1

#: Times closer together than this are the same instant.  Matches ``timeline.TOL``.
TOL = 0.0011

#: How far the *measured* keyframe cadence may sit from :data:`keyframes.GRID_SECONDS`
#: before a strip carries a warning.  One frame at 60000/1001 is 0.016683 s; a cadence
#: that is out by more than half a frame is a different grid, not rounding.
_CADENCE_TOLERANCE = 0.010

#: Window used to *measure* the cadence with ``keyframes.py``.  Wide enough for ~10 GOPs.
_CADENCE_WINDOW = 12.0

_EXTRACT_TIMEOUT = 900.0
_LOUDNESS_TIMEOUT = 900.0

#: ``-stats_mux_pre`` prints one line per muxed packet.  ``{ptsi}`` is the *input* packet
#: pts, an integer in the input stream's own time base -- the most precise timestamp
#: ffmpeg will hand back, and exact rather than a re-parsed decimal string.
_STATS_FMT = "{ptsi}"

_JPEG_RE = re.compile(r"^t_(\d{4,})\.jpg$")


@dataclass(frozen=True, slots=True)
class ThumbSpec:
    """Everything that changes the *bytes* of a strip, and therefore its cache key."""

    width: int = 320
    """Target width in pixels.  Never upscaled past the source (see :meth:`filtergraph`)."""

    quality: int = 6
    """``-q:v``.  2 is best, 31 worst; 6 is a good compromise for a 320 px strip."""

    tile_seconds: float = 30.0
    """Extraction granularity.  Strips are assembled from cached, half-open
    ``[n*tile, (n+1)*tile)`` tiles aligned to each member's own zero, so panning the
    window by a few seconds re-renders nothing."""

    window_seconds: float = 60.0
    """Default half-width of a seam strip: +/- this much around the seam."""

    def filtergraph(self) -> str:
        r"""``scale`` + ``format``, as one graph.  **Never contains a path.**

        ``min(width, iw)`` keeps a 960x540 ``.LRV`` proxy (or a 128x72 fixture) from being
        pointlessly upscaled.  ``format=yuvj420p`` is **required**: this footage is
        full-range and the mjpeg encoder hard-refuses full-range ``yuv420p``, producing an
        empty output file.  The ``\,`` escapes the comma for the filter parser -- these
        arguments go through an argv list, never a shell.
        """
        graph = rf"scale=w=min({int(self.width)}\,iw):h=-2,format=yuvj420p"
        _assert_pathless_filter(graph)
        return graph

    def cache_fingerprint(self) -> str:
        return f"v{THUMB_CACHE_VERSION}|w{self.width}|q{self.quality}|{self.filtergraph()}"


# --------------------------------------------------------------------------------------
# value types -- all directly serialisable
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Thumb:
    """One extracted frame, with everything the UI needs to place and label it."""

    virtual_time: float
    """Position on the concatenated session timeline.  This is what the user drags on."""

    local_time: float
    """Position within :attr:`member_name`'s own file."""

    member_index: int
    member_name: str

    path: str
    """Absolute WSL path of the JPEG.  The web layer serves or copies this."""

    width: int
    height: int

    pts: int
    """Raw presentation timestamp, in :attr:`time_base` units of the file it came from.
    Kept so a caller can compare frames exactly, with no float rounding."""

    time_base: str
    """``"1/60000"``.  ``pts * time_base == local_time``, exactly."""

    source: str
    """``"original"`` | ``"proxy"`` -- which file the pixels came from."""

    def as_dict(self) -> dict[str, Any]:
        return {
            "virtual_time": self.virtual_time,
            "local_time": self.local_time,
            "member_index": self.member_index,
            "member_name": self.member_name,
            "path": self.path,
            "width": self.width,
            "height": self.height,
            "pts": self.pts,
            "time_base": self.time_base,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class Seam:
    """A boundary between two consecutive members of the virtual timeline."""

    index: int
    """Index of the member that *starts* at this seam."""

    time: float
    """Virtual time of the boundary -- exactly ``members[index].offset``."""

    before: str
    after: str

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "time": self.time, "before": self.before, "after": self.after}


@dataclass(frozen=True, slots=True)
class Strip:
    """A run of thumbnails covering one span of the virtual timeline."""

    start: float
    """Virtual time of the left edge, **after clamping** to the timeline."""

    end: float
    """Virtual time of the right edge, after clamping."""

    frames: tuple[Thumb, ...]

    seam: float | None = None
    """The seam this strip was built around, if any."""

    members: tuple[str, ...] = ()
    """Member filenames the strip spans, in timeline order."""

    cadence: float = 0.0
    """Measured keyframe spacing, in seconds -- the median gap between the frames that
    were actually produced.  ``1.001`` on this footage, but derived, never assumed."""

    requested_start: float = 0.0
    requested_end: float = 0.0
    """What the caller asked for, before clamping.  ``requested_* != *`` is exactly the
    "this seam is near a member edge" case the UI wants to show."""

    clamped: bool = False

    warnings: tuple[str, ...] = ()
    tiles_cached: int = 0
    tiles_rendered: int = 0
    elapsed: float = 0.0

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def frame_at(self, when: float) -> Thumb | None:
        """The frame whose time is nearest ``when``.  ``None`` for an empty strip."""
        if not self.frames:
            return None
        return min(self.frames, key=lambda f: abs(f.virtual_time - when))

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "seam": self.seam,
            "members": list(self.members),
            "cadence": self.cadence,
            "requested_start": self.requested_start,
            "requested_end": self.requested_end,
            "clamped": self.clamped,
            "warnings": list(self.warnings),
            "tiles_cached": self.tiles_cached,
            "tiles_rendered": self.tiles_rendered,
            "elapsed": self.elapsed,
            "frames": [f.as_dict() for f in self.frames],
        }


@dataclass(frozen=True, slots=True)
class ProxyDecision:
    """Why a ``.LRV`` proxy was, or was not, used for one member.

    A proxy is **probed, never sniffed by extension**: GoPro writes a perfectly valid MP4
    and calls it ``.LRV``, and something else entirely could be sitting there.  A proxy is
    only trusted when its duration and frame rate match the original, because the whole
    point of the strip is that the timestamps are the original's timestamps.
    """

    member: str
    accepted: bool
    reason: str
    proxy_path: str | None = None
    proxy_duration: float | None = None
    original_duration: float | None = None
    proxy_fps: str | None = None
    original_fps: str | None = None
    proxy_dimensions: tuple[int, int] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "member": self.member,
            "accepted": self.accepted,
            "reason": self.reason,
            "proxy_path": self.proxy_path,
            "proxy_duration": self.proxy_duration,
            "original_duration": self.original_duration,
            "proxy_fps": self.proxy_fps,
            "original_fps": self.original_fps,
            "proxy_dimensions": list(self.proxy_dimensions) if self.proxy_dimensions else None,
        }


@dataclass(frozen=True, slots=True)
class LoudnessPoint:
    virtual_time: float
    local_time: float
    member_name: str
    rms_db: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "virtual_time": self.virtual_time,
            "local_time": self.local_time,
            "member_name": self.member_name,
            "rms_db": self.rms_db,
        }


@dataclass(frozen=True, slots=True)
class SuggestedRegion:
    """A quiet span the tool **proposes**.  It never becomes a cut on its own."""

    start: float
    end: float
    mean_db: float
    reason: str = "quiet"

    @property
    def duration(self) -> float:
        return self.end - self.start

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "mean_db": self.mean_db,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class LoudnessTrace:
    """An RMS level trace over a span of the virtual timeline, plus *proposals*."""

    start: float
    end: float
    points: tuple[LoudnessPoint, ...]
    suggestions: tuple[SuggestedRegion, ...] = ()
    threshold_db: float = 0.0
    floor_db: float = 0.0
    ceiling_db: float = 0.0
    warnings: tuple[str, ...] = ()
    elapsed: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "threshold_db": self.threshold_db,
            "floor_db": self.floor_db,
            "ceiling_db": self.ceiling_db,
            "warnings": list(self.warnings),
            "elapsed": self.elapsed,
            "points": [p.as_dict() for p in self.points],
            "suggestions": [s.as_dict() for s in self.suggestions],
        }


# --------------------------------------------------------------------------------------
# on-disk cache
# --------------------------------------------------------------------------------------


def thumb_cache_dir() -> str:
    """``<cache_dir>/thumbs`` -- normally ``~/.cache/o2k/thumbs``."""
    return os.path.join(cache_dir(), "thumbs")


@dataclass(frozen=True, slots=True)
class CacheEntry:
    key: str
    path: str
    bytes: int
    frames: int
    last_used: float
    source: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "path": self.path,
            "bytes": self.bytes,
            "frames": self.frames,
            "last_used": self.last_used,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class CacheReport:
    root: str
    entries: int
    frames: int
    bytes: int
    oldest: float | None = None
    newest: float | None = None

    @property
    def megabytes(self) -> float:
        return self.bytes / 1e6

    def describe(self) -> str:  # pragma: no cover - display only
        return (
            f"{self.entries} cached strip tile(s), {self.frames} frames, "
            f"{self.megabytes:.1f} MB under {self.root}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "entries": self.entries,
            "frames": self.frames,
            "bytes": self.bytes,
            "megabytes": self.megabytes,
            "oldest": self.oldest,
            "newest": self.newest,
        }


@dataclass(frozen=True, slots=True)
class _TileContent:
    """One cached tile: the JPEGs it holds, and each one's exact source pts."""

    directory: str
    files: tuple[str, ...]
    pts: tuple[int, ...]
    width: int
    height: int
    time_base: Fraction
    source_kind: str


class ThumbCache:
    """Content-addressed strip tiles under ``~/.cache/o2k/thumbs/``.

    A tile is keyed on the **file's identity** (Windows path, size, ``mtime_ns``) together
    with the tile's position, length and every rendering parameter.  Any edit to the
    source, or any change to the spec, is a miss rather than a stale hit.

    Writes are atomic: a tile is built in ``.tmp/<uuid>/`` and ``os.rename``d into place,
    so a cancelled pre-warm can never leave a half-written tile that a later read would
    trust.
    """

    def __init__(self, root: str | None = None) -> None:
        self.root = root or thumb_cache_dir()
        self._lock = threading.Lock()

    # -- keys --------------------------------------------------------------------------

    @staticmethod
    def key(
        *,
        win_path: str,
        size: int,
        mtime_ns: int,
        tile_start: float,
        tile_length: float,
        spec: ThumbSpec,
    ) -> str:
        raw = "\x1f".join(
            (
                spec.cache_fingerprint(),
                win_path,
                str(size),
                str(mtime_ns),
                f"{tile_start:.6f}",
                f"{tile_length:.6f}",
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]

    def path_for(self, key: str) -> str:
        return os.path.join(self.root, key[:2], key)

    # -- reads -------------------------------------------------------------------------

    def load(self, key: str) -> _TileContent | None:
        """Return a complete cached tile, or ``None``.

        A tile whose ``meta.json`` is unreadable, whose schema is unknown, or whose JPEG
        list does not match what is on disk is treated as absent and removed: a partial
        strip that *looks* complete is the failure mode worth spending a re-render on.
        """
        directory = self.path_for(key)
        meta_path = os.path.join(directory, "meta.json")
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get("schema") != 1:
            return None
        frames = meta.get("frames")
        if not isinstance(frames, list):
            return None
        files: list[str] = []
        pts: list[int] = []
        for entry in frames:
            if not isinstance(entry, dict):
                return None
            name = entry.get("file")
            stamp = entry.get("pts")
            if not isinstance(name, str) or not isinstance(stamp, int):
                return None
            full = os.path.join(directory, name)
            if not os.path.isfile(full):
                log.debug("thumbs: cache tile %s lost %s; discarding", key, name)
                self.discard(key)
                return None
            files.append(full)
            pts.append(stamp)
        try:
            time_base = Fraction(str(meta.get("time_base", "1/60000")))
        except (ValueError, ZeroDivisionError):
            return None
        with contextlib.suppress(OSError):
            os.utime(directory, None)  # LRU: pruning reads the directory mtime
        return _TileContent(
            directory=directory,
            files=tuple(files),
            pts=tuple(pts),
            width=int(meta.get("width", 0)),
            height=int(meta.get("height", 0)),
            time_base=time_base,
            source_kind=str(meta.get("source_kind", "original")),
        )

    # -- writes ------------------------------------------------------------------------

    def new_staging_dir(self) -> str:
        staging = os.path.join(self.root, ".tmp", uuid.uuid4().hex)
        os.makedirs(staging, exist_ok=True)
        return staging

    def commit(self, key: str, staging: str, meta: Mapping[str, Any]) -> str:
        """Write ``meta.json`` into ``staging`` and move the whole directory into place."""
        with open(os.path.join(staging, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(dict(meta), fh)
        final = self.path_for(key)
        os.makedirs(os.path.dirname(final), exist_ok=True)
        with self._lock:
            if os.path.isdir(final):
                # Another thread rendered the same tile first.  Its copy is as good as
                # ours; keep it and drop the duplicate rather than racing a replace.
                shutil.rmtree(staging, ignore_errors=True)
                return final
            try:
                os.rename(staging, final)
            except OSError:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        return final

    def discard(self, key: str) -> None:
        shutil.rmtree(self.path_for(key), ignore_errors=True)

    # -- housekeeping ------------------------------------------------------------------

    def entries(self) -> list[CacheEntry]:
        out: list[CacheEntry] = []
        if not os.path.isdir(self.root):
            return out
        for bucket in sorted(os.listdir(self.root)):
            if bucket == ".tmp":
                continue
            bucket_dir = os.path.join(self.root, bucket)
            if not os.path.isdir(bucket_dir):
                continue
            for key in sorted(os.listdir(bucket_dir)):
                directory = os.path.join(bucket_dir, key)
                if not os.path.isdir(directory):
                    continue
                total = 0
                frames = 0
                try:
                    names = os.listdir(directory)
                except OSError:  # pragma: no cover - vanished mid-walk
                    continue
                for name in names:
                    try:
                        total += os.path.getsize(os.path.join(directory, name))
                    except OSError:  # pragma: no cover - vanished mid-walk
                        continue
                    if _JPEG_RE.match(name):
                        frames += 1
                source = ""
                with contextlib.suppress(OSError, ValueError):
                    with open(os.path.join(directory, "meta.json"), encoding="utf-8") as fh:
                        source = str(json.load(fh).get("source", ""))
                try:
                    used = os.stat(directory).st_mtime
                except OSError:  # pragma: no cover - vanished mid-walk
                    continue
                out.append(
                    CacheEntry(
                        key=key, path=directory, bytes=total, frames=frames,
                        last_used=used, source=source,
                    )
                )
        return out

    def report(self) -> CacheReport:
        entries = self.entries()
        stamps = [e.last_used for e in entries]
        return CacheReport(
            root=self.root,
            entries=len(entries),
            frames=sum(e.frames for e in entries),
            bytes=sum(e.bytes for e in entries),
            oldest=min(stamps) if stamps else None,
            newest=max(stamps) if stamps else None,
        )

    def prune(
        self,
        *,
        max_bytes: int | None = None,
        max_age_seconds: float | None = None,
        keep: Iterable[str] = (),
    ) -> tuple[int, int]:
        """Delete cached tiles.  Returns ``(entries removed, bytes reclaimed)``.

        Age is evicted first, then least-recently-used down to ``max_bytes``.  ``keep``
        names keys that must survive regardless -- the tiles of the strip on screen.
        """
        protect = set(keep)
        everything = self.entries()
        protected_bytes = sum(e.bytes for e in everything if e.key in protect)
        entries = [e for e in everything if e.key not in protect]
        removed = 0
        reclaimed = 0
        now = time.time()

        survivors: list[CacheEntry] = []
        for entry in entries:
            if max_age_seconds is not None and now - entry.last_used > max_age_seconds:
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
                reclaimed += entry.bytes
            else:
                survivors.append(entry)

        if max_bytes is not None:
            total = protected_bytes + sum(e.bytes for e in survivors)
            survivors.sort(key=lambda e: e.last_used)  # oldest first
            for entry in survivors:
                if total <= max_bytes:
                    break
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
                reclaimed += entry.bytes
                total -= entry.bytes

        self.sweep_staging()
        return removed, reclaimed

    def sweep_staging(self, *, older_than: float = 3600.0) -> int:
        """Remove abandoned ``.tmp`` staging directories (a killed process, a crash)."""
        staging_root = os.path.join(self.root, ".tmp")
        if not os.path.isdir(staging_root):
            return 0
        removed = 0
        cutoff = time.time() - older_than
        for name in os.listdir(staging_root):
            directory = os.path.join(staging_root, name)
            try:
                if os.path.isdir(directory) and os.stat(directory).st_mtime < cutoff:
                    shutil.rmtree(directory, ignore_errors=True)
                    removed += 1
            except OSError:  # pragma: no cover - vanished mid-walk
                continue
        return removed

    def clear(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# --------------------------------------------------------------------------------------
# extraction gate
# --------------------------------------------------------------------------------------


class _Gate:
    """Serialises ffmpeg extractions, with foreground priority.

    Measured: concurrent extractions on ``D:`` are *slower* than serial ones (4x15 s in
    parallel took 9.2 s against 6.0 s serial; 6x10 s took 14.3 s).  So exactly one runs at
    a time.  Background pre-warming additionally waits at each tile boundary while any
    foreground request is pending, so browsing never queues behind the warmer.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._pending = 0

    def wake(self) -> None:
        """Nudge anything parked in :meth:`background` -- used by cancellation."""
        with self._cond:
            self._cond.notify_all()

    @contextlib.contextmanager
    def foreground(self):
        with self._cond:
            self._pending += 1
        try:
            with self._lock:
                yield
        finally:
            with self._cond:
                self._pending -= 1
                self._cond.notify_all()

    @contextlib.contextmanager
    def background(self, *, cancel: threading.Event | None = None):
        with self._cond:
            while self._pending:
                if cancel is not None and cancel.is_set():
                    break
                self._cond.wait(timeout=0.25)
        with self._lock:
            yield


# --------------------------------------------------------------------------------------
# internal source record
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Source:
    """The file a member's pixels are actually read from -- original or proxy."""

    path: WinPath
    kind: str
    """``"original"`` | ``"proxy"``."""
    time_base: Fraction
    duration: float
    size: int
    mtime_ns: int


# --------------------------------------------------------------------------------------
# pre-warming
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PrewarmProgress:
    done: int
    total: int
    current: str
    cached: int
    rendered: int
    finished: bool = False
    cancelled: bool = False
    error: str = ""

    @property
    def fraction(self) -> float:
        return self.done / self.total if self.total else 1.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "done": self.done,
            "total": self.total,
            "current": self.current,
            "cached": self.cached,
            "rendered": self.rendered,
            "finished": self.finished,
            "cancelled": self.cancelled,
            "error": self.error,
            "fraction": self.fraction,
        }


class PrewarmTask:
    """A cancellable background pre-warm of every seam strip in a session.

    ~14 seams at ~1 s each is well off the critical path while the user is still browsing
    the session list, and turns the first drag on any seam into a cache hit.

    Cancellation takes effect **between** seams, never by killing ffmpeg mid-flight.
    Invariants doc section 10 is about a render holding a 40 GB partial, but the reasoning
    carries: ``Popen.terminate()`` kills the WSL interop relay and can orphan an
    ``ffmpeg.exe``.  A thumbnail extraction is ~1 s, so waiting it out is free, and the
    staging directory is removed on the way out either way.
    """

    def __init__(
        self,
        thumbnailer: Thumbnailer,
        seams: Sequence[Seam],
        *,
        window: float,
        on_progress: Callable[[PrewarmProgress], None] | None = None,
    ) -> None:
        self._thumbnailer = thumbnailer
        self._seams = tuple(seams)
        self._window = float(window)
        self._on_progress = on_progress
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._progress = PrewarmProgress(done=0, total=len(self._seams), current="", cached=0, rendered=0)

    # -- lifecycle ---------------------------------------------------------------------

    def start(self) -> PrewarmTask:
        if self._thread is not None:
            raise ThumbsError("pre-warm already started")
        self._thread = threading.Thread(target=self._run, name="o2k-thumb-prewarm", daemon=True)
        self._thread.start()
        return self

    def cancel(self) -> None:
        """Ask the warmer to stop.  Returns immediately; the current tile finishes."""
        self._cancel.set()
        self._thumbnailer._gate.wake()

    def join(self, timeout: float | None = None) -> bool:
        if self._thread is None:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    @property
    def progress(self) -> PrewarmProgress:
        with self._lock:
            return self._progress

    # -- body --------------------------------------------------------------------------

    def _emit(self, **changes: Any) -> None:
        with self._lock:
            self._progress = replace(self._progress, **changes)
            snapshot = self._progress
        if self._on_progress is not None:
            try:
                self._on_progress(snapshot)
            except Exception:  # pragma: no cover - a UI callback must not kill the warmer
                log.debug("thumbs: pre-warm progress callback raised", exc_info=True)

    def _run(self) -> None:
        cached = 0
        rendered = 0
        done = 0
        try:
            for seam in self._seams:
                if self._cancel.is_set():
                    self._emit(finished=True, cancelled=True)
                    return
                self._emit(current=f"{seam.before} -> {seam.after}")
                try:
                    strip = self._thumbnailer.seam_strip(
                        seam, window=self._window, background=True, cancel=self._cancel
                    )
                except ThumbsError as exc:
                    if self._cancel.is_set():
                        # Cancellation unwinds through the same exception as a failure.
                        # It is not one: stop quietly, leaving the seam un-warmed.
                        self._emit(finished=True, cancelled=True)
                        return
                    log.warning("thumbs: pre-warm failed at seam %.3f: %s", seam.time, exc)
                else:
                    cached += strip.tiles_cached
                    rendered += strip.tiles_rendered
                done += 1
                self._emit(done=done, cached=cached, rendered=rendered)
            self._emit(finished=True, cancelled=self._cancel.is_set())
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("thumbs: pre-warm thread died")
            self._emit(finished=True, error=str(exc))


# --------------------------------------------------------------------------------------
# player hand-off
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class PlayerHandle:
    """A running ``ffplay.exe`` window, with the coordinates it was opened at."""

    process: subprocess.Popen[str]
    argv: tuple[str, ...]
    member_name: str
    local_time: float
    virtual_time: float
    title: str

    @property
    def running(self) -> bool:
        return self.process.poll() is None

    def close(self, *, timeout: float = 5.0) -> None:
        """Close the player window.

        Unlike a render (invariants doc section 10), ffplay holds no output file, so there
        is nothing to corrupt by killing it -- the worry there is orphaning an
        ``ffmpeg.exe`` that owns a 40 GB partial.  ``q`` on stdin is tried first anyway
        because it is free, but ffplay reads its keys from the SDL window rather than
        stdin, so the escalation to ``terminate`` then ``kill`` is the path that normally
        runs.
        """
        if self.process.poll() is not None:
            return
        with contextlib.suppress(OSError, ValueError):
            if self.process.stdin is not None:
                self.process.stdin.write("q\n")
                self.process.stdin.flush()
                self.process.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=1.0)
        if self.process.poll() is None:
            with contextlib.suppress(OSError):
                self.process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=timeout)
        if self.process.poll() is None:  # pragma: no cover - environment dependent
            with contextlib.suppress(OSError):
                self.process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=timeout)

    def as_dict(self) -> dict[str, Any]:
        return {
            "member_name": self.member_name,
            "local_time": self.local_time,
            "virtual_time": self.virtual_time,
            "title": self.title,
            "running": self.running,
        }


def _clock(seconds: float) -> str:
    """``1:05:04.802``.  Used in the player window title, so both times are readable."""
    negative = seconds < 0
    seconds = abs(float(seconds))
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    rest = seconds - hours * 3600 - minutes * 60
    text = f"{hours}:{minutes:02d}:{rest:06.3f}" if hours else f"{minutes}:{rest:06.3f}"
    return ("-" if negative else "") + text


# --------------------------------------------------------------------------------------
# the thumbnailer
# --------------------------------------------------------------------------------------


class Thumbnailer:
    """Strips, seams, loudness and player hand-off for one virtual timeline.

    The timeline is whatever ``timeline.members_from_media`` produced: the concatenation
    of the session's members, in render order.  **Member offsets are read from
    ``TimelineMember``, never recomputed here** -- an offset derived twice is an offset
    that can disagree with itself, and the whole point of a thumbnail strip is that its
    coordinates match the ones the render will use.
    """

    def __init__(
        self,
        members: Sequence[TimelineMember],
        *,
        infos: Mapping[str, MediaInfo] | Sequence[MediaInfo] | None = None,
        proxies: Mapping[str, WinPath] | None = None,
        spec: ThumbSpec | None = None,
        cache: ThumbCache | None = None,
        index: KeyframeIndex | None = None,
        use_proxies: bool = True,
    ) -> None:
        if not members:
            raise ThumbsError("a thumbnailer needs at least one timeline member")
        self.members = tuple(members)
        self.spec = spec or ThumbSpec()
        self.cache = cache if cache is not None else ThumbCache()
        self._index = index if index is not None else default_index()
        self._use_proxies = bool(use_proxies)

        if infos is None:
            self._infos: dict[str, MediaInfo] = {}
        elif isinstance(infos, Mapping):
            self._infos = dict(infos)
        else:
            self._infos = {info.path.linux: info for info in infos}

        self._proxy_hints: dict[str, WinPath] = dict(proxies or {})
        self._sources: dict[int, _Source] = {}
        self._proxy_decisions: dict[int, ProxyDecision] = {}
        self._cadence: dict[int, tuple[float, tuple[str, ...]]] = {}
        self._gate = _Gate()
        self._lock = threading.RLock()

    # -- timeline geometry -------------------------------------------------------------

    @property
    def duration(self) -> float:
        """Length of the whole virtual timeline."""
        return self.members[-1].end

    @property
    def _offsets(self) -> list[float]:
        return [m.offset for m in self.members]

    def locate(self, virtual_time: float) -> tuple[TimelineMember, float]:
        """Map a virtual time to ``(member, local time)``.

        Half-open ``[offset, end)`` per member, with the final member owning its own end so
        that the very last instant of the timeline resolves to something.
        """
        when = float(virtual_time)
        if when < -TOL or when > self.duration + TOL:
            raise ThumbsError(
                f"{when:.3f}s is outside the timeline (0.000 .. {self.duration:.3f})"
            )
        when = min(max(when, 0.0), self.duration)
        pos = bisect.bisect_right(self._offsets, when + TOL) - 1
        pos = min(max(pos, 0), len(self.members) - 1)
        member = self.members[pos]
        return member, min(max(when - member.offset, 0.0), member.duration)

    def seams(self) -> tuple[Seam, ...]:
        """Every boundary between consecutive members, at ``member.offset``."""
        return tuple(
            Seam(
                index=member.index,
                time=member.offset,
                before=self.members[i - 1].name,
                after=member.name,
            )
            for i, member in enumerate(self.members)
            if i > 0
        )

    # -- probing / sources -------------------------------------------------------------

    def _info(self, path: WinPath) -> MediaInfo:
        cached = self._infos.get(path.linux)
        if cached is None:
            cached = probe_many([path])[0]
            self._infos[path.linux] = cached
        return cached

    @staticmethod
    def _identity(path: WinPath) -> tuple[int, int]:
        try:
            st = os.stat(path.linux)
        except OSError as exc:
            raise ThumbsError(f"{path.linux}: cannot stat: {exc}") from exc
        return st.st_size, st.st_mtime_ns

    def _time_base(self, info: MediaInfo, path: WinPath) -> Fraction:
        video = info.video
        if video is None or not video.time_base:
            raise ThumbsError(f"{path.name}: no video stream time base to resolve frame times with")
        return video.time_base

    def proxy_decision(self, member: TimelineMember) -> ProxyDecision:
        """Decide -- and remember -- whether this member's ``.LRV`` proxy is trustworthy.

        On a card GoPro writes ``GL01NNNN.LRV`` (~960x540) beside every clip, and a strip
        cut from it is near-instant.  The imported ``D:`` library has **none**: GoPro's
        own importer strips them, so library mode always ends up on the originals.  This
        path is therefore exercised against synthetic files, not the library.

        The ``.LRV`` extension proves nothing, so the file is **probed**.  It is accepted
        only if it holds a video stream whose duration and frame rate match the original's,
        because the strip's timestamps are read out of whichever file is decoded and must
        land on the original's timeline.
        """
        with self._lock:
            cached = self._proxy_decisions.get(member.index)
            if cached is not None:
                return cached
            decision = self._decide_proxy(member)
            self._proxy_decisions[member.index] = decision
            return decision

    def _decide_proxy(self, member: TimelineMember) -> ProxyDecision:
        original = self._info(member.path)
        original_fps = str(original.video.avg_frame_rate) if original.video else None
        if not self._use_proxies:
            return ProxyDecision(member.name, False, "proxies disabled for this thumbnailer")
        hint = self._proxy_hints.get(member.path.linux)
        if hint is None:
            return ProxyDecision(member.name, False, "no .LRV sidecar recorded for this file")
        if not hint.is_file():
            return ProxyDecision(
                member.name, False, f"sidecar {hint.name} is not a readable file",
                proxy_path=hint.linux,
            )
        try:
            # Probed, never sniffed: ".LRV" is a valid MP4 with a misleading extension,
            # and something entirely unrelated could be sitting under that name.
            proxy_info = probe_many([hint])[0]
        except (ProbeError, OSError) as exc:
            return ProxyDecision(
                member.name, False, f"{hint.name} did not probe as media: {exc}",
                proxy_path=hint.linux,
            )
        video = proxy_info.video
        if video is None:
            return ProxyDecision(
                member.name, False, f"{hint.name} has no video stream",
                proxy_path=hint.linux, original_duration=member.duration, original_fps=original_fps,
            )
        proxy_duration = video.duration or proxy_info.duration or 0.0
        proxy_fps = str(video.avg_frame_rate)
        common = {
            "proxy_path": hint.linux,
            "proxy_duration": proxy_duration,
            "original_duration": member.duration,
            "proxy_fps": proxy_fps,
            "original_fps": original_fps,
            "proxy_dimensions": (video.width, video.height),
        }
        # One frame of slack: a proxy is a separate encode and its final frame may be
        # rounded differently.  More than that and the two files are not the same take.
        slack = max(member.frame_duration, 0.001) * 1.5
        if abs(proxy_duration - member.duration) > slack:
            return ProxyDecision(
                member.name, False,
                f"{hint.name} runs {proxy_duration:.3f}s against the original's "
                f"{member.duration:.3f}s - not the same recording, using the original",
                **common,
            )
        if original.video is not None and video.avg_frame_rate != original.video.avg_frame_rate:
            return ProxyDecision(
                member.name, False,
                f"{hint.name} is {proxy_fps} fps against the original's {original_fps} - "
                "its timestamps would not be the original's, using the original",
                **common,
            )
        return ProxyDecision(
            member.name, True,
            f"using {hint.name} ({video.width}x{video.height}) - same duration and frame rate",
            **common,
        )

    def source_for(self, member: TimelineMember) -> _Source:
        """The file a strip for ``member`` is decoded from."""
        with self._lock:
            cached = self._sources.get(member.index)
            if cached is not None:
                return cached
        decision = self.proxy_decision(member)
        path = member.path
        kind = "original"
        if decision.accepted and decision.proxy_path:
            path = WinPath.from_linux(decision.proxy_path)
            kind = "proxy"
        info = self._info(path)
        size, mtime_ns = self._identity(path)
        source = _Source(
            path=path,
            kind=kind,
            time_base=self._time_base(info, path),
            duration=(info.video.duration if info.video and info.video.duration else member.duration),
            size=size,
            mtime_ns=mtime_ns,
        )
        with self._lock:
            self._sources[member.index] = source
        return source

    def proxy_decisions(self) -> tuple[ProxyDecision, ...]:
        """Every proxy verdict reached so far, for the UI's "why is this slow?" panel."""
        return tuple(self.proxy_decision(m) for m in self.members)

    # -- cadence -----------------------------------------------------------------------

    def cadence_for(self, member: TimelineMember, *, near: float | None = None) -> tuple[float, tuple[str, ...]]:
        """Measure this member's keyframe cadence with ``keyframes.py``.

        The cadence is **derived, not assumed**.  It happens to be exactly 1.001 s on both
        cameras, which is why a keyframe-only strip lands at ~1 fps -- but a firmware
        change or an unusual capture mode would move it, and a strip that silently assumed
        1.001 s would then be labelled with times that do not exist.  Deviations become
        warnings on the strip.

        One windowed probe per member (~0.15-1.2 s, and cached on disk by
        ``keyframes.py``), not one per tile.
        """
        with self._lock:
            cached = self._cadence.get(member.index)
        if cached is not None:
            return cached

        source = self.source_for(member)
        probe_at = 0.0 if near is None else max(0.0, min(near, max(0.0, source.duration - _CADENCE_WINDOW)))
        warnings: list[str] = []
        cadence = GRID_SECONDS
        try:
            keys = self._index.keyframes_in(source.path, probe_at, _CADENCE_WINDOW)
        except KeyframeError as exc:
            warnings.append(f"{member.name}: could not measure the keyframe grid ({exc})")
            keys = ()
        gaps = [b - a for a, b in zip(keys, keys[1:]) if b > a]
        if len(gaps) >= 2:
            cadence = statistics.median(gaps)
            spread = max(gaps) - min(gaps)
            if abs(cadence - GRID_SECONDS) > _CADENCE_TOLERANCE:
                warnings.append(
                    f"{member.name}: keyframe cadence measures {cadence:.4f}s, not the "
                    f"{GRID_SECONDS:.3f}s grid this tool was calibrated against - the strip "
                    "is still correct, but it will be denser or sparser than usual"
                )
            if spread > _CADENCE_TOLERANCE:
                warnings.append(
                    f"{member.name}: keyframe spacing is uneven ({min(gaps):.4f}s to "
                    f"{max(gaps):.4f}s over {len(gaps) + 1} keyframes)"
                )
        elif keys:
            warnings.append(
                f"{member.name}: only {len(keys)} keyframe(s) in a {_CADENCE_WINDOW:.0f}s "
                "window; cadence could not be measured"
            )
        if source.kind == "proxy" and abs(cadence - GRID_SECONDS) > _CADENCE_TOLERANCE:
            warnings.append(
                f"{member.name}: the proxy's keyframe grid differs from the original's, so "
                "the strip is denser or sparser than a strip cut from the source"
            )
        for report in self._index.grid_problems():
            if report.file == source.path.name:
                warnings.append(str(report))

        result = (cadence, tuple(warnings))
        with self._lock:
            self._cadence[member.index] = result
        return result

    def grid_reports(self) -> tuple[GridReport, ...]:
        return self._index.grid_reports()

    # -- extraction --------------------------------------------------------------------

    def extract_argv(self, source: _Source, start: float, length: float, out_dir: WinPath, stats: WinPath) -> list[str]:
        r"""The canonical strip extraction command line.

        ::

            ffmpeg -hide_banner -loglevel error \
                   -discard:v nokey -discard:a all -discard:d all -skip_frame nokey \
                   -ss <start> -t <length> -i <src> -copyts \
                   -an -sn -dn -fps_mode passthrough \
                   -vf "scale=w=min(320,iw):h=-2,format=yuvj420p" -q:v 6 \
                   -stats_mux_pre <stats> -stats_mux_pre_fmt "{ptsi}" \
                   <out>\t_%04d.jpg

        Why each piece is there:

        ``-discard:v nokey``
            The lever that actually matters, and the one the invariants doc is missing.
            ``-skip_frame nokey`` only spares the *decoder*; the demuxer still pulls every
            packet off ``D:``, and a 60 s window of 4K HEVC is ~700 MB.  Measured 6.0 s ->
            1.4 s (HERO13) and 4.7 s -> 0.9 s (HERO8).  **Qualify the stream:** the
            unqualified ``-discard nokey`` measured 5-11 s on the same windows.
        ``-discard:a all -discard:d all``
            The audio, ``tmcd``, ``gpmd`` and ``fdsc`` packets are interleaved through the
            file and we want none of them.  Worth a further ~40% on the HERO8.
        ``-skip_frame nokey``
            Kept as well.  Redundant while ``-discard`` behaves, and free if it ever does
            not.
        ``-ss`` before ``-i``
            Input-side seek.  Seeks rather than streaming, and the accurate-seek default
            drops the keyframe *before* ``start``, so the window is exactly half-open
            ``[start, start+length)`` -- which is what makes fixed tiles join up with
            neither a gap nor a duplicate.  Verified against a tile boundary landing
            exactly on a keyframe.
        ``-copyts``
            Keeps source timestamps, so ``{ptsi}`` below is a position in the file rather
            than an offset from the seek point.
        ``format=yuvj420p``
            **Mandatory.**  Without it the mjpeg encoder rejects this full-range footage
            ("Non full-range YUV is non-standard") and the output file is empty.
        ``-stats_mux_pre``
            One line per written JPEG, holding ``{ptsi}``: the integer source pts of the
            frame in that image.  This is where the exact timestamps come from.  Nothing
            here multiplies an index by an assumed interval.
        """
        ff = binaries().ffmpeg
        return ff.argv(
            "-hide_banner",
            "-loglevel", "error",
            "-discard:v", "nokey",
            "-discard:a", "all",
            "-discard:d", "all",
            "-skip_frame", "nokey",
            "-ss", f"{max(start, 0.0):.6f}",
            "-t", f"{max(length, 0.001):.6f}",
            "-i", source.path.win,
            "-copyts",
            "-an", "-sn", "-dn",
            "-fps_mode", "passthrough",
            "-vf", self.spec.filtergraph(),
            "-q:v", str(int(self.spec.quality)),
            "-stats_mux_pre", stats.win,
            "-stats_mux_pre_fmt", _STATS_FMT,
            out_dir.win + "\\t_%04d.jpg",
        )

    def _render_tile(self, source: _Source, tile_start: float, tile_length: float) -> tuple[str, dict[str, Any]]:
        staging = self.cache.new_staging_dir()
        out_dir = WinPath.from_linux(staging)
        stats = WinPath.from_linux(os.path.join(staging, "pts.txt"))
        argv = self.extract_argv(source, tile_start, tile_length, out_dir, stats)
        try:
            proc = run(argv, timeout=_EXTRACT_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise ExtractionError(
                f"{source.path.name}: strip extraction timed out at "
                f"{tile_start:.3f}+{tile_length:.3f}"
            ) from exc
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise ExtractionError(f"{source.path.name}: cannot run ffmpeg: {exc}") from exc
        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()[:400]
            shutil.rmtree(staging, ignore_errors=True)
            raise ExtractionError(
                f"{source.path.name}: strip extraction exited {proc.returncode} at "
                f"{tile_start:.3f}+{tile_length:.3f}: {stderr}"
            )

        images = sorted(n for n in os.listdir(staging) if _JPEG_RE.match(n))
        stats_file = os.path.join(staging, "pts.txt")
        if not os.path.isfile(stats_file):
            # A zero exit code is not evidence that a named output was written -- see the
            # filter-argument trap in invariants doc section 19.  ``-stats_mux_pre`` takes
            # an ordinary argument rather than a filter option so backslashes are safe
            # here, but the file is still checked rather than assumed.
            shutil.rmtree(staging, ignore_errors=True)
            raise ExtractionError(
                f"{source.path.name}: ffmpeg exited 0 but wrote no timestamp file at "
                f"{tile_start:.3f}+{tile_length:.3f}. Without measured timestamps a strip "
                "would have to invent them; refusing."
            )
        stamps = _read_pts(stats_file)
        if len(images) != len(stamps):
            shutil.rmtree(staging, ignore_errors=True)
            raise ExtractionError(
                f"{source.path.name}: {len(images)} frame(s) written but {len(stamps)} "
                f"timestamp(s) reported at {tile_start:.3f}+{tile_length:.3f}. Refusing to "
                "pair them by position - a thumbnail with a guessed time is worse than none."
            )
        with contextlib.suppress(OSError):
            os.remove(os.path.join(staging, "pts.txt"))

        width, height = _jpeg_dimensions(staging, images)
        meta: dict[str, Any] = {
            "schema": 1,
            "version": THUMB_CACHE_VERSION,
            "source": source.path.win,
            "source_kind": source.kind,
            "size": source.size,
            "mtime_ns": source.mtime_ns,
            "tile_start": tile_start,
            "tile_length": tile_length,
            "time_base": str(source.time_base),
            "width": width,
            "height": height,
            "spec": self.spec.cache_fingerprint(),
            "created": time.time(),
            "frames": [{"file": name, "pts": pts} for name, pts in zip(images, stamps)],
        }
        return staging, meta

    def _tile(
        self,
        source: _Source,
        tile_start: float,
        tile_length: float,
        *,
        background: bool,
        cancel: threading.Event | None,
    ) -> tuple[_TileContent, bool]:
        """Return ``(tile, was_cached)``, rendering it if the cache misses."""
        key = self.cache.key(
            win_path=source.path.win,
            size=source.size,
            mtime_ns=source.mtime_ns,
            tile_start=tile_start,
            tile_length=tile_length,
            spec=self.spec,
        )
        hit = self.cache.load(key)
        if hit is not None:
            return hit, True

        gate = self._gate.background(cancel=cancel) if background else self._gate.foreground()
        with gate:
            # Re-check under the gate: another request may have rendered the same tile
            # while we queued.  Strips overlap heavily, so this is a common case.
            hit = self.cache.load(key)
            if hit is not None:
                return hit, True
            if cancel is not None and cancel.is_set():
                raise ThumbsError("strip extraction cancelled before it started")
            staging, meta = self._render_tile(source, tile_start, tile_length)
        self.cache.commit(key, staging, meta)
        loaded = self.cache.load(key)
        if loaded is None:  # pragma: no cover - would mean the commit vanished
            raise ExtractionError(f"{source.path.name}: rendered tile could not be read back")
        return loaded, False

    def _tile_bounds(self, local_start: float, local_end: float) -> list[float]:
        tile = float(self.spec.tile_seconds)
        if tile <= 0:
            raise ThumbsError("tile_seconds must be positive")
        first = math.floor((local_start + TOL) / tile) * tile
        out: list[float] = []
        cursor = max(first, 0.0)
        while cursor < local_end - TOL:
            out.append(cursor)
            cursor += tile
        if not out:
            out.append(max(first, 0.0))
        return out

    def _member_frames(
        self,
        member: TimelineMember,
        local_start: float,
        local_end: float,
        *,
        background: bool,
        cancel: threading.Event | None,
    ) -> tuple[list[Thumb], int, int]:
        source = self.source_for(member)
        tile = float(self.spec.tile_seconds)
        cached = 0
        rendered = 0
        seen: set[int] = set()
        frames: list[Thumb] = []
        for tile_start in self._tile_bounds(local_start, local_end):
            if cancel is not None and cancel.is_set():
                # Never return a half-built strip: a strip with frames silently missing
                # from one end is a strip the user would drag on and mis-cut against.
                raise ThumbsError("strip extraction cancelled")
            content, was_cached = self._tile(
                source, tile_start, tile, background=background, cancel=cancel
            )
            cached += int(was_cached)
            rendered += int(not was_cached)
            tb = float(content.time_base)
            for path, pts in zip(content.files, content.pts):
                if pts in seen:
                    continue
                local = pts * tb
                if local < local_start - TOL or local > local_end + TOL:
                    continue
                seen.add(pts)
                frames.append(
                    Thumb(
                        virtual_time=member.offset + local,
                        local_time=local,
                        member_index=member.index,
                        member_name=member.name,
                        path=path,
                        width=content.width,
                        height=content.height,
                        pts=pts,
                        time_base=str(content.time_base),
                        source=content.source_kind,
                    )
                )
        frames.sort(key=lambda f: f.pts)
        return frames, cached, rendered

    # -- public strip API --------------------------------------------------------------

    def strip(
        self,
        start: float,
        end: float,
        *,
        seam: float | None = None,
        background: bool = False,
        cancel: threading.Event | None = None,
    ) -> Strip:
        """Thumbnails covering the virtual span ``[start, end]``.

        The span is clamped to the timeline and split at member boundaries, so a strip
        that straddles a seam is assembled from one extraction per member and every frame
        still reports the true virtual time of the frame it holds.
        """
        requested_start = float(start)
        requested_end = float(end)
        if requested_end < requested_start:
            requested_start, requested_end = requested_end, requested_start
        clamped_start = min(max(requested_start, 0.0), self.duration)
        clamped_end = min(max(requested_end, 0.0), self.duration)
        clamped = (
            abs(clamped_start - requested_start) > TOL or abs(clamped_end - requested_end) > TOL
        )

        began = time.perf_counter()
        frames: list[Thumb] = []
        names: list[str] = []
        warnings: list[str] = []
        cadences: list[float] = []
        cached = rendered = 0

        degenerate = clamped_end - clamped_start <= TOL
        touched = (
            [self.locate(clamped_start)[0]]
            if degenerate
            else [
                m
                for m in self.members
                if m.offset < clamped_end - TOL and clamped_start < m.end - TOL
            ]
        )
        for member in touched:
            lo = max(clamped_start, member.offset)
            hi = min(clamped_end, member.end)
            names.append(member.name)
            local_start = max(0.0, lo - member.offset)
            local_end = min(member.duration, hi - member.offset)
            cadence, cadence_warnings = self.cadence_for(member, near=local_start)
            cadences.append(cadence)
            warnings.extend(cadence_warnings)
            decision = self.proxy_decision(member)
            if decision.proxy_path and not decision.accepted:
                warnings.append(f"{member.name}: {decision.reason}")
            member_frames, hit, miss = self._member_frames(
                member, local_start, local_end, background=background, cancel=cancel
            )
            frames.extend(member_frames)
            cached += hit
            rendered += miss

        frames.sort(key=lambda f: f.virtual_time)
        measured = [b.virtual_time - a.virtual_time for a, b in zip(frames, frames[1:])]
        # A seam-spanning strip has one gap that is not a keyframe interval (the join
        # between two files); the median is immune to it.
        cadence = (
            statistics.median(measured)
            if len(measured) >= 2
            else (cadences[0] if cadences else GRID_SECONDS)
        )
        if not frames:
            warnings.append(
                f"no keyframes found between {clamped_start:.3f}s and {clamped_end:.3f}s"
            )

        return Strip(
            start=clamped_start,
            end=clamped_end,
            frames=tuple(frames),
            seam=seam,
            members=tuple(names),
            cadence=cadence,
            requested_start=requested_start,
            requested_end=requested_end,
            clamped=clamped,
            warnings=tuple(dict.fromkeys(warnings)),
            tiles_cached=cached,
            tiles_rendered=rendered,
            elapsed=time.perf_counter() - began,
        )

    def seam_strip(
        self,
        seam: Seam | float | int,
        *,
        window: float | None = None,
        background: bool = False,
        cancel: threading.Event | None = None,
    ) -> Strip:
        """A strip of +/- ``window`` seconds around a seam.

        ``seam`` is a :class:`Seam`, a member index, or a virtual time.  A seam near the
        start or end of the timeline clamps, and the returned strip records both what was
        asked for and what was possible.
        """
        if isinstance(seam, Seam):
            at = seam.time
        elif isinstance(seam, int) and not isinstance(seam, bool):
            if not 0 <= seam < len(self.members):
                raise ThumbsError(f"no member {seam}; the timeline has {len(self.members)}")
            at = self.members[seam].offset
        else:
            at = float(seam)
        half = float(self.spec.window_seconds if window is None else window)
        if half <= 0:
            raise ThumbsError("window must be positive")
        return self.strip(at - half, at + half, seam=at, background=background, cancel=cancel)

    def strip_around(
        self,
        virtual_time: float,
        *,
        window: float | None = None,
        background: bool = False,
        cancel: threading.Event | None = None,
    ) -> Strip:
        """A strip centred on an arbitrary virtual time (the UI's scrub position)."""
        half = float(self.spec.window_seconds if window is None else window)
        return self.strip(
            virtual_time - half, virtual_time + half, background=background, cancel=cancel
        )

    # -- pre-warming -------------------------------------------------------------------

    def prewarm_seams(
        self,
        *,
        window: float | None = None,
        seams: Sequence[Seam] | None = None,
        on_progress: Callable[[PrewarmProgress], None] | None = None,
        start: bool = True,
    ) -> PrewarmTask:
        """Render every seam strip in the background.  Cancellable.

        Roughly one second per seam on this footage, so a 14-seam session is warm well
        before the user has finished reading the session list.  Foreground strip requests
        take priority at every tile boundary, so this never makes browsing feel slower.
        """
        task = PrewarmTask(
            self,
            seams if seams is not None else self.seams(),
            window=float(self.spec.window_seconds if window is None else window),
            on_progress=on_progress,
        )
        return task.start() if start else task

    # -- audio loudness (optional, off the default path) --------------------------------

    def loudness_argv(
        self,
        source_path: WinPath,
        start: float,
        length: float,
        *,
        samples_per_bucket: int = 24000,
    ) -> list[str]:
        r"""``astats`` over one window, reading the audio track only.

        ``-discard:v all`` (plus ``-discard:d all``) is what keeps this off the video
        packets.  It is still not free: measured 4.1 s for a 60 s window on a cold 4K
        HEVC file, because the audio packets are interleaved through ~700 MB and the
        drive has to travel it either way.  That is why this is optional and never on the
        strip path.

        ``asetnsamples`` re-blocks the audio into ``samples_per_bucket``-sample frames
        before ``astats``, so the trace arrives at the resolution the caller asked for
        instead of one line per 21 ms codec frame -- 120 lines for a 60 s window rather
        than 2813.  It does not make the call faster (the cost is I/O), it makes the
        output parseable.

        The trace is printed by ``ametadata`` at *info* level, one
        ``frame:N pts:… pts_time:…`` header per bucket followed by its level;
        ``-copyts`` makes those pts_times positions in the file rather than offsets from
        the seek point.
        """
        ff = binaries().ffmpeg
        return ff.argv(
            "-hide_banner",
            "-loglevel", "info",
            "-discard:v", "all",
            "-discard:d", "all",
            "-ss", f"{max(start, 0.0):.6f}",
            "-t", f"{max(length, 0.001):.6f}",
            "-i", source_path.win,
            "-copyts",
            "-vn", "-sn", "-dn",
            "-af",
            _loudness_filtergraph(samples_per_bucket),
            "-f", "null", "-",
        )

    def loudness(
        self,
        start: float,
        end: float,
        *,
        bucket: float = 0.5,
        min_quiet_seconds: float = 4.0,
        min_contrast_db: float = 8.0,
    ) -> LoudnessTrace:
        """An RMS trace over ``[start, end]``, with *proposed* quiet regions.

        In karting footage engine-off against engine-on is a 20-30 dB step, so a level
        trace picks out the dead time at a seam almost as well as watching it.  This is
        **optional and off the default strip path**, and it only ever *proposes*: the user
        chooses every cut region themselves.  Nothing here returns a decision.
        """
        began = time.perf_counter()
        lo = min(max(float(start), 0.0), self.duration)
        hi = min(max(float(end), 0.0), self.duration)
        if hi < lo:
            lo, hi = hi, lo
        points: list[LoudnessPoint] = []
        warnings: list[str] = []

        for member in self.members:
            member_lo = max(lo, member.offset)
            member_hi = min(hi, member.end)
            if member_hi <= member_lo + TOL:
                continue
            info = self._info(member.path)
            if info.audio is None:
                warnings.append(f"{member.name}: no audio track, skipped")
                continue
            local_start = member_lo - member.offset
            length = member_hi - member_lo
            rate = info.audio.sample_rate or 48000
            argv = self.loudness_argv(
                member.path,
                local_start,
                length,
                samples_per_bucket=max(int(rate * max(bucket, 0.01)), 1),
            )
            try:
                with self._gate.foreground():
                    proc = run(argv, timeout=_LOUDNESS_TIMEOUT)
            except (subprocess.TimeoutExpired, OSError) as exc:
                warnings.append(f"{member.name}: loudness probe failed ({exc})")
                continue
            if proc.returncode != 0:
                warnings.append(
                    f"{member.name}: loudness probe exited {proc.returncode}: "
                    f"{(proc.stderr or '').strip()[:200]}"
                )
                continue
            for local, level in _parse_astats(proc.stderr or ""):
                if local < local_start - TOL or local > local_start + length + TOL:
                    continue
                points.append(
                    LoudnessPoint(
                        virtual_time=member.offset + local,
                        local_time=local,
                        member_name=member.name,
                        rms_db=level,
                    )
                )

        points.sort(key=lambda p: p.virtual_time)
        binned = _bin_loudness(points, bucket)
        levels = [p.rms_db for p in binned]
        floor_db = min(levels) if levels else 0.0
        ceiling_db = max(levels) if levels else 0.0
        threshold = _split_threshold(levels, min_contrast_db)
        if threshold is None:
            suggestions: tuple[SuggestedRegion, ...] = ()
            threshold = floor_db
            if levels:
                warnings.append(
                    f"audio level is all of a piece across this window "
                    f"({floor_db:.1f} to {ceiling_db:.1f} dB, no gap of {min_contrast_db:.0f} dB "
                    "in the distribution); nothing stands out as engine-off, so no cut "
                    "regions are proposed"
                )
        else:
            suggestions = _quiet_regions(binned, threshold, min_quiet_seconds, bucket)

        return LoudnessTrace(
            start=lo,
            end=hi,
            points=tuple(binned),
            suggestions=suggestions,
            threshold_db=threshold,
            floor_db=floor_db,
            ceiling_db=ceiling_db,
            warnings=tuple(dict.fromkeys(warnings)),
            elapsed=time.perf_counter() - began,
        )

    # -- player hand-off ---------------------------------------------------------------

    def play(
        self,
        virtual_time: float,
        *,
        duration: float | None = None,
        width: int = 960,
        use_proxy: bool = False,
        extra_args: Sequence[str] = (),
    ) -> PlayerHandle:
        """Open ``ffplay.exe`` on the member covering ``virtual_time``, seeked to it.

        ``-ss`` is an input-side seek, so this is instant even on the slow drive: ffplay
        seeks to the keyframe at or before the request rather than decoding up to it.

        The window title names the member and **both** clocks -- the position inside that
        file and the position on the session timeline -- because those two numbers differ
        by the member's offset and confusing them is how a cut lands in the wrong place.
        """
        member, local = self.locate(virtual_time)
        source = self.source_for(member) if use_proxy else None
        path = source.path if source is not None and source.kind == "proxy" else member.path
        title = (
            f"{member.name}  |  local {_clock(local)}  |  virtual {_clock(member.offset + local)}"
        )
        argv = [
            _ffplay_path().linux,
            "-hide_banner",
            "-loglevel", "error",
            "-ss", f"{max(local, 0.0):.3f}",
            "-window_title", title,
            "-x", str(int(width)),
            "-seek_interval", "5",
        ]
        if duration is not None:
            argv += ["-t", f"{max(float(duration), 0.001):.3f}"]
        argv += list(extra_args)
        argv.append(path.win)
        try:
            process = popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as exc:
            raise ThumbsError(f"cannot launch ffplay: {exc}") from exc
        return PlayerHandle(
            process=process,
            argv=tuple(argv),
            member_name=member.name,
            local_time=local,
            virtual_time=member.offset + local,
            title=title,
        )

    # -- cache housekeeping ------------------------------------------------------------

    def cache_report(self) -> CacheReport:
        return self.cache.report()

    def prune_cache(
        self, *, max_bytes: int | None = None, max_age_seconds: float | None = None
    ) -> tuple[int, int]:
        return self.cache.prune(max_bytes=max_bytes, max_age_seconds=max_age_seconds)


# --------------------------------------------------------------------------------------
# module-level helpers
# --------------------------------------------------------------------------------------


_WIN_PATHISH_RE = re.compile(r"[\\]|[A-Za-z]:[/\\]|//wsl\.")


def _assert_pathless_filter(graph: str) -> None:
    r"""Refuse a filtergraph that looks like it has a file path interpolated into it.

    Invariants doc section 19: a Windows path inside a *filter* argument has every
    backslash eaten as a filtergraph escape and collapses to a relative filename in the
    process's working directory -- and ffmpeg **exits 0**.  ``-af
    "ametadata=…:file=\\wsl.localhost\Ubuntu-22.04\tmp\m.txt"`` writes
    ``wsl.localhostUbuntu-22.04tmpm.txt`` into the CWD with no error whatsoever.  A ``:``
    in a drive letter breaks the option parse on top of that.

    Nothing in this module needs a path in a filter -- the loudness trace is read off
    stderr rather than through ``ametadata``'s ``file=`` option, precisely to stay out of
    this class -- so any path-shaped text here is a bug, and it is worth catching at the
    point of construction rather than by noticing rubbish in the repo root later.

    The one legal backslash in our graphs is the ``\,`` that escapes the comma inside
    ``min()``, which is stripped before the check.
    """
    probe = graph.replace(r"\,", ",")
    if _WIN_PATHISH_RE.search(probe) or "file=" in probe:
        raise ThumbsError(
            "refusing to run a filtergraph that appears to contain a file path: "
            f"{graph!r}. Backslashes are eaten inside filter arguments and ffmpeg exits 0 "
            "(invariants doc section 19); read the data off stderr instead."
        )


def _read_pts(path: str) -> list[int]:
    """Parse the ``-stats_mux_pre`` file: one integer source pts per written frame."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return []
    out: list[int] = []
    for token in text.split():
        token = token.strip().rstrip(",")
        if not token:
            continue
        try:
            out.append(int(token))
        except ValueError:
            # 'N/A' shows up for a packet with no pts.  Refuse the whole tile rather than
            # letting one frame carry an invented time: the caller compares this count
            # against the JPEG count and re-renders.
            return []
    return out


def _jpeg_dimensions(directory: str, images: Sequence[str]) -> tuple[int, int]:
    """Read width/height straight out of the first JPEG's SOF marker.

    A whole ffprobe launch to learn the size of a file we just wrote would cost more than
    the extraction did.
    """
    if not images:
        return (0, 0)
    try:
        with open(os.path.join(directory, images[0]), "rb") as fh:
            data = fh.read(65536)
    except OSError:  # pragma: no cover - just written
        return (0, 0)
    pos = 2
    while pos + 9 < len(data):
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[pos + 5 : pos + 7], "big")
            width = int.from_bytes(data[pos + 7 : pos + 9], "big")
            return (width, height)
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if length < 2:
            break
        pos += 2 + length
    return (0, 0)


_ASTATS_FRAME_RE = re.compile(r"pts_time:(-?[\d.]+)")
_ASTATS_LEVEL_RE = re.compile(r"lavfi\.astats\.Overall\.RMS_level=(-?[\d.]+|-?inf)")


def _parse_astats(stderr: str) -> list[tuple[float, float]]:
    """Pair each ``ametadata`` header line with the RMS level printed under it."""
    out: list[tuple[float, float]] = []
    pending: float | None = None
    for line in stderr.splitlines():
        frame = _ASTATS_FRAME_RE.search(line)
        if frame is not None:
            try:
                pending = float(frame.group(1))
            except ValueError:  # pragma: no cover - defensive
                pending = None
            continue
        level = _ASTATS_LEVEL_RE.search(line)
        if level is not None and pending is not None:
            raw = level.group(1)
            # Digital silence reports -inf; clamp it so the trace stays plottable.
            value = -120.0 if raw.endswith("inf") else float(raw)
            out.append((pending, value))
            pending = None
    return out


def _bin_loudness(points: Sequence[LoudnessPoint], bucket: float) -> tuple[LoudnessPoint, ...]:
    """Average the ~21 ms astats frames into readable buckets."""
    if bucket <= 0 or not points:
        return tuple(points)
    out: list[LoudnessPoint] = []
    current: list[LoudnessPoint] = []
    edge = math.floor(points[0].virtual_time / bucket) * bucket + bucket
    for point in points:
        if point.virtual_time >= edge and current:
            out.append(_mean_point(current))
            current = []
            edge = math.floor(point.virtual_time / bucket) * bucket + bucket
        current.append(point)
    if current:
        out.append(_mean_point(current))
    return tuple(out)


def _mean_point(group: Sequence[LoudnessPoint]) -> LoudnessPoint:
    first = group[0]
    return LoudnessPoint(
        virtual_time=first.virtual_time,
        local_time=first.local_time,
        member_name=first.member_name,
        rms_db=sum(p.rms_db for p in group) / len(group),
    )


def _loudness_filtergraph(samples_per_bucket: int) -> str:
    """The ``astats`` graph.  Deliberately has **no** ``file=`` option (section 19).

    ``ametadata`` can write straight to a file, and that is exactly the trap: a Windows
    path in that option is silently mangled.  The trace is printed at *info* level instead
    and parsed off stderr by :func:`_parse_astats`.
    """
    graph = (
        f"asetnsamples=n={max(int(samples_per_bucket), 1)}:p=0,"
        "astats=metadata=1:reset=1,"
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level"
    )
    _assert_pathless_filter(graph)
    return graph


def _split_threshold(levels: Sequence[float], min_contrast_db: float) -> float | None:
    """Split the level distribution in two, or refuse to.

    Karting audio is bimodal when it matters: engine off sits 20-30 dB under engine on,
    with almost nothing in between.  So the honest test is not "how quiet is the quietest
    bucket" -- one dropout would pass that -- but "does this window's level distribution
    fall into two separated groups at all".  The widest gap between consecutive sorted
    levels is that split; if the widest gap is under ``min_contrast_db`` the window is one
    continuous body of sound and **nothing is proposed**.

    Measured: a real HERO13 seam window spans -32 to -16 dB with no gap wider than a few
    dB, and correctly yields no proposal, while a genuinely bimodal window splits cleanly.
    """
    if len(levels) < 4:
        return None
    ordered = sorted(levels)
    best_gap = 0.0
    best_at = None
    for low, high in zip(ordered, ordered[1:]):
        gap = high - low
        if gap > best_gap:
            best_gap = gap
            best_at = (low + high) / 2.0
    if best_at is None or best_gap < min_contrast_db:
        return None
    return best_at


def _quiet_regions(
    points: Sequence[LoudnessPoint], threshold: float, min_seconds: float, bucket: float
) -> tuple[SuggestedRegion, ...]:
    """Contiguous runs below ``threshold``.  A **proposal**, never a decision."""
    out: list[SuggestedRegion] = []
    run_points: list[LoudnessPoint] = []
    for point in points:
        if point.rms_db <= threshold:
            run_points.append(point)
            continue
        if run_points:
            region = _region(run_points, bucket, min_seconds)
            if region is not None:
                out.append(region)
            run_points = []
    if run_points:
        region = _region(run_points, bucket, min_seconds)
        if region is not None:
            out.append(region)
    return tuple(out)


def _region(group: Sequence[LoudnessPoint], bucket: float, min_seconds: float) -> SuggestedRegion | None:
    start = group[0].virtual_time
    end = group[-1].virtual_time + max(bucket, 0.0)
    if end - start < min_seconds:
        return None
    return SuggestedRegion(
        start=start,
        end=end,
        mean_db=sum(p.rms_db for p in group) / len(group),
        reason="engine appears to be off (sustained low audio level)",
    )


def _ffplay_path() -> WinPath:
    """Locate ``ffplay.exe`` beside the resolved ``ffmpeg.exe``.

    ``winexec.BinaryRegistry`` knows ffmpeg/ffprobe/yt-dlp only, and ``winexec`` is the
    only module allowed to build a Windows path -- so this derives the player's location
    from a :class:`WinPath` that ``winexec`` produced rather than assembling one here.
    """
    override = os.environ.get("O2K_FFPLAY")
    if override and override.strip():
        candidate = WinPath.of(override.strip())
        if candidate.is_file():
            return candidate
    beside = binaries().ffmpeg.path.parent / "ffplay.exe"
    if beside.is_file():
        return beside
    for directory in binaries().search_dirs:
        candidate = WinPath.from_linux(os.path.join(directory, "ffplay.exe"))
        if candidate.is_file():
            return candidate
    raise ThumbsError(
        "ffplay.exe not found beside ffmpeg.exe or in the configured binary directories "
        "(override with O2K_FFPLAY)"
    )


def proxies_from_sources(files: Iterable[Any]) -> dict[str, WinPath]:
    """Collect ``.LRV`` sidecars out of ``discover.SourceFile`` records.

    Card scans record one per clip; the imported ``D:`` library has none, because GoPro's
    importer drops them -- so in library mode this returns ``{}`` and every strip reads
    the original.
    """
    out: dict[str, WinPath] = {}
    for entry in files:
        proxy = getattr(entry, "proxy", None)
        path = getattr(entry, "path", None)
        if proxy is None or path is None:
            continue
        out[path.linux] = proxy
    return out


def thumbnailer_for_media(
    infos: Sequence[MediaInfo],
    *,
    proxies: Mapping[str, WinPath] | None = None,
    spec: ThumbSpec | None = None,
    cache: ThumbCache | None = None,
    index: KeyframeIndex | None = None,
    use_proxies: bool = True,
) -> Thumbnailer:
    """Build a :class:`Thumbnailer` from probed files, in render order.

    Offsets come from ``timeline.members_from_media`` -- the same function the render plan
    uses -- so a thumbnail's virtual time and a cut's virtual time are the same coordinate
    by construction.
    """
    members = members_from_media(infos)
    return Thumbnailer(
        members,
        infos=infos,
        proxies=proxies,
        spec=spec,
        cache=cache,
        index=index,
        use_proxies=use_proxies,
    )
