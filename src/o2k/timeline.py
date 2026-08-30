"""Virtual timeline algebra: user cut regions -> per-member render segments.

The **virtual timeline** is the concatenation of every member of a session, in render
order.  The user draws cut regions against that timeline (``project.py`` stores them
unsnapped, exactly as drawn); this module maps the surviving regions onto concrete
``(file, inpoint, outpoint)`` triples that ``concat.py`` can write out.

This module is **pure algebra**.  It calls no binary and touches no disk: keyframe
resolution arrives as an injected callable.  That is deliberate -- this is the part where
a sign error silently truncates a stint, so it has to be testable without media.

The rules it implements (``docs/ffmpeg-invariants.md`` section 3):

* ``inpoint`` snaps **up** to a probed keyframe.  A raw timestamp seeks backward and the
  output starts at a negative pts.
* ``outpoint`` is frame-accurate and needs no keyframe (``has_b_frames == 0``); it is only
  aligned so that ``outpoint - inpoint`` is a whole number of frames.
* Every applied snap is reported.  Nothing is adjusted silently.

Four shapes all have to work, and each falls out of the same loop rather than being
special-cased:

===========================================  ==========================================
a cut spanning a member boundary             two members each keep a partial segment
a cut interior to one member                 that member is emitted **twice**
a cut swallowing a member whole              the member never appears
a kept region shorter than one frame         elided, with a note
===========================================  ==========================================
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction

from .keyframes import Snap, frame_align
from .probe import MediaInfo
from .winexec import WinPath

__all__ = [
    "PlanNote",
    "Region",
    "RenderPlan",
    "Segment",
    "SnapFn",
    "TimelineError",
    "TimelineMember",
    "build_plan",
    "members_from_media",
]

log = logging.getLogger("o2k.timeline")

#: Times closer together than this are the same instant.  Matches ``project.py``'s
#: millisecond file resolution, so an offset recomputed from ms-rounded durations never
#: reads as a real difference.
TOL = 0.0011


class TimelineError(RuntimeError):
    """The timeline itself is unusable -- no members, a non-positive duration, …"""


# --------------------------------------------------------------------------------------
# inputs
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TimelineMember:
    """One source file's place in the virtual timeline.

    ``offset`` is where this file starts in timeline coordinates; every other time in this
    module that is called *local* is relative to the file's own start.
    """

    path: WinPath
    duration: float
    offset: float
    frame_duration: float
    """Seconds per frame, from the probed ``avg_frame_rate`` (``1001/60000``)."""
    size: int | None = None
    index: int = 0

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def end(self) -> float:
        return self.offset + self.duration

    @property
    def frames(self) -> int:
        if self.frame_duration <= 0:
            return 0
        return round(self.duration / self.frame_duration)

    def local(self, when: float) -> float:
        return when - self.offset

    def overlaps(self, start: float, end: float) -> bool:
        return self.offset < end - TOL and start < self.end - TOL


def members_from_media(
    infos: Sequence[MediaInfo], *, default_fps: Fraction | float = Fraction(60000, 1001)
) -> tuple[TimelineMember, ...]:
    """Lay probed files end to end, in the order given.

    Order comes from the caller (``grouping.py`` orders by ``(date, camera, clip,
    chapter)``); **never** from ``creation_time``, which is broken on the HERO8.

    Duration comes from the *video* stream when available: the container duration is
    skewed by AAC priming and by ``-avoid_negative_ts``, and the concat demuxer advances
    its timeline by the video track.
    """
    out: list[TimelineMember] = []
    offset = 0.0
    for index, info in enumerate(infos):
        video = info.video
        duration = None
        if video is not None and video.duration:
            duration = float(video.duration)
        elif info.duration:
            duration = float(info.duration)
        if not duration or duration <= 0:
            raise TimelineError(f"{info.path.name}: no usable duration in the probe")
        rate = video.avg_frame_rate if video is not None and video.avg_frame_rate else None
        if not rate:
            rate = Fraction(default_fps).limit_denominator(1000000)
        frame_duration = 1.0 / float(rate)
        out.append(
            TimelineMember(
                path=info.path,
                duration=duration,
                offset=offset,
                frame_duration=frame_duration,
                size=info.size,
                index=index,
            )
        )
        offset += duration
    return tuple(out)


# --------------------------------------------------------------------------------------
# outputs
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Segment:
    """One ``file`` entry in the concat script, with its optional directives.

    ``inpoint``/``outpoint`` are ``None`` when the corresponding edge is the file's own
    edge.  Omitting them is not just tidier: an ``inpoint 0`` is a redundant seek, and an
    ``outpoint`` at exactly the file duration risks dropping the final frame to a rounding
    difference between the container duration and the video track's.
    """

    member: TimelineMember
    inpoint: float | None
    outpoint: float | None
    region: int
    """Index of the kept region this segment belongs to."""
    in_snap: Snap | None = None
    out_snap: Snap | None = None

    @property
    def path(self) -> WinPath:
        return self.member.path

    @property
    def name(self) -> str:
        return self.member.path.name

    @property
    def start(self) -> float:
        return 0.0 if self.inpoint is None else self.inpoint

    @property
    def end(self) -> float:
        return self.member.duration if self.outpoint is None else self.outpoint

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def whole_file(self) -> bool:
        return self.inpoint is None and self.outpoint is None

    @property
    def frames(self) -> int:
        fd = self.member.frame_duration
        return round(self.duration / fd) if fd > 0 else 0

    @property
    def bytes_estimate(self) -> int:
        """Proportional share of the source file.  An estimate, and labelled as one.

        Bitrate varies within a stint, so this is right to a few percent -- fine for a
        free-space check with a 2 GiB floor on top, and fine for an ETA driven by
        ``total_size``.  It is never used to decide correctness.
        """
        size = self.member.size
        if not size or self.member.duration <= 0:
            return 0
        return int(size * (self.duration / self.member.duration))

    def describe(self) -> str:
        span = "whole file"
        if not self.whole_file:
            span = f"{self.start:.3f} -> {self.end:.3f}"
        return f"{self.name} [{span}] {self.duration:.3f}s ({self.frames} frames)"


@dataclass(frozen=True, slots=True)
class Region:
    """One kept span of the virtual timeline, and the segments it resolved to."""

    index: int
    requested_start: float
    requested_end: float
    segments: tuple[Segment, ...] = ()

    @property
    def requested_duration(self) -> float:
        return self.requested_end - self.requested_start

    @property
    def duration(self) -> float:
        return sum(s.duration for s in self.segments)

    @property
    def elided(self) -> bool:
        return not self.segments


@dataclass(frozen=True, slots=True)
class PlanNote:
    """One thing the user must be told about how their cuts were realised."""

    code: str
    """``snap`` | ``segment_elided`` | ``region_elided`` | ``member_dropped`` |
    ``region_clamped`` | ``no_keyframe``."""

    severity: str
    """``"info"`` | ``"warning"``."""

    message: str
    where: str = ""

    def __str__(self) -> str:  # pragma: no cover - display only
        return self.message


@dataclass(frozen=True, slots=True)
class RenderPlan:
    """Everything ``concat.py`` and ``render.py`` need, and nothing they must re-derive."""

    members: tuple[TimelineMember, ...]
    regions: tuple[Region, ...]
    segments: tuple[Segment, ...]
    notes: tuple[PlanNote, ...] = ()
    timeline_duration: float = 0.0
    """Length of the uncut virtual timeline."""

    @property
    def planned_duration(self) -> float:
        """What the output should be, to within a frame.  Preflight asserts this > 0."""
        return sum(s.duration for s in self.segments)

    @property
    def planned_bytes(self) -> int:
        return sum(s.bytes_estimate for s in self.segments)

    @property
    def kept_regions(self) -> tuple[Region, ...]:
        return tuple(r for r in self.regions if not r.elided)

    @property
    def snaps(self) -> tuple[Snap, ...]:
        out: list[Snap] = []
        for segment in self.segments:
            for snap in (segment.in_snap, segment.out_snap):
                if snap is not None and snap.moved:
                    out.append(snap)
        return tuple(out)

    @property
    def warnings(self) -> tuple[PlanNote, ...]:
        return tuple(n for n in self.notes if n.severity == "warning")

    @property
    def dropped_members(self) -> tuple[TimelineMember, ...]:
        used = {s.member.index for s in self.segments}
        return tuple(m for m in self.members if m.index not in used)

    @property
    def files_used(self) -> tuple[WinPath, ...]:
        """Distinct source files, in first-use order.  A file may be *listed* twice."""
        seen: dict[str, WinPath] = {}
        for segment in self.segments:
            seen.setdefault(segment.path.win, segment.path)
        return tuple(seen.values())

    def describe(self) -> str:  # pragma: no cover - display only
        lines = [
            f"{len(self.segments)} segment(s) from {len(self.files_used)} file(s), "
            f"{self.planned_duration:.3f}s of {self.timeline_duration:.3f}s"
        ]
        lines += [f"  {s.describe()}" for s in self.segments]
        lines += [f"  ! {n.message}" for n in self.notes]
        return "\n".join(lines)


# --------------------------------------------------------------------------------------
# the plan
# --------------------------------------------------------------------------------------

SnapFn = Callable[[TimelineMember, float], "Snap | None"]
"""``(member, local_seconds) -> Snap`` for the smallest keyframe at or after that time.

