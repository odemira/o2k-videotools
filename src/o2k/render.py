"""The canonical render command, and how one session becomes one (or N) outputs.

Everything here descends from one decision: **merge and trim in a single pass.**  Cuts are
expressed as per-entry ``inpoint``/``outpoint`` in one concat script, so the 40 GB of
source is read exactly once.  Writing a full merge and re-cutting it would double I/O on
the bottleneck device and would need intermediate space that does not exist.

The command (``docs/ffmpeg-invariants.md``, "Canonical render command")::

    ffmpeg -hide_banner -loglevel warning -y -progress pipe:1 -nostats \\
      -f concat -safe 0 -i <script> \\
      -map 0:0 -map 0:1 -map 0:<gpmd> -c copy \\
      -tag:v hvc1 \\
      -avoid_negative_ts make_zero \\
      -movflags +use_metadata_tags -metadata creation_time=<first member> \\
      -f mp4 <temp output>

Flag by flag, the non-obvious ones:

* **The map args come from :func:`o2k.probe.plan_stream_map`, never from one file.**  The
  concat demuxer builds its stream list from the *first* entry and maps every later file
  by index, so a map derived from one member silently reroutes packets when a later
  member's layout differs.  Two real clips in this library do exactly that.
* **``-tag:v hvc1`` is HEVC-only.**  Applying it to H.264 would write a nonsense codec tag.
* **``-avoid_negative_ts make_zero`` is safe only because ``tmcd`` is unmapped** -- see the
  comment at the flag itself.
* **No ``-fflags +genpts``.**  Source timestamps across chapter seams are already exact
  (measured: video is bit-exactly continuous at a real seam).
* **No ``+faststart`` by default.**  It is a genuine second pass: ~+12 minutes on a 43 GB
  output on this drive, buying progressive HTTP streaming that nothing here needs.
* **``creation_time`` is injected explicitly.**  The concat demuxer exposes no container
  metadata, so ``-map_metadata 0`` is a no-op and the output would otherwise be stamped
  with the render time.
* **MP4, always, and asserted whenever ``gpmd`` is mapped** -- Matroska cannot carry a data
  stream at all.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from .concat import work_dir_for, write_script
from .keyframes import KeyframeIndex, Snap, default_index
from .probe import MediaInfo, StreamMapPlan, plan_stream_map
from .timeline import (
    RenderPlan,
    Segment,
    SnapFn,
    TimelineMember,
    build_plan,
    members_from_media,
)
from .winexec import WinPath, binaries

__all__ = [
    "PARTIAL_RE",
    "RenderError",
    "RenderOptions",
    "RenderRequest",
    "RenderUnit",
    "argv_for_unit",
    "build_argv",
    "keyframe_snapper",
    "new_job_id",
    "partial_name",
    "prepare",
    "write_unit_script",
]

log = logging.getLogger("o2k.render")

#: Extensions the muxer configuration below is valid for.
_MP4_SUFFIXES = (".mp4", ".m4v", ".mov")

#: ``.<name>.o2k-<uuid>.partial.mp4`` -- the atomic-write temp name.  The job UUID is in
#: the filename so a targeted PowerShell kill can find the exact ``ffmpeg.exe`` holding a
#: 40 GB file, and so the startup sweep can recognise its own debris.
PARTIAL_RE = re.compile(r"^\..*\.o2k-(?P<job>[0-9a-fA-F-]{8,36})(?:-\d+)?\.partial\.mp4$")


class RenderError(RuntimeError):
    """A render could not be planned or described."""


# --------------------------------------------------------------------------------------
# options and units
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderOptions:
    """Everything the user can turn on or off for one render."""

    split_output: bool = False
    """One output file per kept region instead of one merged file.  Also gives a
    cancelled render coarse checkpointing: the finished units survive."""

    faststart: bool = False
    """Relocate the moov to the front.  A full second pass; ~+12 min on 43 GB."""

    overwrite: bool = False
    """Permit replacing an existing output.  Off by default: ``endurance.MP4`` and
    ``sprintcup.MP4`` in this library cannot be regenerated."""

    loglevel: str = "warning"

    extra_output_args: tuple[str, ...] = ()
    """Escape hatch for experiments.  Never populated by the app."""


@dataclass(frozen=True, slots=True)
class RenderUnit:
    """One output file: its segments, its destination, and what it should weigh."""

    index: int
    segments: tuple[Segment, ...]
    output: WinPath
    region_indices: tuple[int, ...] = ()

    @property
    def planned_duration(self) -> float:
        return sum(s.duration for s in self.segments)

    @property
    def planned_bytes(self) -> int:
        return sum(s.bytes_estimate for s in self.segments)

    @property
    def name(self) -> str:
        return self.output.name

    def partial(self, job_id: str) -> WinPath:
        """The temp file this unit is written to before the final ``os.rename``."""
        return self.output.with_name(partial_name(self.output.name, job_id))


def partial_name(final_name: str, job_id: str) -> str:
    """``clip.MP4`` -> ``.clip.o2k-<uuid>.partial.mp4``.

    Leading dot so a half-written 40 GB file does not look like a finished render in a
    file browser, and so discovery (which ignores dotfiles) can never pick one up.
    """
    stem = os.path.splitext(final_name)[0]
    return f".{stem}.o2k-{job_id}.partial.mp4"


# --------------------------------------------------------------------------------------
# the request
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderRequest:
    """A fully resolved render, ready for ``preflight.py`` and then ``jobs.py``.

    Built by :func:`prepare`.  Everything in it was probed or computed once; nothing
    downstream re-derives a map, a keyframe or a duration.
    """

    plan: RenderPlan
    map_plan: StreamMapPlan
    infos: tuple[MediaInfo, ...]
    units: tuple[RenderUnit, ...]
    output: WinPath
    """The merged output path.  With ``split_output`` it is the naming base only."""

    creation_time: str | None
    tag_hvc1: bool
    options: RenderOptions = field(default_factory=RenderOptions)
    job_id: str = ""

    @property
    def planned_duration(self) -> float:
        return sum(u.planned_duration for u in self.units)

    @property
    def planned_bytes(self) -> int:
        return sum(u.planned_bytes for u in self.units)

    @property
    def outputs(self) -> tuple[WinPath, ...]:
        return tuple(u.output for u in self.units)

    @property
    def has_gpmd(self) -> bool:
        return self.map_plan.has_gpmd

    @property
    def members(self) -> tuple[TimelineMember, ...]:
        return self.plan.members

    def with_job_id(self, job_id: str) -> RenderRequest:
        return replace(self, job_id=job_id)


# --------------------------------------------------------------------------------------
# keyframe snapping adapter
# --------------------------------------------------------------------------------------


def keyframe_snapper(index: KeyframeIndex | None = None) -> SnapFn:
    """Bind a :class:`KeyframeIndex` into the pure :mod:`o2k.timeline` snap callable.

    ``timeline.py`` stays free of ffmpeg entirely; this is the one seam where the two
    meet.
    """
    resolver = index if index is not None else default_index()

    def snap(member: TimelineMember, when: float) -> Snap | None:
        return resolver.snap_up(
            member.path, when, duration=member.duration, name=member.path.name
        )

    return snap


# --------------------------------------------------------------------------------------
# preparation
# --------------------------------------------------------------------------------------


def _assert_container(output: WinPath, *, has_gpmd: bool) -> None:
    suffix = output.suffix.lower()
    if has_gpmd and suffix not in _MP4_SUFFIXES:
        raise RenderError(
            f"{output.name}: telemetry (gpmd) is mapped, so the container must be MP4. "
            "Matroska cannot carry a data stream at all "
            '("Only audio, video, and subtitles are supported for Matroska").'
        )
    if suffix not in _MP4_SUFFIXES:
        raise RenderError(
            f"{output.name}: this pipeline only writes MP4; got {suffix or 'no'} extension."
        )


def _split_outputs(base: WinPath, count: int) -> list[WinPath]:
    stem, suffix = os.path.splitext(base.name)
    return [base.with_name(f"{stem}-{n:02d}{suffix}") for n in range(1, count + 1)]


def prepare(
    infos: Sequence[MediaInfo],
    output: WinPath | str | os.PathLike[str],
    *,
    keeps: Sequence[tuple[float, float]] | None = None,
    options: RenderOptions | None = None,
    index: KeyframeIndex | None = None,
    plan: RenderPlan | None = None,
) -> RenderRequest:
    """Resolve probed members plus cut regions into a ready-to-run request.

    ``infos`` must already be in render order -- ``(date, camera, clip, chapter)``, never
    ``creation_time``.  Pass a prebuilt ``plan`` to re-use snapping work across a
    re-render with unchanged cuts.
    """
    if not infos:
        raise RenderError("nothing to render: no members")
    opts = options or RenderOptions()
    target = WinPath.of(output)

    map_plan = plan_stream_map(infos)
    _assert_container(target, has_gpmd=map_plan.has_gpmd)

    if plan is None:
        members = members_from_media(infos)
        plan = build_plan(members, keeps, snap_up=keyframe_snapper(index))
    if not plan.segments:
        raise RenderError(
            "nothing to render: every kept region was elided. "
            + "; ".join(n.message for n in plan.warnings)
        )

    units: list[RenderUnit] = []
    if opts.split_output:
        regions = plan.kept_regions
        paths = _split_outputs(target, len(regions))
        for n, (region, path) in enumerate(zip(regions, paths, strict=True)):
            _assert_container(path, has_gpmd=map_plan.has_gpmd)
            units.append(
                RenderUnit(
                    index=n,
                    segments=region.segments,
                    output=path,
                    region_indices=(region.index,),
                )
            )
    else:
        units.append(
            RenderUnit(
                index=0,
                segments=plan.segments,
                output=target,
                region_indices=tuple(r.index for r in plan.kept_regions),
            )
        )

    first = infos[0]
    return RenderRequest(
        plan=plan,
        map_plan=map_plan,
        infos=tuple(infos),
        units=tuple(units),
        output=target,
        creation_time=first.creation_time,
        # hvc1 is the MP4 codec tag for HEVC; tagging an H.264 stream with it would be a
        # lie the demuxer at the other end has to unpick.
        tag_hvc1=bool(first.video and first.video.codec == "hevc"),
        options=opts,
        job_id="",
    )


# --------------------------------------------------------------------------------------
# the command line
# --------------------------------------------------------------------------------------


def build_argv(
    script: WinPath,
    map_args: Sequence[str],
    destination: WinPath,
    *,
    tag_hvc1: bool,
    creation_time: str | None = None,
    faststart: bool = False,
    loglevel: str = "warning",
    progress: bool = True,
    extra_output_args: Sequence[str] = (),
) -> list[str]:
    """Assemble the canonical command.  argv list only -- never a shell string."""
    ffmpeg = binaries().ffmpeg
    argv: list[str] = [
        ffmpeg.path.linux,
        "-hide_banner",
        "-loglevel",
        loglevel,
        # The destination is a unique per-job temp file, so -y overwrites nothing a user
        # owns.  Refusing to clobber a *final* output is preflight's job, not a flag's.
        "-y",
    ]
    if progress:
        # Machine-readable progress on stdout; -nostats silences the human version on
        # stderr so the stderr drain only ever carries real diagnostics.
        argv += ["-progress", "pipe:1", "-nostats"]

    # -safe 0: the paths are absolute and may contain spaces, U+FF5C and emoji.
    argv += ["-f", "concat", "-safe", "0", "-i", script.win]

    if not map_args:
        raise RenderError(
            "refusing to render without explicit -map arguments. '-map 0 -copy_unknown' "
            "fails on this footage ('Could not find tag for codec none in stream #2'): "
            "the tmcd track cannot be muxed."
        )
    argv += list(map_args)
    argv += ["-c", "copy"]

    if tag_hvc1:
        argv += ["-tag:v", "hvc1"]

    # -avoid_negative_ts make_zero is safe ONLY because tmcd is unmapped.
    # The input tmcd track carries a packet at -3.34 s; if it were mapped, make_zero
    # would shift the ENTIRE output by 3.34 s to accommodate it.  These two facts are
    # load-bearing together -- do not map tmcd, and do not drop this flag.  Without it,
    # an inpoint that is one tick off a keyframe leaks negative timestamps into the mux.
    # (invariants doc sections 1 and 4)
    argv += ["-avoid_negative_ts", "make_zero"]

    movflags = "+use_metadata_tags"
    if faststart:
        # A real second pass over the whole file.  Opt-in only.
        movflags += "+faststart"
    argv += ["-movflags", movflags]

    if creation_time:
        # The concat demuxer exposes no container metadata, so -map_metadata 0 is a
        # no-op; without this the output is stamped with the render time.
        argv += ["-metadata", f"creation_time={creation_time}"]

    argv += list(extra_output_args)
    argv += ["-f", "mp4", destination.win]
    return argv


def argv_for_unit(
    request: RenderRequest, unit: RenderUnit, script: WinPath, destination: WinPath
) -> list[str]:
    """The command for one :class:`RenderUnit` of a prepared request."""
    return build_argv(
        script,
        request.map_plan.map_args,
        destination,
        tag_hvc1=request.tag_hvc1,
        creation_time=request.creation_time,
        faststart=request.options.faststart,
        loglevel=request.options.loglevel,
        extra_output_args=request.options.extra_output_args,
    )


def new_job_id() -> str:
    """A short UUID, embedded in every artefact belonging to one run."""
    return uuid.uuid4().hex[:12]


def write_unit_script(request: RenderRequest, unit: RenderUnit, job_id: str) -> WinPath:
    """Write this unit's concat script into the work dir beside its output."""
    work = work_dir_for(unit.output)
    header = (
        f"o2k render job {job_id}\n"
        f"unit {unit.index + 1} of {len(request.units)} -> {unit.output.name}\n"
        f"{len(unit.segments)} segment(s), {unit.planned_duration:.3f}s planned"
    )
    suffix = f"-{unit.index:02d}" if len(request.units) > 1 else ""
    return write_script(unit.segments, work, job_id, suffix=suffix, header=header)
