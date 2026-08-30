"""Two levels of grouping: chapters -> clip, clips -> session.

**Chapters -> clip is mandatory and mechanical.**  GoPro splits one continuous recording
into 4 GB chapters; ``GH010481``, ``GH020481``, ``GH030481`` are one thing.  Chapters must
be exactly ``1..N``.  A gap means a file is missing, and joining across it would silently
produce a video with a hole in it, so it is a hard error -- never a quiet join.

**Clips -> session is a proposal, never a decision.**  Verified from the user's own past
merges: they split a race day at *consecutive* clip numbers (0484 -> 0485) and merged
*across* the day's only numbering gap (missing 0482).  No heuristic can infer that.  What
this module does is:

* partition by :class:`~o2k.probe.CopySignature`, which is the hard constraint -- clips
  with different signatures cannot be stream-copied together at all;
* split on inter-clip time gaps, but **only** where ``creation_time`` passed
  :func:`~o2k.discover.assess_creation_times`;
* make :meth:`SessionSet.split` and :meth:`SessionSet.join` single cheap calls, so the UI
  can offer one keystroke either way.

Sessions are deliberately **not keyed on date**.  A 24 h race spans two date folders, and
the user's clip numbering runs straight through midnight, so adjacent groups on different
dates are proposed separately but flagged as a merge candidate.

Two library facts drive the compatibility model (see ``docs/ffmpeg-invariants.md``):

* geometry matching is **not** sufficient.  Four date folders hold clips that agree on
  codec and resolution but differ in extradata -- 2025-06-03 has two 5312x2988 hevc
  variants, 120 fps/Main and 60 fps/Main 10.  The extradata CRC32 is the real test, and
  it is already the primary field of ``CopySignature``.
* stream layout must be identical across a concat group, because the demuxer maps later
  files by index off the first.  Measured over the 394 real source files: ``gpmd`` sits at
  index 3 in 389, at index 2 in 2 (``GX010373``/``GX010374``, which have no audio track at
  all), and is absent from 3 -- and those 3 are precisely the broken chapters of clips
  0494 and 0500.  (The invariants doc's "35 absent" counted 32 files inside ``Proxies/``
  folders, which are not inputs.)  A layout difference that ``plan_stream_map`` can absorb
  by dropping telemetry group-wide is graded :data:`COPY_SAFE_WITH_LOSS` rather than
  incompatible -- clips 0494 and 0500 must still assemble.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from .discover import (
    ScanResult,
    SourceFile,
    TimeTrust,
    assess_creation_times,
    camera_slug,
    parse_creation_time,
)
from .probe import (
    CopySignature,
    MediaInfo,
    StreamMapError,
    StreamMapPlan,
    plan_stream_map,
)
from .winexec import WinPath

__all__ = [
    "COPY_SAFE_WITH_LOSS",
    "DEFAULT_GAP_SECONDS",
    "IDENTICAL",
    "INCOMPATIBLE",
    "Chapter",
    "Clip",
    "ClipSet",
    "Compatibility",
    "GroupingError",
    "IncompatibleGroupError",
    "MergeCandidate",
    "MissingChapterError",
    "Problem",
    "Resolution",
    "Session",
    "SessionSet",
    "build_clips",
    "compatibility",
    "effective_layout",
    "group",
    "propose_sessions",
]

log = logging.getLogger("o2k.grouping")

#: Inter-clip gap that proposes a session boundary.  20 minutes: long enough that a
#: between-heats break registers and a card swap does not, short enough that a lunch
#: break separates the morning and afternoon sessions.  Configurable, and only ever
#: consulted where ``creation_time`` is trustworthy.
DEFAULT_GAP_SECONDS = 20 * 60

#: Compatibility grades, ordered worst-last.
IDENTICAL = "identical"
"""Signatures are equal.  A stream copy joins these losslessly and completely."""

COPY_SAFE_WITH_LOSS = "copy-safe-with-loss"
"""Everything the codec cares about matches, but the stream *layout* differs in a way
``plan_stream_map`` can absorb by dropping telemetry group-wide.  The video and audio are
still a bit-exact copy; only ``gpmd`` is lost."""

INCOMPATIBLE = "incompatible"
"""A real difference -- codec, geometry, extradata, frame rate, audio params, or a layout
that cannot be mapped by index.  Stream copy is off the table."""


class GroupingError(RuntimeError):
    """Base class for grouping failures."""


class MissingChapterError(GroupingError):
    """Chapters of one clip are not ``1..N``.

    Never downgraded to a warning at assembly time: the concat would produce a file that
    looks fine and is missing minutes of footage in the middle.
    """

    def __init__(self, label: str, present: Sequence[int], missing: Sequence[int]) -> None:
        self.label = label
        self.present = tuple(present)
        self.missing = tuple(missing)
        super().__init__(
            f"{label}: chapters are not contiguous. Present "
            f"{', '.join(f'{c:02d}' for c in self.present)}; missing "
            f"{', '.join(f'{c:02d}' for c in self.missing)}. A missing chapter means a "
            "missing file, not a joinable gap."
        )


class IncompatibleGroupError(GroupingError):
    """A join was attempted across an unbridgeable signature difference."""

    def __init__(self, message: str, compat: Compatibility) -> None:
        self.compat = compat
        super().__init__(message)


# --------------------------------------------------------------------------------------
# problems
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Problem:
    """One structured finding, ready to render in the UI without re-deriving anything.

    Mirrors the shape of :class:`o2k.probe.MapIssue` on purpose, so a preflight panel can
    show both from one list.
    """

    code: str
    """``missing_chapter`` | ``chapter_signature_mismatch`` | ``chapter_layout_mismatch`` |
    ``unmappable`` | ``no_creation_time`` | ``untrusted_creation_time`` |
    ``date_boundary``."""

    severity: str
    """``"error"`` (this group cannot be rendered as-is) | ``"warning"`` | ``"info"``."""

    message: str
    """One line, already naming the files.  Safe to show verbatim."""

    where: str = ""
    """Human label of the clip or session it belongs to."""

    members: tuple[str, ...] = ()
    """Filenames responsible, in group order."""

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


# --------------------------------------------------------------------------------------
# chapters -> clip
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Chapter:
    """One file: what discovery found, plus what the probe said about it."""

    file: SourceFile
    info: MediaInfo

    @property
    def number(self) -> int:
        return self.file.chapter

    @property
    def path(self) -> WinPath:
        return self.file.path

    @property
    def filename(self) -> str:
        return self.file.filename

    @property
    def duration(self) -> float:
        """Video-stream duration where available.

        Preferred over ``format.duration``: the container length is skewed by AAC padding,
        the video track is exact, and these numbers are summed across a whole session.
        """
        if self.info.video is not None and self.info.video.duration is not None:
            return self.info.video.duration
        return self.info.duration or 0.0

    @property
    def started(self) -> dt.datetime | None:
        """``creation_time``.  A hint only -- see :class:`~o2k.discover.TimeTrust`."""
        return parse_creation_time(self.info.creation_time)


@dataclass(frozen=True, slots=True)
class Clip:
    """One continuous recording: chapters ``1..N`` of a single clip number.

    Chapters of a clip **always** merge.  If they disagree about stream layout -- as
    clips 0494 and 0500 do, where the final chapter lost its ``gpmd`` track -- the
    condition is surfaced in :attr:`problems` and :attr:`map_plan`, and telemetry is
    dropped for the whole clip.  Refusing to assemble is not an option: it is one
    recording, and the user cannot un-break a chapter that was written during a battery
    cut-out.
    """

    date: dt.date | None
    camera: str
    number: int
    chapters: tuple[Chapter, ...]
    signature: CopySignature
    """Clip-level signature, built from chapter 1 with :func:`effective_layout`
    substituted, so a clip whose chapters disagree is never mistaken for one that does
    not."""

    map_plan: StreamMapPlan | None
    """``-map`` set derived from **all** chapters.  ``None`` only when the chapters cannot
    be mapped by index at all (see :attr:`problems`).

    Its ``.issues`` are **already folded into** :attr:`problems`, relabelled with this
    clip's name.  Read ``map_plan`` for ``map_args``; do not display ``map_plan.issues``
    alongside :attr:`problems` or the user sees every warning twice."""

    problems: tuple[Problem, ...] = ()
    """The single display surface for everything wrong with this clip.

    A superset of ``map_plan.issues``: every issue is re-wrapped here with the clip label,
    plus the chapter-level checks that only grouping can see.  Consumers should render
    this and nothing else."""

    # -- identity -----------------------------------------------------------------------

    @property
    def key(self) -> tuple[dt.date | None, str, int]:
        return (self.date, self.camera, self.number)

    @property
    def label(self) -> str:
        return f"{self.date or 'undated'}/{self.camera or '(no camera)'} clip {self.number:04d}"

    @property
    def files(self) -> tuple[WinPath, ...]:
        return tuple(c.path for c in self.chapters)

    @property
    def filenames(self) -> tuple[str, ...]:
        return tuple(c.filename for c in self.chapters)

    # -- measurements -------------------------------------------------------------------

    @property
    def duration(self) -> float:
        return sum(c.duration for c in self.chapters)

    @property
    def size(self) -> int:
        return sum(c.file.size for c in self.chapters)

    @property
    def started(self) -> dt.datetime | None:
        return self.chapters[0].started

    @property
    def ended(self) -> dt.datetime | None:
        start = self.started
        return None if start is None else start + dt.timedelta(seconds=self.duration)

    @property
    def layout(self) -> tuple[str, ...]:
        return self.signature.stream_layout

    @property
    def has_gpmd(self) -> bool:
        return self.map_plan is not None and self.map_plan.has_gpmd

    @property
    def chapters_agree(self) -> bool:
        """False for clips 0494 and 0500: their final chapter has a different layout."""
        return len({c.info.stream_layout for c in self.chapters}) == 1

    @property
    def renderable(self) -> bool:
        return self.map_plan is not None and not any(p.is_error for p in self.problems)

    @property
    def errors(self) -> tuple[Problem, ...]:
        return tuple(p for p in self.problems if p.is_error)


def effective_layout(layouts: Sequence[tuple[str, ...]]) -> tuple[str, ...]:
    """The stream layout a concat group can actually rely on.

    The concat demuxer builds its stream list from the first file and maps every later
    file **by index**, so only the leading run of indices on which *all* members agree is
    meaningful.  Everything from the first disagreement onwards is unusable no matter what
    the first file happens to hold there.

    Clip 0494 -- ``('avc1','mp4a','tmcd','gpmd','fdsc')`` and
    ``('avc1','mp4a','tmcd','fdsc')`` -- reduces to ``('avc1','mp4a','tmcd')``, which is
    exactly the set that can be safely mapped, and exactly why telemetry is dropped there.
    """
    if not layouts:
        return ()
    first = layouts[0]
    out: list[str] = []
    for index, tag in enumerate(first):
        if all(len(other) > index and other[index] == tag for other in layouts[1:]):
            out.append(tag)
        else:
            break
    return tuple(out)


def _clip_signature(chapters: Sequence[Chapter]) -> CopySignature:
    base = CopySignature.from_media(chapters[0].info)
    return replace(base, stream_layout=effective_layout([c.info.stream_layout for c in chapters]))


def _chapter_problems(
    label: str, chapters: Sequence[Chapter]
) -> tuple[list[Problem], StreamMapPlan | None]:
    problems: list[Problem] = []
    names = tuple(c.filename for c in chapters)

    # Layout disagreement inside one clip: surfaced, never fatal.
    layouts = {c.info.stream_layout for c in chapters}
    if len(layouts) > 1:
        detail = "; ".join(f"{c.filename}={','.join(c.info.stream_layout)}" for c in chapters)
        problems.append(
            Problem(
                code="chapter_layout_mismatch",
                severity="warning",
                message=(
                    f"{label}: chapters of one recording do not share a stream layout "
                    f"({detail}). They still merge -- this is one continuous recording -- "
                    "but only the streams every chapter agrees on can be mapped."
                ),
                where=label,
                members=names,
            )
        )

    # Anything *other* than layout differing between chapters is a genuine mid-recording
    # encoder change: the copy would need two stsd entries.  Surfaced as an error, but the
    # clip is still assembled -- the user decides what to do about it.
    first = replace(CopySignature.from_media(chapters[0].info), stream_layout=())
    for chapter in chapters[1:]:
        other = replace(CopySignature.from_media(chapter.info), stream_layout=())
        diffs = first.differences(other)
        if diffs:
            problems.append(
                Problem(
                    code="chapter_signature_mismatch",
                    severity="error",
                    message=(
                        f"{label}: {chapter.filename} does not stream-copy against "
                        f"{chapters[0].filename}: {'; '.join(diffs)}. The encoder changed "
                        "mid-recording, so a lossless join is not possible."
                    ),
                    where=label,
                    members=(chapters[0].filename, chapter.filename),
                )
            )

    try:
        plan = plan_stream_map([c.info for c in chapters])
    except StreamMapError as exc:
        problems.append(
            Problem(
                code="unmappable",
                severity="error",
                message=f"{label}: {exc}",
                where=label,
                members=names,
            )
        )
        return problems, None

    for issue in plan.issues:
        # plan_stream_map already reports the layout mismatch; do not say it twice.
        if issue.code == "layout_mismatch" and len(layouts) > 1:
            continue
        problems.append(
            Problem(
                code=issue.code,
                severity=issue.severity,
                message=f"{label}: {issue.message}",
                where=label,
                members=issue.members,
            )
        )
    return problems, plan


@dataclass(frozen=True, slots=True)
class ClipSet:
    """The result of chapter grouping: the clips, plus everything that went wrong."""

    clips: tuple[Clip, ...]
    problems: tuple[Problem, ...] = ()
    broken: tuple[MissingChapterError, ...] = ()
    """Clip numbers whose chapters were not ``1..N``.  These are **excluded** from
    :attr:`clips`; they are files the user has to find, not a grouping decision."""

    def __iter__(self):
        return iter(self.clips)

    def __len__(self) -> int:
        return len(self.clips)

    @property
    def signatures(self) -> tuple[CopySignature, ...]:
        seen: dict[CopySignature, None] = {}
        for clip in self.clips:
            seen.setdefault(clip.signature, None)
        return tuple(seen)

    @property
    def errors(self) -> tuple[Problem, ...]:
        return tuple(p for p in self.problems if p.is_error)

    def by_key(self) -> dict[tuple[dt.date | None, str, int], Clip]:
        return {c.key: c for c in self.clips}


def build_clips(
    files: Sequence[SourceFile] | ScanResult,
    infos: Mapping[str, MediaInfo] | Iterable[MediaInfo],
    *,
    strict: bool = False,
) -> ClipSet:
    """Group discovered files into clips by ``(date, camera, clip number)``.

    ``infos`` is either a mapping of linux path -> :class:`~o2k.probe.MediaInfo` or any
    iterable of them (usually the return of ``probe.probe_many``).

    Chapters must be exactly ``1..N``.  With ``strict=True`` a gap raises
    :class:`MissingChapterError` immediately; otherwise the clip is dropped from
    :attr:`ClipSet.clips` and recorded in :attr:`ClipSet.broken`, so one missing file on a
    45-session library does not hide the other 44.  Either way it is never joined.
    """
    source = files.files if isinstance(files, ScanResult) else tuple(files)
    lookup = (
        dict(infos)
        if isinstance(infos, Mapping)
        else {info.path.linux: info for info in infos}
    )

    buckets: dict[tuple[dt.date | None, str, int], list[SourceFile]] = {}
    for f in source:
        buckets.setdefault(f.clip_key, []).append(f)

    clips: list[Clip] = []
    problems: list[Problem] = []
    broken: list[MissingChapterError] = []

    for key in sorted(buckets, key=lambda k: (k[0] is None, k[0] or dt.date.min, k[1], k[2])):
        date, camera, number = key
        group = sorted(buckets[key], key=lambda f: f.chapter)
        label = f"{date or 'undated'}/{camera or '(no camera)'} clip {number:04d}"

        present = [f.chapter for f in group]
        missing = [n for n in range(1, (max(present) if present else 0) + 1) if n not in present]
        duplicates = sorted({n for n in present if present.count(n) > 1})
        if duplicates:  # pragma: no cover - impossible from one directory
            raise GroupingError(
                f"{label}: chapter(s) {duplicates} appear more than once; "
                "two files claim the same position in one recording"
            )
        if missing:
            error = MissingChapterError(label, present, missing)
            if strict:
                raise error
            broken.append(error)
            problems.append(
                Problem(
                    code="missing_chapter",
                    severity="error",
                    message=str(error),
                    where=label,
                    members=tuple(f.filename for f in group),
                )
            )
            continue

        missing_probe = [f.filename for f in group if f.path.linux not in lookup]
        if missing_probe:
            problems.append(
                Problem(
                    code="unprobed",
                    severity="error",
                    message=f"{label}: no probe result for {', '.join(missing_probe)}",
                    where=label,
                    members=tuple(missing_probe),
                )
            )
            continue

        chapters = tuple(Chapter(file=f, info=lookup[f.path.linux]) for f in group)
        clip_problems, plan = _chapter_problems(label, chapters)
        problems.extend(clip_problems)
        clips.append(
            Clip(
                date=date,
                camera=camera,
                number=number,
                chapters=chapters,
                signature=_clip_signature(chapters),
                map_plan=plan,
                problems=tuple(clip_problems),
            )
        )

    return ClipSet(clips=tuple(clips), problems=tuple(problems), broken=tuple(broken))


# --------------------------------------------------------------------------------------
# compatibility
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Resolution:
    """One option offered when a group is not copy-compatible.  Never auto-applied."""

    action: str
    """``"split-by-signature"`` | ``"reencode-minority"`` | ``"abort"``."""

    label: str
    detail: str
    default: bool = False
    lossy: bool = False
    cost: str = ""


@dataclass(frozen=True, slots=True)
class Compatibility:
    """Whether a set of clips can be stream-copied into one output, and why not."""

    grade: str
    """:data:`IDENTICAL` | :data:`COPY_SAFE_WITH_LOSS` | :data:`INCOMPATIBLE`."""

    reasons: tuple[str, ...] = ()
    """Human-readable differences, from ``CopySignature.differences``."""

    signature_counts: tuple[tuple[CopySignature, int], int] | tuple = ()
    """``(signature, n_clips)`` pairs, most common first.  Drives ``reencode-minority``."""

    telemetry_lost: bool = False
    blocker: str = ""
    """Set when ``plan_stream_map`` refused outright."""

    @property
    def ok(self) -> bool:
        """True when a stream copy is possible at all -- possibly minus telemetry."""
        return self.grade != INCOMPATIBLE

    @property
    def lossless(self) -> bool:
        return self.grade == IDENTICAL

    def resolutions(self) -> tuple[Resolution, ...]:
        """The three choices, in the order they should be offered.

        Never picked automatically: which one is right depends on how much the user
        cares about this particular footage, and that is not inferable.
        """
        if self.ok:
            return ()
        groups = len(self.signature_counts)
        minority = sum(n for _sig, n in self.signature_counts[1:])
        return (
            Resolution(
                action="split-by-signature",
                label=f"Split into {groups} session(s), one per stream-copy signature",
                detail=(
                    "Lossless and fast: every output is a pure stream copy. You get "
                    f"{groups} files instead of one."
                ),
                default=True,
                cost="minutes (copy only)",
            ),
            Resolution(
                action="reencode-minority",
                label=f"Re-encode the {minority} odd clip(s) to match the majority",
                detail=(
                    "Produces one file, but the re-encoded clips are no longer a bit-exact "
                    "copy and the telemetry timing has to be rebuilt. Chosen only "
                    "deliberately."
                ),
                lossy=True,
                cost="hours",
            ),
            Resolution(
                action="abort",
                label="Leave this group alone",
                detail="Nothing is written. Reconsider the session boundaries by hand.",
                cost="none",
            ),
        )


def compatibility(clips: Sequence[Clip]) -> Compatibility:
    """Grade a candidate group.

    ``IDENTICAL`` -> signatures are equal.
    ``COPY_SAFE_WITH_LOSS`` -> only :attr:`CopySignature.stream_layout` differs and
    :func:`~o2k.probe.plan_stream_map` can still map by index; the video and audio remain
    a bit-exact copy and only ``gpmd`` is dropped.
    ``INCOMPATIBLE`` -> anything else.
    """
    if len(clips) <= 1:
        return Compatibility(grade=IDENTICAL)

    counts: dict[CopySignature, int] = {}
    for clip in clips:
        counts[clip.signature] = counts.get(clip.signature, 0) + 1
    ordered = tuple(sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0]))))

    if len(counts) == 1:
        return Compatibility(grade=IDENTICAL, signature_counts=ordered)

    first = clips[0].signature
    # Ignore layout for a moment: is everything the *codec* cares about equal?
    codec_reasons: list[str] = []
    bare = replace(first, stream_layout=())
    for clip in clips[1:]:
        diffs = bare.differences(replace(clip.signature, stream_layout=()))
        for d in diffs:
            entry = f"{clips[0].label} vs {clip.label}: {d}"
            if entry not in codec_reasons:
                codec_reasons.append(entry)

    layout_reasons = [
        f"{c.label}: stream layout {','.join(c.layout) or '(none)'}"
        for c in clips
        if c.signature.stream_layout != first.stream_layout
    ]

    if codec_reasons:
        return Compatibility(
            grade=INCOMPATIBLE,
            reasons=tuple(codec_reasons + layout_reasons),
            signature_counts=ordered,
        )

    # Only the layout differs.  Ask the mapper whether it can still be mapped by index.
    members = [ch.info for clip in clips for ch in clip.chapters]
    try:
        plan = plan_stream_map(members)
    except StreamMapError as exc:
        return Compatibility(
            grade=INCOMPATIBLE,
            reasons=tuple(layout_reasons),
            signature_counts=ordered,
            blocker=str(exc),
        )
    return Compatibility(
        grade=COPY_SAFE_WITH_LOSS,
        reasons=tuple(layout_reasons),
        signature_counts=ordered,
        telemetry_lost=plan.gpmd_dropped,
    )


# --------------------------------------------------------------------------------------
# clips -> session
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Session:
    """A proposed group of clips that will become one output file.

    Not keyed on date: :attr:`dates` may hold two entries for a 24 h race.
    """

    id: str
    clips: tuple[Clip, ...]
    problems: tuple[Problem, ...] = ()
    reason: str = ""
    """Why this boundary was proposed -- shown next to the split so the user can judge it."""

    def __iter__(self):
        return iter(self.clips)

    def __len__(self) -> int:
        return len(self.clips)

    # -- identity -----------------------------------------------------------------------

    @property
    def dates(self) -> tuple[dt.date, ...]:
        return tuple(sorted({c.date for c in self.clips if c.date is not None}))

    @property
    def date(self) -> dt.date | None:
        """First date.  Only for naming -- a session may legitimately span two."""
        dates = self.dates
        return dates[0] if dates else None

    @property
    def camera(self) -> str:
        return self.clips[0].camera if self.clips else ""

    @property
    def cameras(self) -> tuple[str, ...]:
        return tuple(sorted({c.camera for c in self.clips}))

    @property
    def clip_numbers(self) -> tuple[int, ...]:
        return tuple(c.number for c in self.clips)

    @property
    def label(self) -> str:
        numbers = self.clip_numbers
        span = (
            f"clip {numbers[0]:04d}"
            if len(numbers) == 1
            else f"clips {numbers[0]:04d}-{numbers[-1]:04d}"
        )
        dates = "/".join(d.isoformat() for d in self.dates) or "undated"
        return f"{dates} {self.camera} {span}"

    @property
    def suggested_name(self) -> str:
        """``2025-11-04_HERO13-Black-2``.  ``project.py`` turns this into a filename."""
        date = self.date.isoformat() if self.date else "undated"
        return f"{date}_{camera_slug(self.camera)}"

    # -- measurements -------------------------------------------------------------------

    @property
    def files(self) -> tuple[WinPath, ...]:
        return tuple(p for c in self.clips for p in c.files)

    @property
    def members(self) -> tuple[Chapter, ...]:
        """Every chapter of every clip, in render order."""
        return tuple(ch for c in self.clips for ch in c.chapters)

    @property
    def duration(self) -> float:
        return sum(c.duration for c in self.clips)

    @property
    def size(self) -> int:
        return sum(c.size for c in self.clips)

    @property
    def signature(self) -> CopySignature | None:
        return self.clips[0].signature if self.clips else None

    @property
    def compatibility(self) -> Compatibility:
        return compatibility(self.clips)

    @property
    def map_plan(self) -> StreamMapPlan | None:
        """``-map`` set for the whole session, derived from every chapter of every clip."""
        members = [ch.info for ch in self.members]
        if not members:
            return None
        try:
            return plan_stream_map(members)
        except StreamMapError as exc:
            log.warning("%s: %s", self.label, exc)
            return None

    @property
    def has_gpmd(self) -> bool:
        plan = self.map_plan
        return plan is not None and plan.has_gpmd

    @property
    def all_problems(self) -> tuple[Problem, ...]:
        return tuple(p for c in self.clips for p in c.problems) + self.problems

    @property
    def errors(self) -> tuple[Problem, ...]:
        return tuple(p for p in self.all_problems if p.is_error)

    @property
    def renderable(self) -> bool:
        return bool(self.clips) and self.map_plan is not None and not self.errors

    # -- operations ---------------------------------------------------------------------

    def split(self, index: int) -> tuple[Session, Session]:
        """Break in two before clip ``index``.  Cheap, and the only splitting primitive.

        ``index`` is a position in :attr:`clips`, so the UI can hand back exactly the
        boundary the user clicked.
        """
        if not 0 < index < len(self.clips):
            raise GroupingError(
                f"{self.label}: cannot split at position {index}; "
                f"valid positions are 1..{len(self.clips) - 1}"
            )
        left = replace(self, clips=self.clips[:index], reason="split by hand")
        right = replace(self, clips=self.clips[index:], reason="split by hand")
        return (_renamed(left), _renamed(right))

    def split_before_clip(self, number: int) -> tuple[Session, Session]:
        """Split before the clip with this GoPro clip *number* (e.g. ``485``)."""
        for index, clip in enumerate(self.clips):
            if clip.number == number:
                return self.split(index)
        raise GroupingError(f"{self.label}: no clip {number:04d} in this session")

    def join(self, other: Session, *, allow_incompatible: bool = False) -> Session:
        """Merge ``other`` onto the end of this session.

        Refuses an :data:`INCOMPATIBLE` join unless explicitly overridden, and the
        exception carries the :class:`Compatibility` so the caller can present its
        :meth:`Compatibility.resolutions` rather than inventing its own.
        """
        merged = self.clips + other.clips
        compat = compatibility(merged)
        if compat.grade == INCOMPATIBLE and not allow_incompatible:
            raise IncompatibleGroupError(
                f"{self.label} + {other.label} cannot be stream-copied together: "
                + ("; ".join(compat.reasons) or compat.blocker),
                compat,
            )
        problems: list[Problem] = []
        if compat.grade == COPY_SAFE_WITH_LOSS:
            problems.append(
                Problem(
                    code="chapter_layout_mismatch",
                    severity="warning",
                    message=(
                        f"{self.label} + {other.label}: the two groups do not share a "
                        "stream layout, so telemetry is dropped for the merged output. "
                        "Video and audio are still a bit-exact copy."
                    ),
                    where=self.label,
                )
            )
        return _renamed(
            replace(self, clips=merged, problems=tuple(problems), reason="joined by hand")
        )


def _renamed(session: Session) -> Session:
    return replace(session, id=_session_id(session.clips))


def _session_id(clips: Sequence[Clip]) -> str:
    if not clips:
        return "empty"
    first = clips[0]
    date = first.date.isoformat() if first.date else "undated"
    return f"{date}_{camera_slug(first.camera)}_{first.number:04d}"


@dataclass(frozen=True, slots=True)
class MergeCandidate:
    """Two adjacent sessions that *could* be joined, and why they were not.

    Emitted rather than acted on.  The date-boundary case is the important one: the user's
    clip numbering runs straight through midnight on a 24 h race, so a session genuinely
    spanning two date folders is normal -- but so is two separate race days, and nothing
    in the files distinguishes them.
    """

    left: str
    right: str
    grade: str
    reason: str
    clips_consecutive: bool
    gap_seconds: float | None = None

    @property
    def strong(self) -> bool:
        """Consecutive clip numbers across the boundary: as good a hint as exists."""
        return self.clips_consecutive and self.grade != INCOMPATIBLE


@dataclass(frozen=True, slots=True)
class SessionSet:
    """The proposal.  Every operation on it is cheap and returns a new set."""

    sessions: tuple[Session, ...]
    clips: ClipSet
    candidates: tuple[MergeCandidate, ...] = ()
    trust: Mapping[tuple[dt.date | None, str], TimeTrust] | None = None
    gap_seconds: float = DEFAULT_GAP_SECONDS

    def __iter__(self):
        return iter(self.sessions)

    def __len__(self) -> int:
        return len(self.sessions)

    def __getitem__(self, key: int | str) -> Session:
        if isinstance(key, int):
            return self.sessions[key]
        for session in self.sessions:
            if session.id == key:
                return session
        raise KeyError(key)

    @property
    def signatures(self) -> tuple[CopySignature, ...]:
        return self.clips.signatures

    @property
    def problems(self) -> tuple[Problem, ...]:
        return self.clips.problems + tuple(p for s in self.sessions for p in s.problems)

    def index_of(self, session_id: str) -> int:
        for index, session in enumerate(self.sessions):
            if session.id == session_id:
                return index
        raise KeyError(session_id)

    def split(self, session_id: str, at: int) -> SessionSet:
        """Split one session in two.  One call, no re-scan, no re-probe."""
        index = self.index_of(session_id)
        left, right = self.sessions[index].split(at)
        return replace(
            self, sessions=(*self.sessions[:index], left, right, *self.sessions[index + 1:])
        )

    def join(self, first_id: str, second_id: str, *, allow_incompatible: bool = False) -> SessionSet:
        """Join two sessions.  They need not be adjacent, but order is preserved."""
        i, j = sorted((self.index_of(first_id), self.index_of(second_id)))
        merged = self.sessions[i].join(self.sessions[j], allow_incompatible=allow_incompatible)
        rest = [s for k, s in enumerate(self.sessions) if k not in (i, j)]
        return replace(self, sessions=tuple([*rest[:i], merged, *rest[i:]]))

    def summary(self) -> str:
        lines = [
            f"{len(self.sessions)} session(s), {len(self.clips)} clip(s), "
            f"{len(self.signatures)} distinct copy signature(s)"
        ]
        for session in self.sessions:
            flag = "" if session.renderable else "  [!]"
            lines.append(
                f"  {session.id:34s} {len(session.clips):3d} clip(s)  "
                f"{session.duration / 60:7.1f} min  {session.reason}{flag}"
            )
        return "\n".join(lines)


def propose_sessions(
    clips: ClipSet | Sequence[Clip],
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
    trust: Mapping[tuple[dt.date | None, str], TimeTrust] | None = None,
    split_on_date: bool = True,
) -> SessionSet:
    """Propose session boundaries.  **A proposal, not a decision.**

    Boundaries are placed where continuing would be *wrong*, plus one heuristic that is
    explicitly labelled as such:

    * a different camera -- two physical cameras are never one output;
    * a different :class:`~o2k.probe.CopySignature` -- a stream copy is impossible;
    * a date-folder change (``split_on_date``), which is emitted as a
      :class:`MergeCandidate` because a 24 h race legitimately spans two;
    * an inter-clip gap over ``gap_seconds`` -- **only** where ``creation_time`` is
      trustworthy for both folders.  The HERO8 never qualifies, and that is correct: it
      stamps distinct clips identically.

    Nothing here looks at clip *numbering* to place a boundary.  The user has split at
    consecutive numbers and joined across a numbering gap; the numbers carry no signal.
    """
    clip_set = clips if isinstance(clips, ClipSet) else ClipSet(clips=tuple(clips))
    ordered = list(clip_set.clips)
    if not ordered:
        return SessionSet(sessions=(), clips=clip_set, gap_seconds=gap_seconds)

    groups: list[list[Clip]] = [[ordered[0]]]
    reasons: list[str] = ["start of scan"]
    candidates: list[MergeCandidate] = []

    for previous, current in zip(ordered, ordered[1:], strict=False):
        boundary, reason, grade, gap = _boundary_between(
            previous, current, gap_seconds=gap_seconds, trust=trust, split_on_date=split_on_date
        )
        if not boundary:
            groups[-1].append(current)
            continue
        groups.append([current])
        reasons.append(reason)
        if grade != INCOMPATIBLE:
            candidates.append(
                MergeCandidate(
                    left=_session_id(groups[-2]),
                    right=_session_id(groups[-1]),
                    grade=grade,
                    reason=reason,
                    clips_consecutive=current.number == previous.number + 1,
                    gap_seconds=gap,
                )
            )

    sessions = tuple(
        Session(id=_session_id(g), clips=tuple(g), reason=r)
        for g, r in zip(groups, reasons, strict=True)
    )
    sessions = _disambiguate(sessions)
    return SessionSet(
        sessions=sessions,
        clips=clip_set,
        candidates=tuple(candidates),
        trust=trust,
        gap_seconds=gap_seconds,
    )


def _boundary_between(
    previous: Clip,
    current: Clip,
    *,
    gap_seconds: float,
    trust: Mapping[tuple[dt.date | None, str], TimeTrust] | None,
    split_on_date: bool,
) -> tuple[bool, str, str, float | None]:
    """``(is_boundary, reason, compatibility_grade, gap_seconds_or_None)``."""
    grade = compatibility([previous, current]).grade

    if previous.camera != current.camera:
        return (True, f"different camera ({previous.camera!r} -> {current.camera!r})", INCOMPATIBLE, None)

    if grade == INCOMPATIBLE:
        diffs = compatibility([previous, current]).reasons
        return (True, f"not stream-copy compatible: {'; '.join(diffs[:2])}", INCOMPATIBLE, None)

    if grade == COPY_SAFE_WITH_LOSS:
        return (
            True,
            "stream layout differs (joining is possible but drops telemetry group-wide)",
            grade,
            None,
        )

    gap = _gap_between(previous, current, trust=trust)
    if gap is not None and gap > gap_seconds:
        return (True, f"{gap / 60:.0f} min gap between recordings", grade, gap)

    if split_on_date and previous.date != current.date:
        return (
            True,
            f"date folder changes ({previous.date} -> {current.date}); "
            "a 24 h race can span both, so this is offered as a merge candidate",
            grade,
            gap,
        )

    return (False, "", grade, gap)


def _gap_between(
    previous: Clip,
    current: Clip,
    *,
    trust: Mapping[tuple[dt.date | None, str], TimeTrust] | None,
) -> float | None:
    """Seconds between the end of ``previous`` and the start of ``current``.

    ``None`` whenever ``creation_time`` cannot be trusted for either folder -- which is
    every HERO8 folder in this library.  Returning ``None`` rather than a number is the
    point: a fabricated gap would propose a session boundary out of nothing.
    """
    if trust is None:
        return None
    for clip in (previous, current):
        verdict = trust.get((clip.date, clip.camera))
        if verdict is None or not verdict.trusted:
            return None
    end, start = previous.ended, current.started
    if end is None or start is None:
        return None
    return (start - end).total_seconds()


def _disambiguate(sessions: Sequence[Session]) -> tuple[Session, ...]:
    """Session ids already carry the first clip number, so collisions cannot happen --
    but a defensive suffix costs nothing and keeps ids usable as filenames."""
    seen: dict[str, int] = {}
    out: list[Session] = []
    for session in sessions:
        base = session.id
        count = seen.get(base, 0)
        seen[base] = count + 1
        out.append(session if count == 0 else replace(session, id=f"{base}-{count + 1}"))
    return tuple(out)


# --------------------------------------------------------------------------------------
# convenience
# --------------------------------------------------------------------------------------


def group(
    scan: ScanResult,
    infos: Mapping[str, MediaInfo] | Iterable[MediaInfo],
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
    split_on_date: bool = True,
) -> SessionSet:
    """Scan result + probes -> proposed sessions, with ``creation_time`` assessed."""
    lookup = (
        dict(infos)
        if isinstance(infos, Mapping)
        else {info.path.linux: info for info in infos}
    )
    trust = assess_creation_times(scan.files, lookup)
    clips = build_clips(scan, lookup)
    return propose_sessions(
        clips, gap_seconds=gap_seconds, trust=trust, split_on_date=split_on_date
    )
