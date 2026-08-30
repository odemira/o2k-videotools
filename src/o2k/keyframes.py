"""Windowed keyframe probing.

A 4 GB HERO13 stint holds ~145 000 video packets.  Indexing one whole file to answer
"where is the keyframe nearest 402 s?" costs a full sequential read of the slowest device
in the machine.  So this module never indexes a file; it probes a **window**:

```
ffprobe -v error -select_streams v:0 -show_entries packet=pts_time,flags \
        -read_intervals "397%+10" -of json <win path>
```

~0.36 s on real footage (invariants doc section 8), independent of file size, because
``-read_intervals`` seeks rather than streaming.

Two operations are exported, and they are **not** symmetric:

* :meth:`KeyframeIndex.snap_up` -- for an ``inpoint``.  A raw ``inpoint`` seeks *backward*
  to the preceding keyframe and then rebases as ``pts - inpoint``, so the first packet
  lands at a negative timestamp (asking 5.0 on this footage gives ``-0.996``).  Snapping
  up onto a probed keyframe is what makes the first packet land at exactly ``0.000``.
  Overshooting into the action by at most one GOP is also the *right* direction here: the
  user is deleting dead time, so a fifth of a second of extra track beats a second of pit
  lane.  See invariants doc section 3.
* :meth:`KeyframeIndex.snap_down` / :meth:`frame_align` -- for an ``outpoint``.  The
  demuxer drops packets with ``pts >= outpoint`` and ``has_b_frames == 0`` on both
  cameras, so a mid-GOP truncation decodes cleanly and no keyframe snapping is wanted.
  Only frame alignment is, so that ``outpoint - inpoint`` is a whole number of frames.

The library's grid is measured at exactly ``n * 1.001 s``.  That is **checked, not
assumed** -- a firmware update or an unusual capture mode could change it, and a tool that
silently assumed the grid would then snap to imaginary keyframes.  Deviations are logged
loudly and surfaced through :meth:`grid_reports` for preflight to show.

Resolved keyframes are cached on disk keyed by ``(win_path, size, mtime_ns)``, so
adjusting a cut and re-rendering never re-probes.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from .probecache import ProbeCache, cache_dir, key_for
from .winexec import WinPath, binaries, run

__all__ = [
    "GRID_SECONDS",
    "KEYFRAME_CACHE_VERSION",
    "GridReport",
    "KeyframeError",
    "KeyframeIndex",
    "Snap",
    "default_index",
    "frame_align",
    "reset_default_index",
]

log = logging.getLogger("o2k.keyframes")

#: Bump when the probe command line changes; it partitions the on-disk cache.
KEYFRAME_CACHE_VERSION = 1

#: The measured GoPro keyframe interval on both cameras: 60 frames at 60000/1001.
#: Used **only** as a sanity check and as a window-sizing hint -- never to compute a
#: keyframe position.  Every position returned by this module was probed.
GRID_SECONDS = 1.001

#: How far a probed keyframe may sit from an exact ``n * GRID_SECONDS`` multiple before
#: the grid is reported as broken.  One frame at 60000/1001 is 0.016683 s.
_GRID_TOLERANCE = 0.002

#: A requested time this close to a probed keyframe is treated as already *being* that
#: keyframe.  Slightly over a millisecond, matching the project file's own resolution:
#: offsets recomputed from ms-rounded durations must not read as "off the grid".
EXACT_TOLERANCE = 0.0015

#: First window span.  Wide enough for ~10 GOPs, cheap enough to be unnoticeable.
DEFAULT_WINDOW = 12.0

#: Windows grow by this factor when the first one holds no usable keyframe.
_WIDEN_FACTOR = 4.0

#: Refuse to keep widening past this; a file with no keyframe in 8 minutes is broken,
#: not merely unusual.
MAX_WINDOW = 480.0

_PROBE_TIMEOUT = 180.0

#: Probing starts slightly before the requested time so that a keyframe sitting exactly
#: on it is inside the interval rather than one float ulp outside it.
_BACKOFF = 0.05


class KeyframeError(RuntimeError):
    """A keyframe probe failed, or produced output we cannot use."""


# --------------------------------------------------------------------------------------
# value types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Snap:
    """One resolved boundary, carrying enough to explain itself to the user.

    Nothing in this pipeline adjusts a timestamp silently: every applied snap becomes a
    line the UI can show, e.g. ``asked 402.000 -> cutting at 402.402 (+0.402s)``.
    """

    requested: float
    resolved: float
    kind: str
    """``"keyframe"`` (snapped onto a probed keyframe) | ``"frame"`` (frame-aligned) |
    ``"start"`` / ``"end"`` (a file boundary, no adjustment possible or needed)."""
    file: str = ""
    """Source file name, for the message."""

    @property
    def delta(self) -> float:
        return self.resolved - self.requested

    @property
    def moved(self) -> bool:
        return abs(self.delta) > EXACT_TOLERANCE

    def describe(self) -> str:
        if not self.moved:
            return f"{self.file}: {self.requested:.3f} is already on a {self.kind}"
        return (
            f"{self.file}: asked {self.requested:.3f} -> cutting at {self.resolved:.3f} "
            f"({self.delta:+.3f}s, snapped to {self.kind})"
        )

    def __str__(self) -> str:  # pragma: no cover - display only
        return self.describe()


@dataclass(frozen=True, slots=True)
class GridReport:
    """Whether one file's probed keyframes sit on the expected ``n * 1.001 s`` grid."""

    file: str
    ok: bool
    sampled: int
    """How many keyframes the verdict is based on."""
    worst_deviation: float
    """Largest distance from an exact grid multiple, in seconds."""
    message: str = ""

    def __str__(self) -> str:  # pragma: no cover - display only
        return self.message or f"{self.file}: grid ok ({self.sampled} keyframes sampled)"


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