Returning ``None`` means "there is no keyframe left in this file", which elides the
segment rather than guessing a position.
"""


def _no_snap(member: TimelineMember, when: float) -> Snap:
    """Fallback used only when the caller supplies no snapper.

    It frame-aligns and marks the result ``"frame"`` so nothing downstream can mistake it
    for a probed keyframe: ``preflight.py`` hard-blocks any ``inpoint`` that is not
    ``kind == "keyframe"``.  This exists for pure-algebra tests, not for rendering.
    """
    return Snap(
        requested=when,
        resolved=frame_align(when, member.frame_duration),
        kind="frame",
        file=member.name,
    )


def build_plan(
    members: Sequence[TimelineMember],
    keeps: Sequence[tuple[float, float]] | None = None,
    *,
    snap_up: SnapFn | None = None,
) -> RenderPlan:
    """Resolve kept timeline regions into per-member segments.

    ``keeps`` are ``(start, end)`` pairs in **virtual timeline** seconds, unsnapped, as
    stored in the project file (``Project.kept_segments()``).  ``None`` means the whole
    timeline.  Overlapping regions are coalesced first: two overlapping keeps must not
    produce the same footage twice.
    """
    ordered = list(members)
    if not ordered:
        raise TimelineError("cannot build a plan for an empty session")
    total = ordered[-1].end
    if total <= 0:
        raise TimelineError("virtual timeline has no duration")

    snapper: SnapFn = snap_up if snap_up is not None else _no_snap
    notes: list[PlanNote] = []

    spans = _normalise(keeps, total, notes)

    regions: list[Region] = []
    segments: list[Segment] = []

    for region_index, (start, end) in enumerate(spans):
        produced: list[Segment] = []
        for member in ordered:
            if not member.overlaps(start, end):
                continue
            segment = _segment_for(member, start, end, region_index, snapper, notes)
            if segment is not None:
                produced.append(segment)
        region = Region(
            index=region_index,
            requested_start=start,
            requested_end=end,
            segments=tuple(produced),
        )
        regions.append(region)
        segments.extend(produced)
        if region.elided:
            notes.append(
                PlanNote(
                    code="region_elided",
                    severity="warning",
                    message=(
                        f"kept region {_fmt(start)} -> {_fmt(end)} produced nothing and was "
                        "dropped: after snapping it is shorter than one frame, or no "
                        "keyframe remains inside it"
                    ),
                    where=f"region {region_index}",
                )
            )

    used = {s.member.index for s in segments}
    for member in (m for m in ordered if m.index not in used):
        notes.append(
            PlanNote(
                code="member_dropped",
                severity="info",
                message=(
                    f"{member.name} is entirely inside a cut and will not appear in the "
                    f"output ({_fmt(member.offset)} -> {_fmt(member.end)})"
                ),
                where=member.name,
            )
        )

    return RenderPlan(
        members=tuple(ordered),
        regions=tuple(regions),
        segments=tuple(segments),
        notes=tuple(notes),
        timeline_duration=total,
    )


def _normalise(
    keeps: Sequence[tuple[float, float]] | None, total: float, notes: list[PlanNote]
) -> list[tuple[float, float]]:
    """Clamp to the timeline, drop empties, sort and coalesce overlaps."""
    if keeps is None:
        return [(0.0, total)]
    cleaned: list[tuple[float, float]] = []
    for start, end in keeps:
        low, high = (float(start), float(end)) if end >= start else (float(end), float(start))
        clamped_low, clamped_high = max(0.0, low), min(total, high)
        # Only report a clamp the user could notice: a region ending exactly at the
        # timeline end differs from `total` by a float ulp, and calling that a clamp
        # would put a meaningless note on every full-length render.
        if abs(clamped_low - low) > TOL or abs(clamped_high - high) > TOL:
            notes.append(
                PlanNote(
                    code="region_clamped",
                    severity="info",
                    message=(
                        f"kept region {_fmt(low)} -> {_fmt(high)} was clamped to the "
                        f"timeline ({_fmt(clamped_low)} -> {_fmt(clamped_high)}, total "
                        f"{_fmt(total)})"
                    ),
                )
            )
        if clamped_high - clamped_low <= TOL:
            notes.append(
                PlanNote(
                    code="region_elided",
                    severity="warning",
                    message=(
                        f"kept region {_fmt(low)} -> {_fmt(high)} is empty after clamping "
                        "and was dropped"
                    ),
                )
            )
            continue
        cleaned.append((clamped_low, clamped_high))

    cleaned.sort()
    merged: list[tuple[float, float]] = []
    for start, end in cleaned:
        if merged and start <= merged[-1][1] + TOL:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    if not merged:
        raise TimelineError(
            "every kept region is empty: the cuts remove the entire session. "
            "Nothing would be rendered."
        )
    return merged


def _segment_for(
    member: TimelineMember,
    start: float,
    end: float,
    region_index: int,
    snapper: SnapFn,
    notes: list[PlanNote],
) -> Segment | None:
    """Resolve one member's share of one kept region, or ``None`` if it collapses."""
    local_start = max(0.0, member.local(start))
    local_end = min(member.duration, member.local(end))
    if local_end - local_start <= TOL:
        return None

    at_file_start = local_start <= TOL
    at_file_end = local_end >= member.duration - TOL

    in_snap: Snap | None = None
    inpoint: float | None = None
    if not at_file_start:
        in_snap = snapper(member, local_start)
        if in_snap is None:
            notes.append(
                PlanNote(
                    code="no_keyframe",
                    severity="warning",
                    message=(
                        f"{member.name}: no keyframe at or after {local_start:.3f}s, so the "
                        f"tail of this file is not renderable; the kept region "
                        f"{_fmt(start)} -> {_fmt(end)} loses it"
                    ),
                    where=member.name,
                )
            )
            return None
        inpoint = in_snap.resolved
        if in_snap.moved:
            notes.append(
                PlanNote(
                    code="snap",
                    severity="info",
                    message=in_snap.describe(),
                    where=member.name,
                )
            )
        if inpoint >= member.duration - TOL:
            notes.append(
                PlanNote(
                    code="segment_elided",
                    severity="warning",
                    message=(
                        f"{member.name}: snapping {local_start:.3f} up to the next keyframe "
                        f"({inpoint:.3f}) runs past the end of the file; segment dropped"
                    ),
                    where=member.name,
                )
            )
            return None

    out_snap: Snap | None = None
    outpoint: float | None = None
    if not at_file_end:
        # Frame-align from the in-point, so outpoint - inpoint is a whole frame count.
        # No keyframe snapping: has_b_frames == 0, so a mid-GOP truncation decodes
        # cleanly and the demuxer simply drops packets with pts >= outpoint.
        origin = inpoint or 0.0
        aligned = frame_align(local_end, member.frame_duration, origin=origin)
        aligned = min(aligned, member.duration)
        out_snap = Snap(
            requested=local_end, resolved=aligned, kind="frame", file=member.name
        )
        outpoint = aligned
        if out_snap.moved:
            notes.append(
                PlanNote(
                    code="snap", severity="info", message=out_snap.describe(), where=member.name
                )
            )
        if outpoint >= member.duration - TOL:
            outpoint, out_snap = None, None  # it is the file's own end after all

    low = inpoint or 0.0
    high = member.duration if outpoint is None else outpoint
    if high - low < member.frame_duration - 1e-9:
        notes.append(
            PlanNote(
                code="segment_elided",
                severity="warning",
                message=(
                    f"{member.name}: {low:.3f} -> {high:.3f} is under one frame "
                    f"({member.frame_duration * 1000:.1f} ms) after snapping; segment dropped"
                ),
                where=member.name,
            )
        )
        return None

    return Segment(
        member=member,
        inpoint=inpoint,
        outpoint=outpoint,
        region=region_index,
        in_snap=in_snap,
        out_snap=out_snap,
    )


def _fmt(seconds: float) -> str:
    minutes, rest = divmod(max(0.0, seconds), 60.0)
    hours, minutes = divmod(int(minutes), 60)
    return f"{hours:d}:{minutes:02d}:{rest:06.3f}"
