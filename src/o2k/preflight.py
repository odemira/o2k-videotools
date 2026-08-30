"""Everything that must be true before a byte is written.

**Every check here is hard-blocking, and none may be skipped.**  That is a deliberate
asymmetry: a failed preflight costs the user a few seconds, while a subtly wrong render
costs 40 minutes of disk time and, in the worst case, produces a file that looks fine and
has telemetry spliced from the wrong track.  When in doubt, block.

The checks, and why each one exists:

``free_space``
    ``planned_bytes * 1.02 + 2 GiB``.  A day of karting is up to 140 GB and ``D:`` has
    ~259 GB free; running out at 95% leaves a 38 GB corpse and no moov.
``copy_signature``
    Every member must share one :class:`~o2k.probe.CopySignature`.  The video extradata
    CRC32 is the substantive test: identical extradata means one ``stsd`` entry describes
    the whole concatenation.  Measured in this library: one folder holds three interleaved
    formats, two of which share geometry exactly and differ only in frame rate, profile
    and extradata.  Matching on geometry alone would have permitted an unsafe copy.
``stream_map``
    The group has a usable ``-map`` set from :func:`~o2k.probe.plan_stream_map`, derived
    from **all** members.  Its own :class:`~o2k.probe.MapIssue` list is *surfaced*, not
    re-derived: dropping telemetry loudly is policy, not a failure.
``members_present``
    Every source file still exists with the size (and, when a baseline is supplied, the
    mtime) it was probed with.  A re-copied card silently changes both.
``chapter_contiguity``
    Chapters of a clip must run 1..N with no gap, in order.  A missing middle chapter
    concatenates two halves of a recording into one file with a jump in it.
``inpoints_are_keyframes``
    Every ``inpoint`` must be a position this process actually **probed**.  A computed
    inpoint seeks backward and the output starts at a negative pts.
``segment_order``
    ``inpoint < outpoint`` on every segment, and every segment at least one frame long.
``planned_duration``
    Total planned output > 0.
``output_collision``
    Refuse to overwrite an existing output without an explicit flag.  ``endurance.MP4``
    and ``sprintcup.MP4`` in this library cannot be regenerated.
``output_name``
    The output filename must not itself match the GoPro grammar, or the next scan would
    discover the render as a source.
``container``
    MP4 whenever ``gpmd`` is mapped; Matroska cannot carry a data stream at all.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from .discover import ClipName
from .keyframes import EXACT_TOLERANCE, GRID_SECONDS, KeyframeIndex, default_index
from .probe import CopySignature, MediaInfo
from .render import RenderRequest
from .winexec import WinPath

__all__ = [
    "SPACE_FACTOR",
    "SPACE_FLOOR_BYTES",
    "Check",
    "PreflightBlocked",
    "PreflightReport",
    "free_space",
    "preflight",
    "required_bytes",
]

log = logging.getLogger("o2k.preflight")

#: Headroom on the estimated output size.  The estimate is proportional-by-duration, so
#: it is right to a few percent; this covers the muxing overhead and the estimate's error.
SPACE_FACTOR = 1.02

#: Absolute floor on top of that.  A drive that ends a render at 99.8% full is a drive
#: that has nowhere to put the moov.
SPACE_FLOOR_BYTES = 2 * 1024**3

_GIB = float(1024**3)


class PreflightBlocked(RuntimeError):
    """One or more hard checks failed.  Carries the report."""

    def __init__(self, report: PreflightReport) -> None:
        super().__init__(report.summary())
        self.report = report


@dataclass(frozen=True, slots=True)
class Check:
    """One verdict.  ``severity`` is ``"block"``, ``"warn"`` or ``"info"``."""

    code: str
    ok: bool
    severity: str
    title: str
    detail: str = ""

    @property
    def blocking(self) -> bool:
        return not self.ok and self.severity == "block"

    def __str__(self) -> str:  # pragma: no cover - display only
        mark = "ok  " if self.ok else ("BLOCK" if self.severity == "block" else "warn ")
        line = f"[{mark}] {self.code}: {self.title}"
        return f"{line}\n         {self.detail}" if self.detail else line


@dataclass(frozen=True, slots=True)
class PreflightReport:
    checks: tuple[Check, ...] = ()
    notes: tuple[str, ...] = field(default=())

    @property
    def blockers(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if c.blocking)

    @property
    def warnings(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if not c.ok and c.severity == "warn")

    @property
    def ok(self) -> bool:
        return not self.blockers

    def summary(self) -> str:
        if self.ok:
            return f"preflight passed ({len(self.checks)} checks, {len(self.warnings)} warnings)"
        return "preflight BLOCKED:\n" + "\n".join(
            f"  - {c.title}: {c.detail}" for c in self.blockers
        )

    def describe(self) -> str:  # pragma: no cover - display only
        return "\n".join(str(c) for c in self.checks)

    def require_ok(self) -> None:
        if not self.ok:
            raise PreflightBlocked(self)


# --------------------------------------------------------------------------------------
# space
# --------------------------------------------------------------------------------------


def free_space(path: WinPath | str | os.PathLike[str]) -> int:
    """Bytes available on the volume holding ``path`` (or its nearest existing parent)."""
    target = WinPath.of(path)
    probe = target.linux
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    stat = os.statvfs(probe or "/")
    return stat.f_bavail * stat.f_frsize


def required_bytes(planned: int) -> int:
    """``planned * 1.02 + 2 GiB``."""
    return int(planned * SPACE_FACTOR) + SPACE_FLOOR_BYTES


# --------------------------------------------------------------------------------------
# the checks
# --------------------------------------------------------------------------------------


def preflight(
    request: RenderRequest,
    *,
    index: KeyframeIndex | None = None,
    clip_problems: Sequence[object] = (),
    stat_baseline: Mapping[str, tuple[int, int]] | None = None,
    free_bytes: int | None = None,
) -> PreflightReport:
    """Run every check against a prepared :class:`~o2k.render.RenderRequest`.

    ``clip_problems`` accepts ``Clip.problems`` from ``grouping.py`` -- surfaced, never
    re-derived.  ``stat_baseline`` maps a Windows path to the ``(size, mtime_ns)`` the
    project recorded.  ``free_bytes`` overrides the volume query, for tests.
    """
    resolver = index if index is not None else default_index()
    checks: list[Check] = []
    notes: list[str] = []

    checks.append(_check_planned_duration(request))
    checks.append(_check_container(request))
    checks.append(_check_signatures(request.infos))
    checks.extend(_check_stream_map(request))
    checks.extend(_check_members_present(request, stat_baseline))
    checks.append(_check_chapter_contiguity(request))
    checks.append(_check_inpoints(request, resolver))
    checks.append(_check_segment_order(request))
    checks.extend(_check_outputs(request))
    checks.append(_check_space(request, free_bytes))
    checks.extend(_check_telemetry_granularity(request))
    checks.extend(_check_grid(resolver))
    checks.extend(_check_plan_notes(request))
    checks.extend(_check_clip_problems(clip_problems))

    report = PreflightReport(checks=tuple(checks), notes=tuple(notes))
    for blocker in report.blockers:
        log.error("preflight blocked: %s -- %s", blocker.title, blocker.detail)
    return report


def _check_planned_duration(request: RenderRequest) -> Check:
    planned = request.planned_duration
    ok = planned > 0.0
    return Check(
        code="planned_duration",
        ok=ok,
        severity="block",
        title="the render has a positive duration",
        detail=(
            f"{planned:.3f}s planned across {len(request.plan.segments)} segment(s)"
            if ok
            else "the cut list removes the entire session; there is nothing to write"
        ),
    )


def _check_container(request: RenderRequest) -> Check:
    bad = [
        u.output.name
        for u in request.units
        if u.output.suffix.lower() not in (".mp4", ".m4v", ".mov")
    ]
    ok = not bad
    return Check(
        code="container",
        ok=ok,
        severity="block",
        title="output container is MP4",
        detail=(
            "gpmd is mapped, so MP4 is mandatory: Matroska cannot carry a data stream "
            f"at all. Offending: {', '.join(bad)}"
            if not ok
            else ("MP4" + (" with telemetry" if request.has_gpmd else " (no telemetry)"))
        ),
    )


def _check_signatures(infos: Sequence[MediaInfo]) -> Check:
    signatures: list[tuple[str, CopySignature]] = [
        (i.path.name, i.copy_signature()) for i in infos
    ]
    first_name, first = signatures[0]
    mismatches = [(name, sig) for name, sig in signatures[1:] if sig != first]
    if not mismatches:
        return Check(
            code="copy_signature",
            ok=True,
            severity="block",
            title="all members are stream-copy compatible",
            detail=(
                f"{len(signatures)} member(s) share one signature "
                f"(video extradata CRC32 {first.video_extradata_hash or 'n/a'})"
            ),
        )
    lines = []
    for name, sig in mismatches[:4]:
        reasons = "; ".join(first.differences(sig)) or "signatures differ"
        lines.append(f"{name} vs {first_name}: {reasons}")
    if len(mismatches) > 4:
        lines.append(f"+{len(mismatches) - 4} more")
    return Check(
        code="copy_signature",
        ok=False,
        severity="block",
        title="members are NOT stream-copy compatible",
        detail=(
            "a stream copy across these would need one stsd entry to describe all of "
            "them, and it cannot. " + " | ".join(lines)
        ),
    )


def _check_stream_map(request: RenderRequest) -> list[Check]:
    plan = request.map_plan
    checks = [
        Check(
            code="stream_map",
            ok=bool(plan.map_args),
            severity="block",
            title="explicit stream map derived from every member",
            detail=(
                " ".join(plan.map_args)
                + f"  (video {plan.video_index}, audio {plan.audio_index}, "
                f"gpmd {plan.gpmd_index})"
            ),
        )
    ]
    # plan_stream_map's own findings are surfaced verbatim -- they are already worded for
    # a human, and re-deriving them here is how the two would drift apart.
    for issue in plan.issues:
        checks.append(
            Check(
                code=f"map_{issue.code}",
                ok=False,
                severity="warn" if issue.severity == "warning" else "info",
                title=issue.code.replace("_", " "),
                detail=issue.message,
            )
        )
    return checks


def _check_members_present(
    request: RenderRequest, baseline: Mapping[str, tuple[int, int]] | None
) -> list[Check]:
    missing: list[str] = []
    changed: list[str] = []
    for info in request.infos:
        path = info.path
        try:
            stat = os.stat(path.linux)
        except OSError:
            missing.append(path.name)
            continue
        if info.size is not None and stat.st_size != info.size:
            changed.append(f"{path.name}: {info.size} -> {stat.st_size} bytes")
            continue
        if baseline is not None:
            recorded = baseline.get(path.win)
            if recorded is not None:
                size, mtime_ns = recorded
                if stat.st_size != size or stat.st_mtime_ns != mtime_ns:
                    changed.append(
                        f"{path.name}: size/mtime differ from the project baseline"
                    )
    return [
        Check(
            code="members_present",
            ok=not missing,
            severity="block",
            title="every source file is present",
            detail=(
                f"missing: {', '.join(missing)}"
                if missing
                else f"{len(request.infos)} member(s) on disk"
            ),
        ),
        Check(
            code="members_unchanged",
            ok=not changed,
            severity="block",
            title="every source file matches what was probed",
            detail=(
                "; ".join(changed[:4]) + (f" +{len(changed) - 4} more" if len(changed) > 4 else "")
                if changed
                else "size and mtime unchanged since the probe"
            ),
        ),
    ]


def _check_chapter_contiguity(request: RenderRequest) -> Check:
    """Chapters of one clip must run 1..N in order, with nothing missing.

    A gap here is not a cosmetic issue: the two halves would be concatenated into one file
    with an unmarked jump, and the result looks entirely valid.
    """
    parsed: list[tuple[str, ClipName | None]] = [
        (m.path.name, ClipName.parse(m.path.name)) for m in request.members
    ]
    unnamed = [name for name, clip in parsed if clip is None]
    if unnamed and len(unnamed) == len(parsed):
        return Check(
            code="chapter_contiguity",
            ok=True,
            severity="block",
            title="chapter contiguity not applicable",
            detail="no member uses the GoPro filename grammar; nothing to verify",
        )

    problems: list[str] = []
    by_clip: dict[int, list[int]] = {}
    for name, clip in parsed:
        if clip is None:
            problems.append(f"{name} does not use the GoPro filename grammar")
            continue
        by_clip.setdefault(clip.clip, []).append(clip.chapter)
    for number, chapters in sorted(by_clip.items()):
        ordered = sorted(chapters)
        if len(set(ordered)) != len(ordered):
            problems.append(f"clip {number:04d}: duplicate chapter(s) {ordered}")
        expected = list(range(ordered[0], ordered[0] + len(ordered)))
        if ordered != expected:
            gaps = sorted(set(expected) - set(ordered))
            problems.append(f"clip {number:04d}: chapter(s) {gaps} missing from {ordered}")
        if ordered[0] != 1:
            problems.append(f"clip {number:04d}: starts at chapter {ordered[0]}, not 01")

    order = [(c.clip, c.chapter) for _, c in parsed if c is not None]
    if order != sorted(order):
        problems.append(
            "members are not in (clip, chapter) order: "
            + ", ".join(f"{c:04d}/{ch:02d}" for c, ch in order[:8])
        )

    return Check(
        code="chapter_contiguity",
        ok=not problems,
        severity="block",
        title="chapters are contiguous and in order",
        detail="; ".join(problems) if problems else f"{len(by_clip)} clip(s), no gaps",
    )


def _check_inpoints(request: RenderRequest, resolver: KeyframeIndex) -> Check:
    bad: list[str] = []
    checked = 0
    for segment in request.plan.segments:
        if segment.inpoint is None:
            continue
        checked += 1
        snap = segment.in_snap
        if snap is None or snap.kind != "keyframe":
            bad.append(
                f"{segment.name} inpoint {segment.inpoint:.6f} was not resolved from a "
                f"keyframe probe (kind={snap.kind if snap else 'none'})"
            )
            continue
        if abs(snap.resolved - segment.inpoint) > EXACT_TOLERANCE:
            bad.append(f"{segment.name} inpoint disagrees with its own snap record")
            continue
        if not resolver.known_keyframe(segment.path, segment.inpoint):
            # The plan may have been built by another process, or restored with the cuts
            # unchanged.  Confirm with a fresh narrow probe rather than trusting it --
            # one ~0.4 s window, and only for in-points this index has not seen.
            try:
                resolver.keyframes_in(
                    segment.path, max(0.0, segment.inpoint - 0.05), 0.1
                )
            except Exception as exc:
                bad.append(f"{segment.name} inpoint could not be re-probed: {exc}")
                continue
            if not resolver.known_keyframe(segment.path, segment.inpoint):
                bad.append(
                    f"{segment.name} inpoint {segment.inpoint:.6f} is not a keyframe in "
                    "that file"
                )
    return Check(
        code="inpoints_are_keyframes",
        ok=not bad,
        severity="block",
        title="every inpoint sits on a probed keyframe",
        detail=(
            "; ".join(bad[:4])
            + " -- a non-keyframe inpoint seeks backward and starts the output at a "
            "negative timestamp"
            if bad
            else f"{checked} inpoint(s) verified against probed keyframes"
        ),
    )


def _check_segment_order(request: RenderRequest) -> Check:
    bad: list[str] = []
    for segment in request.plan.segments:
        low, high = segment.start, segment.end
        if high <= low:
            bad.append(f"{segment.name}: inpoint {low:.3f} >= outpoint {high:.3f}")
            continue
        frame = segment.member.frame_duration
        if frame > 0 and (high - low) < frame - 1e-9:
            bad.append(f"{segment.name}: {high - low:.4f}s is under one frame")
        if segment.outpoint is not None and segment.outpoint > segment.member.duration + 1e-6:
            bad.append(
                f"{segment.name}: outpoint {segment.outpoint:.3f} is past the file's "
                f"{segment.member.duration:.3f}s"
            )
    return Check(
        code="segment_order",
        ok=not bad,
        severity="block",
        title="every segment is a positive, in-bounds span",
        detail="; ".join(bad[:4]) if bad else f"{len(request.plan.segments)} segment(s) sane",
    )


def _check_outputs(request: RenderRequest) -> list[Check]:
    existing = [u.output.name for u in request.units if u.output.exists()]
    collision_ok = not existing or request.options.overwrite
    checks = [
        Check(
            code="output_collision",
            ok=collision_ok,
            severity="block",
            title="no output would be overwritten",
            detail=(
                f"already exists: {', '.join(existing)} -- pass the explicit overwrite "
                "flag if that is really the intent"
                if not collision_ok
                else (
                    f"overwrite explicitly allowed for {', '.join(existing)}"
                    if existing
                    else "destination is clear"
                )
            ),
        )
    ]
    gopro = [u.output.name for u in request.units if ClipName.parse(u.output.name) is not None]
    checks.append(
        Check(
            code="output_name",
            ok=not gopro,
            severity="block",
            title="output filename is not a GoPro source name",
            detail=(
                f"{', '.join(gopro)} matches the GoPro grammar; the next scan would "
                "discover the render as a source file"
                if gopro
                else "; ".join(u.output.name for u in request.units)
            ),
        )
    )
    directories = {u.output.parent.linux for u in request.units}
    # A directory that does not exist yet is NOT unwritable -- `os.access(W_OK)` is False
    # for any missing path, which would block every first render into the configured
    # `<library>/edits/` folder.  Judge a missing directory by the nearest ancestor that
    # does exist, since that is what determines whether we can create it.
    unwritable: list[str] = []
    to_create: list[str] = []
    for directory in sorted(directories):
        if os.path.isdir(directory):
            if not os.access(directory, os.W_OK):
                unwritable.append(directory)
            continue
        anchor = directory
        while anchor and not os.path.exists(anchor):
            parent = os.path.dirname(anchor)
            if parent == anchor:
                break
            anchor = parent
        if os.path.isdir(anchor) and os.access(anchor, os.W_OK):
            to_create.append(directory)
        else:
            unwritable.append(f"{directory} (cannot create: {anchor} is not writable)")

    if unwritable:
        detail = ", ".join(unwritable)
    elif to_create:
        detail = ", ".join(f"{d} (will be created)" for d in to_create)
    else:
        detail = ", ".join(sorted(directories))
    checks.append(
        Check(
            code="output_writable",
            ok=not unwritable,
            severity="block",
            title="output directory is writable",
            detail=detail,
        )
    )
    return checks


def _check_space(request: RenderRequest, free_bytes: int | None) -> Check:
    planned = request.planned_bytes
    need = required_bytes(planned)
    try:
        have = free_bytes if free_bytes is not None else free_space(request.units[0].output.parent)
    except OSError as exc:
        return Check(
            code="free_space",
            ok=False,
            severity="block",
            title="free space could not be determined",
            detail=str(exc),
        )
    ok = have >= need
    return Check(
        code="free_space",
        ok=ok,
        severity="block",
        title="enough free space on the destination volume",
        detail=(
            f"need {need / _GIB:.2f} GiB (estimated output {planned / _GIB:.2f} GiB "
            f"x {SPACE_FACTOR} + {SPACE_FLOOR_BYTES / _GIB:.0f} GiB headroom), "
            f"have {have / _GIB:.2f} GiB"
        ),
    )


def _check_telemetry_granularity(request: RenderRequest) -> list[Check]:
    """Telemetry is sampled once per ~1.001 s, so a trim boundary lands mid-sample.

    MEASURED here: the concat demuxer drops a ``gpmd`` sample that an ``outpoint`` cuts
    through, so each trimmed tail loses up to one second of telemetry.  That is
    unavoidable under stream copy and is fine for a minutes-long stint.  The degenerate
    case is not: a kept span shorter than one telemetry sample can contribute *no* gpmd
    packets at all, and the mp4 muxer then omits the track entirely -- producing a file
    that silently has no telemetry.  Blocked here rather than discovered by the
    post-render probe after forty minutes of writing.
    """
    if not request.map_plan.has_gpmd:
        return []
    checks: list[Check] = []
    starved = [
        u.output.name for u in request.units if u.planned_duration < GRID_SECONDS
    ]
    checks.append(
        Check(
            code="telemetry_span",
            ok=not starved,
            severity="block",
            title="every output is long enough to carry telemetry",
            detail=(
                f"{', '.join(starved)} would be shorter than one telemetry sample "
                f"({GRID_SECONDS}s), so the gpmd track would come out empty and the "
                "muxer would drop it entirely"
                if starved
                else f"shortest output {min(u.planned_duration for u in request.units):.3f}s"
            ),
        )
    )
    trimmed = [
        s.name
        for s in request.plan.segments
        if s.outpoint is not None and s.duration < 5 * GRID_SECONDS
    ]
    if trimmed:
        checks.append(
            Check(
                code="telemetry_granularity",
                ok=False,
                severity="warn",
                title="short trimmed segments lose their trailing telemetry sample",
                detail=(
                    "telemetry is sampled about once a second, and an outpoint that cuts "
                    "through a sample drops it: "
                    + ", ".join(sorted(set(trimmed))[:6])
                ),
            )
        )
    return checks


def _check_grid(resolver: KeyframeIndex) -> list[Check]:
    problems = resolver.grid_problems()
    if not problems:
        return []
    return [
        Check(
            code="keyframe_grid",
            ok=False,
            severity="warn",
            title="keyframes are off the expected 1.001s grid",
            detail=report.message,
        )
        for report in problems
    ]


def _check_plan_notes(request: RenderRequest) -> list[Check]:
    return [
        Check(
            code=f"plan_{note.code}",
            ok=False,
            severity="warn",
            title=note.code.replace("_", " "),
            detail=note.message,
        )
        for note in request.plan.warnings
    ]


def _check_clip_problems(problems: Sequence[object]) -> list[Check]:
    """Surface ``grouping.Clip.problems`` as-is; never re-derive them."""
    out: list[Check] = []
    for problem in problems:
        code = getattr(problem, "code", "problem")
        severity = getattr(problem, "severity", "warning")
        message = getattr(problem, "message", str(problem))
        out.append(
            Check(
                code=f"clip_{code}",
                ok=False,
                severity="block" if severity == "error" else "warn",
                title=f"clip problem: {code}",
                detail=message,
            )
        )
    return out