def frame_align(value: float, frame_duration: float, *, origin: float = 0.0) -> float:
    """Round ``value`` to the nearest whole frame boundary measured from ``origin``.

    Used for ``outpoint``: with ``has_b_frames == 0`` the out edge needs no keyframe, but
    ``outpoint - inpoint`` must be a whole number of frames or the segment lengths stop
    summing to the planned duration.
    """
    if frame_duration <= 0:
        return value
    frames = round((value - origin) / frame_duration)
    return origin + frames * frame_duration


def _merge(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Coalesce covered ranges so coverage tests stay O(log n)-ish and the cache small."""
    ordered = sorted((a, b) for a, b in intervals if b > a)
    out: list[tuple[float, float]] = []
    for start, end in ordered:
        if out and start <= out[-1][1] + 1e-6:
            if end > out[-1][1]:
                out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


def _covers(intervals: Sequence[tuple[float, float]], start: float, end: float) -> bool:
    if end < start:
        start, end = end, start
    for a, b in intervals:
        if a <= start + 1e-6 and b + 1e-6 >= end:
            return True
    return False


@dataclass(frozen=True, slots=True)
class _Window:
    """What one ``-read_intervals`` call actually returned."""

    keys: tuple[float, ...]
    first: float
    last: float
    count: int
    eof: bool
    """The read stopped short of the requested span: there is nothing beyond ``last``."""


@dataclass(slots=True)
class _FileIndex:
    """Everything known about one file's keyframes so far, plus what has been looked at.

    ``covered`` is why this is not just a set of times: "no keyframe after 402" and "have
    not looked after 402" are different answers, and conflating them silently truncates a
    render.

    ``eof_from`` is the position past which a probe found nothing at all -- the only
    honest way to answer "there is no keyframe left in this file".
    """

    keys: list[float]
    covered: list[tuple[float, float]]
    grid: GridReport | None = None
    dirty: bool = False
    eof_from: float | None = None

    def add(self, keys: Sequence[float], window: tuple[float, float]) -> None:
        merged = set(self.keys)
        before = len(merged)
        merged.update(keys)
        self.keys = sorted(merged)
        self.covered = _merge([*self.covered, window])
        self.dirty = True
        if len(merged) != before:
            log.debug("keyframes: +%d new (%d total)", len(merged) - before, len(merged))

    def first_at_or_after(self, when: float) -> float | None:
        for k in self.keys:
            if k >= when:
                return k
        return None

    def last_at_or_before(self, when: float) -> float | None:
        found: float | None = None
        for k in self.keys:
            if k <= when:
                found = k
            else:
                break
        return found

    def note_eof(self, position: float) -> None:
        if self.eof_from is None or position < self.eof_from:
            self.eof_from = position
            self.dirty = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "eof_from": self.eof_from,
            "keys": [round(k, 6) for k in self.keys],
            "covered": [[round(a, 6), round(b, 6)] for a, b in self.covered],
            "grid": None
            if self.grid is None
            else {
                "ok": self.grid.ok,
                "sampled": self.grid.sampled,
                "worst": self.grid.worst_deviation,
                "message": self.grid.message,
            },
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any], name: str) -> _FileIndex:
        keys = sorted(float(k) for k in payload.get("keys", []))
        covered = _merge((float(a), float(b)) for a, b in payload.get("covered", []))
        raw_eof = payload.get("eof_from")
        eof_from = float(raw_eof) if isinstance(raw_eof, (int, float)) else None
        raw_grid = payload.get("grid")
        grid = None
        if isinstance(raw_grid, dict):
            grid = GridReport(
                file=name,
                ok=bool(raw_grid.get("ok", True)),
                sampled=int(raw_grid.get("sampled", 0)),
                worst_deviation=float(raw_grid.get("worst", 0.0)),
                message=str(raw_grid.get("message", "")),
            )
        return cls(keys=keys, covered=covered, grid=grid, eof_from=eof_from)


# --------------------------------------------------------------------------------------
# the index
# --------------------------------------------------------------------------------------


class KeyframeIndex:
    """Windowed, cached keyframe lookups.  Thread-safe.

    One instance per process is normal (:func:`default_index`); construct your own with a
    disabled cache in tests that want cold probes.
    """

    def __init__(
        self,
        *,
        cache: ProbeCache | None = None,
        window: float = DEFAULT_WINDOW,
        max_window: float = MAX_WINDOW,
        timeout: float = _PROBE_TIMEOUT,
    ) -> None:
        self._cache = cache
        self._window = float(window)
        self._max_window = float(max_window)
        self._timeout = float(timeout)
        self._lock = threading.RLock()
        self._files: dict[str, _FileIndex] = {}
        self._paths: dict[str, WinPath] = {}
        self.probe_count = 0
        """Windows actually probed.  Tests assert on this; so does the cost report."""

    # -- probing -----------------------------------------------------------------------

    @staticmethod
    def argv(win_path: str, start: float, span: float) -> list[str]:
        """The canonical windowed keyframe probe.  ``-of json`` only (invariants #7)."""
        return binaries().ffprobe.argv(
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time,flags",
            "-read_intervals",
            f"{max(start, 0.0):.6f}%+{max(span, 0.001):.6f}",
            "-of",
            "json",
            win_path,
        )

    def _read_window(self, path: WinPath, start: float, span: float) -> _Window:
        argv = self.argv(path.win, start, span)
        try:
            proc = run(argv, timeout=self._timeout)
        except subprocess.TimeoutExpired as exc:
            raise KeyframeError(
                f"{path.name}: keyframe probe timed out after {self._timeout}s "
                f"at {start:.3f}+{span:.3f}"
            ) from exc
        except OSError as exc:
            raise KeyframeError(f"{path.name}: cannot run ffprobe: {exc}") from exc
        if proc.returncode != 0:
            raise KeyframeError(
                f"{path.name}: keyframe probe exited {proc.returncode}: "
                f"{(proc.stderr or '').strip()[:400]}"
            )
        try:
            document = json.loads(proc.stdout or "{}")
        except ValueError as exc:
            raise KeyframeError(f"{path.name}: unparseable keyframe JSON: {exc}") from exc
        packets = document.get("packets")
        if not isinstance(packets, list):
            return []
        keys: list[float] = []
        times: list[float] = []
        for packet in packets:
            if not isinstance(packet, dict):
                continue
            raw = packet.get("pts_time")
            if raw is None or str(raw).strip() in ("", "N/A"):
                continue
            try:
                when = float(raw)
            except ValueError:
                continue
            times.append(when)
            if "K" in str(packet.get("flags") or ""):
                keys.append(when)
        self.probe_count += 1
        if not times:
            # Nothing at all: the request is past the end of the stream.
            return _Window(keys=(), first=start, last=start, count=0, eof=True)
        first, last = min(times), max(times)
        # MEASURED: `START%+DURATION` counts DURATION from the position ffprobe actually
        # seeks to -- the keyframe at or before START -- not from START.  So a window
        # ends up to one GOP earlier than a naive reading suggests, and coverage must be
        # recorded as [first packet, last packet], never as [START, START+DURATION].
        # Getting this wrong makes "no keyframe after t" indistinguishable from "never
        # looked past t", which silently truncates a cut.
        covered_span = last - first
        eof = covered_span < span * 0.9 - 0.05
        return _Window(
            keys=tuple(sorted(keys)), first=first, last=last, count=len(times), eof=eof
        )

    # -- cache -------------------------------------------------------------------------

    def _index_for(self, path: WinPath) -> _FileIndex:
        entry = self._files.get(path.win)
        if entry is not None:
            return entry
        payload: dict[str, Any] | None = None
        cache = self._cache
        if cache is not None and cache.enabled:
            try:
                payload = cache.get(key_for(path.win, path.linux))
            except OSError:
                payload = None
        entry = (
            _FileIndex.from_payload(payload, path.name)
            if isinstance(payload, dict) and payload.get("schema") == 1
            else _FileIndex(keys=[], covered=[])
        )
        self._files[path.win] = entry
        self._paths[path.win] = path
        return entry

    def flush(self) -> None:
        """Persist everything learned this session.  Cheap; safe to call often."""
        cache = self._cache
        if cache is None or not cache.writable:
            return
        with self._lock:
            items = []
            for win_path, entry in self._files.items():
                if not entry.dirty:
                    continue
                known = self._paths.get(win_path)
                if known is None:  # pragma: no cover - defensive
                    continue
                try:
                    key = key_for(win_path, known.linux)
                except OSError:
                    continue
                items.append((key, entry.to_payload()))
                entry.dirty = False
            if items:
                cache.put_many(items)
                cache.flush()

    # -- grid sanity -------------------------------------------------------------------

    def _check_grid(self, path: WinPath, entry: _FileIndex) -> None:
        """Verify probed keyframes against the measured ``n * 1.001 s`` grid.

        This is a *check*, never an assumption.  Positions always come from the probe;
        this only decides whether to shout that the footage no longer looks like the
        footage this tool was measured against.
        """
        keys = entry.keys
        if len(keys) < 3:
            return
        worst = 0.0
        offenders: list[str] = []
        for previous, current in zip(keys, keys[1:], strict=False):
            gap = current - previous
            if gap <= 0:
                continue
            multiple = gap / GRID_SECONDS
            deviation = abs(multiple - round(multiple)) * GRID_SECONDS
            if deviation > worst:
                worst = deviation
            if deviation > _GRID_TOLERANCE and len(offenders) < 4:
                offenders.append(f"{previous:.3f}->{current:.3f} ({gap:.4f}s)")
        ok = not offenders
        message = ""
        if not ok:
            message = (
                f"{path.name}: keyframes are NOT on the expected {GRID_SECONDS}s grid "
                f"(worst deviation {worst * 1000:.1f} ms) at {', '.join(offenders)}. "
                "Snapping still uses probed positions and remains correct, but cut "
                "granularity will differ from the rest of the library -- check the "
                "camera firmware or capture mode for this file."
            )
        previous_report = entry.grid
        entry.grid = GridReport(
            file=path.name,
            ok=ok,
            sampled=len(keys),
            worst_deviation=worst,
            message=message,
        )
        entry.dirty = True
        if not ok and (previous_report is None or previous_report.ok):
            log.warning("%s", message)

    def grid_reports(self) -> tuple[GridReport, ...]:
        """Grid verdicts for every file touched so far.  Preflight surfaces these."""
        with self._lock:
            return tuple(e.grid for e in self._files.values() if e.grid is not None)

    def grid_problems(self) -> tuple[GridReport, ...]:
        return tuple(r for r in self.grid_reports() if not r.ok)

    # -- public lookups ----------------------------------------------------------------

    def _ingest(
        self, entry: _FileIndex, path: WinPath, window: _Window, requested_from: float
    ) -> None:
        low = min(window.first, requested_from)
        entry.add(window.keys, (low, window.last))
        if window.eof:
            entry.note_eof(window.last)
        self._check_grid(path, entry)

    def keyframes_in(
        self, path: WinPath, start: float, span: float, *, force: bool = False
    ) -> tuple[float, ...]:
        """Probed keyframe positions in ``[start, start + span]``.

        Probes forward until the requested end is genuinely covered or the file runs out
        -- one call is not enough, because a window's span is counted from the keyframe
        ffprobe seeks to, so it can stop short of ``start + span``.
        """
        with self._lock:
            entry = self._index_for(path)
            end = start + span
            if force:
                entry.covered = [c for c in entry.covered if c[1] < start or c[0] > end]
            cursor = max(0.0, start - _BACKOFF)
            guard = 0
            while not _covers(entry.covered, cursor, end):
                if entry.eof_from is not None and cursor >= entry.eof_from - 1e-6:
                    break
                guard += 1
                if guard > 64:  # pragma: no cover - defensive
                    raise KeyframeError(
                        f"{path.name}: keyframe window {start:.3f}+{span:.3f} would not "
                        "converge"
                    )
                window = self._read_window(path, cursor, max(span + _BACKOFF, self._window))
                self._ingest(entry, path, window, cursor)
                if window.eof or window.last <= cursor + 1e-6:
                    break
                cursor = window.last
            return tuple(k for k in entry.keys if start - 1e-6 <= k <= end + 1e-6)

    def snap_up(
        self,
        path: WinPath,
        when: float,
        *,
        duration: float | None = None,
        name: str | None = None,
    ) -> Snap | None:
        """Smallest probed keyframe at or after ``when``.  ``None`` if there is none.

        Scanning forward rather than assuming a grid is deliberate: a GoPro chapter break,
        a dropped frame or a mode change can leave a gap far larger than one GOP, and
        inventing a keyframe position is what puts negative timestamps in the output.
        """
        label = name or path.name
        if when <= EXACT_TOLERANCE:
            # pts 0 is always a keyframe, and a whole-file concat entry needs no inpoint.
            return Snap(requested=when, resolved=0.0, kind="start", file=label)

        with self._lock:
            entry = self._index_for(path)
            found = self._cached_up(entry, when)
            if found is not None:
                return Snap(requested=when, resolved=found, kind="keyframe", file=label)
            threshold = when - EXACT_TOLERANCE
            if entry.eof_from is not None and _covers(entry.covered, threshold, entry.eof_from):
                # Everything from here to where the stream ends has been looked at and
                # holds no keyframe.  A genuine "none", not an unprobed gap.
                return None

            cursor = max(0.0, threshold)
            span = self._window
            scanned = 0.0
            while True:
                window = self._read_window(path, cursor, span)
                self._ingest(entry, path, window, cursor)
                found = self._cached_up(entry, when)
                if found is not None:
                    return Snap(requested=when, resolved=found, kind="keyframe", file=label)
                if window.eof:
                    return None  # walked to the end of the stream with nothing
                if duration is not None and window.last >= duration - 1e-6:
                    return None

                advanced = window.last - cursor
                if advanced <= 1e-6:
                    # No forward progress.  This is NOT necessarily the end of the stream:
                    # per invariant #15, `-read_intervals START%+DURATION` measures
                    # DURATION from the keyframe ffprobe seeks BACK to, so a window whose
                    # seek-back exceeds its span can end at or before `cursor`.  `eof` here
                    # is inferred from short coverage (see `_read_window`), which a
                    # seek-back looks exactly like -- so it cannot be trusted to tell the
                    # two apart.  Widen and re-read the same cursor rather than concluding
                    # "no keyframe", which is the silent mis-cut #15 warns about.
                    if span < self._max_window:
                        span = min(span * _WIDEN_FACTOR, self._max_window)
                        continue
                    # Widened to the maximum and still nothing moved: we have probed as
                    # far forward as this tool ever will and found no keyframe at or after
                    # `when`.  Return None rather than raising -- `timeline.py` turns it
                    # into a loud `no_keyframe` note and elides the segment, which conveys
                    # the same refusal without aborting the whole plan.  Either way, no
                    # cut position is ever invented.
                    return None

                scanned += advanced
                cursor = window.last
                if scanned >= self._max_window:
                    raise KeyframeError(
                        f"{label}: no keyframe at or after {when:.3f}s within "
                        f"{self._max_window:.0f}s of probing. The file's keyframe "
                        "structure is not what this tool was measured against; refusing "
                        "to guess a cut position."
                    )
                span = min(span * _WIDEN_FACTOR, self._max_window)

    @staticmethod
    def _cached_up(entry: _FileIndex, when: float) -> float | None:
        threshold = when - EXACT_TOLERANCE
        candidate = entry.first_at_or_after(threshold)
        if candidate is None:
            return None
        # Only trust it if the ground between the request and the candidate was actually
        # looked at; otherwise an earlier keyframe may be hiding in an unprobed gap.
        if not _covers(entry.covered, threshold, candidate):
            return None
        return candidate

    def snap_down(
        self, path: WinPath, when: float, *, name: str | None = None
    ) -> Snap | None:
        """Largest probed keyframe at or before ``when``.

        Not used for ``outpoint`` -- that is frame-accurate and wants no keyframe (see the
        module docstring).  This is for the UI's "jump to the previous keyframe"
        affordance and for choosing a restartable position.
        """
        label = name or path.name
        if when <= EXACT_TOLERANCE:
            return Snap(requested=when, resolved=0.0, kind="start", file=label)
        with self._lock:
            entry = self._index_for(path)
            reach = self._window
            while True:
                probe_from = max(0.0, when - reach)
                if not _covers(entry.covered, probe_from, when):
                    cursor = probe_from
                    while not _covers(entry.covered, probe_from, when):
                        window = self._read_window(path, cursor, (when - cursor) + _BACKOFF)
                        self._ingest(entry, path, window, cursor)
                        if window.eof or window.last <= cursor + 1e-6:
                            break
                        cursor = window.last
                found = entry.last_at_or_before(when + EXACT_TOLERANCE)
                if found is not None:
                    return Snap(requested=when, resolved=found, kind="keyframe", file=label)
                if probe_from <= 0.0:
                    return Snap(requested=when, resolved=0.0, kind="start", file=label)
                if reach >= self._max_window:
                    raise KeyframeError(
                        f"{label}: no keyframe at or before {when:.3f}s within "
                        f"{self._max_window:.0f}s."
                    )
                reach = min(reach * _WIDEN_FACTOR, self._max_window)

    def known_keyframe(self, path: WinPath, when: float, *, tol: float = EXACT_TOLERANCE) -> bool:
        """Is ``when`` a keyframe this index has actually **probed**?  Never probes.

        ``preflight.py`` uses this to hard-block an ``inpoint`` that was computed rather
        than measured -- the one mistake that puts negative timestamps in the output.
        """
        with self._lock:
            entry = self._files.get(path.win)
            if entry is None:
                return False
            return any(abs(k - when) <= tol for k in entry.keys)

    def warm(self, path: WinPath, positions: Sequence[float]) -> None:
        """Pre-probe the windows around ``positions``.  Purely an optimisation."""
        for position in positions:
            try:
                self.keyframes_in(path, max(0.0, position - _BACKOFF), self._window)
            except KeyframeError as exc:  # pragma: no cover - warming is best-effort
                log.debug("warm failed for %s at %.3f: %s", path.name, position, exc)


# --------------------------------------------------------------------------------------
# process-wide instance
# --------------------------------------------------------------------------------------

_default: KeyframeIndex | None = None
_default_lock = threading.Lock()


def keyframe_cache_path() -> str:
    """``<cache_dir>/keyframes.sqlite`` -- deliberately its own file.

    Not the shared probe cache: :func:`o2k.probecache.default_cache` is a singleton keyed
    by ``probe_version``, so borrowing it under a second version would tear the ffprobe
    cache down and rebuild it on every alternating call.
    """
    return os.path.join(cache_dir(), "keyframes.sqlite")


def default_index() -> KeyframeIndex:
    """Process-wide :class:`KeyframeIndex`, backed by its own on-disk cache."""
    global _default
    if _default is None:
        with _default_lock:
            if _default is None:
                cache = ProbeCache(
                    path=keyframe_cache_path(), probe_version=KEYFRAME_CACHE_VERSION
                )
                _default = KeyframeIndex(cache=cache)
    return _default


def reset_default_index() -> None:
    """Drop the singleton (flushing it first).  For tests."""
    global _default
    with _default_lock:
        if _default is not None:
            try:
                _default.flush()
            except Exception:  # pragma: no cover - teardown must not raise
                log.debug("keyframe flush failed during reset", exc_info=True)
            if _default._cache is not None:
                _default._cache.close()
        _default = None
