"""The ``.o2k.toml`` project file: one per session, next to the intended output.

The project file is the *only* thing that persists the user's editing intent, and it is
meant to be read and hand-edited.  Four decisions shape everything here.

**Comments survive round trips.**  The user annotates cut regions -- ``# waiting on
grid``, ``# Bruno spins here`` -- and the UI rewrites the file after every edit.  A
rewrite that ate those annotations would be worse than no file at all, so this module
edits a live ``tomlkit`` document *in place* rather than serialising a fresh one from
Python objects.  :class:`Cut` and :class:`Member` are views onto their own TOML tables;
moving, editing or reordering them carries their trivia along.  Only deleting a cut
deletes its comment, which is what deleting a cut means.

One measured tomlkit detail shapes the API: a comment on its own line above a
``[[cuts]]`` header parses into the **preceding** table's body, not the following one.
Reordering tables therefore moves such comments to a different neighbour.  So cuts are
appended in file order and never silently re-sorted -- :meth:`Project.sort_cuts` exists
but is an explicit act, and :meth:`Project.cuts_in_time_order` gives a sorted *view*
without rewriting anything.

**Cut regions are stored unsnapped.**  They live in virtual-timeline coordinates -- the
concatenated session, not any one file -- exactly as the user drew them.  Keyframe
snapping happens at render time (``inpoint`` must snap *up* to a probed keyframe, see
``docs/ffmpeg-invariants.md`` #3) and is *displayed*, never written back.  Writing the
snapped value back would fossilise today's snapping policy into the user's intent, and
would silently move every cut if a source file were ever re-encoded.

**Redundancy on purpose.**  Each member records ``offset`` *and* ``duration`` even though
either can be derived from the other.  The file is meant to be readable: "where does clip
0485 start in the timeline?" should be answerable by eye, and the UI should not have to
recompute a prefix sum to draw a ruler.  The chain is verified on load and repaired with a
warning rather than trusted blindly.

**Staleness is an ``os.stat``, not a probe.**  ``size`` and ``mtime_ns`` per member make
opening a project instant even for a 45 GB session.  A member whose stat has changed is a
warning; a member that has *vanished* marks the project broken and names exactly which cut
regions fall in its span -- never silently dropped, because a cut list that quietly
renumbers itself is how a user loses an afternoon's work.

The file stays a few KB and diffs cleanly: no keyframe indexes, no thumbnails, no probe
dumps.  Those belong in the cache.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

import tomlkit
from tomlkit import TOMLDocument, comment, document, nl, table
from tomlkit.items import AoT, Table, Whitespace

from .winexec import WinPath

__all__ = [
    "EDITS_DIRNAME",
    "PROJECT_SUFFIX",
    "PROJECT_VERSION",
    "BrokenProjectError",
    "Cut",
    "Member",
    "Project",
    "ProjectError",
    "StaleReport",
    "edits_dir",
    "format_timestamp",
    "load_all",
    "output_path_for",
    "parse_timestamp",
    "project_path_for",
    "quantise",
    "safe_name",
]

log = logging.getLogger("o2k.project")

#: Schema version written into every file.  Bump only for an incompatible change.
PROJECT_VERSION = 1

#: ``<name>.o2k.toml`` sits beside ``<name>.MP4``.
PROJECT_SUFFIX = ".o2k.toml"

#: Output folder, relative to the library root.  Settled: outputs never go in a source
#: folder, so discovery can never mistake one for an input.  Overridable per call and via
#: ``$O2K_EDITS_DIR``.
EDITS_DIRNAME = "edits"

ENV_EDITS_DIR = "O2K_EDITS_DIR"

#: The file is written at millisecond resolution, so every duration and offset held in
#: memory is quantised to a millisecond too (:func:`quantise`).  Without that, the offset
#: chain recomputed from float durations disagrees with the ms-rounded values on disk by
#: a millisecond per member and every single load reports a spurious "repair".
#: The tolerance is a shade over one millisecond: a genuine mis-edit is orders of
#: magnitude larger, and a rounding artefact must never look like corruption.
_CHAIN_TOLERANCE = 0.0011

_TIMESTAMP_RE = re.compile(
    r"^(?:(?P<h>\d+):)?(?:(?P<m>\d{1,2}):)?(?P<s>\d{1,2})(?:[.,](?P<frac>\d{1,9}))?$"
)


class ProjectError(RuntimeError):
    """A project file could not be read, understood, or written."""


class BrokenProjectError(ProjectError):
    """A project references a member that is no longer on disk."""


# --------------------------------------------------------------------------------------
# timestamps
# --------------------------------------------------------------------------------------


def quantise(seconds: float) -> float:
    """Round to the millisecond the file is written at.

    Applied to every duration and offset as it enters the model, so that what is in
    memory and what is on disk are the same number and a save/load cycle is a fixed point
    for the arithmetic as well as for the text.
    """
    return round(float(seconds), 3)


def format_timestamp(seconds: float) -> str:
    """``4821.5`` -> ``"01:20:21.500"``.

    Always ``HH:MM:SS.mmm`` -- fixed width, so a column of them lines up in the file and
    sorts lexicographically the same way it sorts numerically.
    """
    if seconds is None:  # pragma: no cover - defensive
        raise ProjectError("cannot format a null timestamp")
    if not math.isfinite(seconds):
        raise ProjectError(f"not a finite timestamp: {seconds!r}")
    sign = "-" if seconds < 0 else ""
    total_ms = round(abs(seconds) * 1000)
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{sign}{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def parse_timestamp(value: object) -> float:
    """Accept ``"01:20:21.500"``, ``"20:21.5"``, ``"21"``, ``4821.5`` or ``4821``.

    Bare seconds are accepted on input on purpose: typing ``90`` is faster than typing
    ``00:01:30.000``, and the file is normalised to the long form on the next save.
    """
    if isinstance(value, bool):  # bool is an int; refuse it explicitly
        raise ProjectError(f"not a timestamp: {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    text = str(value).strip()
    if not text:
        raise ProjectError("empty timestamp")
    negative = text.startswith("-")
    if negative:
        text = text[1:].strip()
    match = _TIMESTAMP_RE.match(text)
    if match is None:
        raise ProjectError(
            f"cannot parse timestamp {value!r}; expected HH:MM:SS.mmm or a number of seconds"
        )
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m") or 0)
    # "20:21" means 20 minutes 21 seconds, not 20 hours 21 minutes.
    if match.group("h") and not match.group("m"):
        hours, minutes = 0, int(match.group("h"))
    seconds = int(match.group("s"))
    frac = match.group("frac") or ""
    fraction = float(f"0.{frac}") if frac else 0.0
    total = hours * 3600 + minutes * 60 + seconds + fraction
    return -total if negative else total


# --------------------------------------------------------------------------------------
# output location
# --------------------------------------------------------------------------------------


def safe_name(name: str) -> str:
    """Make a stem safe on both sides of the WSL/Windows boundary.

    Camera folders in this library contain spaces, ``|`` (U+FF5C) and emoji; a Windows
    filename may contain none of ``<>:"/\\|?*``.
    """
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", name)
    cleaned = re.sub(r"\s+", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-. ")
    return cleaned or "session"


def edits_dir(
    library_root: WinPath | str | os.PathLike[str], *, dirname: str | None = None
) -> WinPath:
    """``<library_root>/edits``.

    Settled product decision: outputs live in one folder under the library root, never
    beside their sources.  Two reasons, both load-bearing -- discovery can then never
    mistake an output for an input, and the irreplaceable source folders are never
    written to.  Configurable per call, or globally via ``$O2K_EDITS_DIR`` (which may be
    an absolute path pointing off the library entirely).
    """
    name = dirname or os.environ.get(ENV_EDITS_DIR) or EDITS_DIRNAME
    if os.path.isabs(name) or re.match(r"^[A-Za-z]:[\\/]", name):
        return WinPath.of(name)
    return WinPath.of(library_root) / name


def output_path_for(
    name: str,
    library_root: WinPath | str | os.PathLike[str],
    *,
    dirname: str | None = None,
    suffix: str = ".MP4",
) -> WinPath:
    """``/mnt/d/VideoMaking/GoPro/edits/2025-11-04_HERO13-Black-2.MP4``."""
    return edits_dir(library_root, dirname=dirname) / f"{safe_name(name)}{suffix}"


def project_path_for(output: WinPath | str | os.PathLike[str]) -> WinPath:
    """``<output stem>.o2k.toml``, beside the output."""
    wp = WinPath.of(output)
    return wp.with_name(f"{wp.stem}{PROJECT_SUFFIX}")


# --------------------------------------------------------------------------------------
# members and cuts -- views onto their own TOML tables
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class Member:
    """One source file in the session, in render order.

    ``offset`` is absolute in the virtual timeline and ``duration`` is this file's own
    length.  Both are written; the chain is verified on load.
    """

    path: WinPath
    duration: float
    offset: float = 0.0
    size: int | None = None
    mtime_ns: int | None = None
    clip: int | None = None
    chapter: int | None = None
    _table: Table | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Quantise on the way in: the file has millisecond resolution, so the model must
        # too, or the offset chain "repairs" itself by 1 ms on every load.
        self.duration = quantise(self.duration)
        self.offset = quantise(self.offset)

    @property
    def end(self) -> float:
        return quantise(self.offset + self.duration)

    @property
    def name(self) -> str:
        return self.path.name

    def contains(self, when: float) -> bool:
        return self.offset <= when < self.end

    def exists(self) -> bool:
        return self.path.is_file()

    def stat_state(self) -> tuple[bool, int | None, int | None]:
        """``(exists, size, mtime_ns)`` from a single ``os.stat``.  Never a probe."""
        try:
            st = os.stat(self.path.linux)
        except OSError:
            return (False, None, None)
        return (True, st.st_size, st.st_mtime_ns)

    def refresh_stat(self) -> None:
        """Adopt the on-disk size/mtime as the new baseline."""
        exists, size, mtime = self.stat_state()
        if exists:
            self.size, self.mtime_ns = size, mtime


@dataclass(slots=True)
class Cut:
    """A region of the virtual timeline, in **unsnapped** seconds.

    ``kind="drop"`` (the default) removes the region -- the dead time between stints that
    this tool exists to delete.  ``kind="keep"`` marks a region to preserve, for the
    occasional session where listing the good parts is shorter than listing the bad.

    Comments the user wrote above or after this entry live on :attr:`_table` and survive
    every rewrite.
    """

    start: float
    end: float
    kind: str = "drop"
    label: str = ""
    _table: Table | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.start = quantise(self.start)
        self.end = quantise(self.end)
        if self.end < self.start:
            raise ProjectError(
                f"cut ends before it starts: {format_timestamp(self.start)} -> "
                f"{format_timestamp(self.end)}"
            )
        if self.kind not in ("drop", "keep"):
            raise ProjectError(f"unknown cut kind {self.kind!r}; expected 'drop' or 'keep'")

    @property
    def duration(self) -> float:
        return self.end - self.start

    def overlaps(self, start: float, end: float) -> bool:
        return self.start < end and start < self.end

    def __str__(self) -> str:  # pragma: no cover - display only
        span = f"{format_timestamp(self.start)} -> {format_timestamp(self.end)}"
        return f"{self.kind} {span}" + (f"  # {self.label}" if self.label else "")


# --------------------------------------------------------------------------------------
# staleness
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StaleReport:
    """Result of :meth:`Project.check` -- one ``os.stat`` per member, no ffprobe."""

    missing: tuple[Member, ...] = ()
    """Members no longer on disk.  Any entry here makes the project **broken**."""

    changed: tuple[Member, ...] = ()
    """Members whose size or mtime moved.  Offsets may now be wrong."""

    affected_cuts: tuple[Cut, ...] = ()
    """Cut regions overlapping the span of a missing member.  Named rather than dropped:
    the user needs to know which of their decisions are now unanchored."""

    @property
    def ok(self) -> bool:
        return not self.missing and not self.changed

    @property
    def broken(self) -> bool:
        return bool(self.missing)

    def describe(self) -> str:
        if self.ok:
            return "all members present and unchanged"
        lines: list[str] = []
        if self.missing:
            lines.append(f"{len(self.missing)} member(s) missing:")
            lines += [f"  - {m.path.linux}" for m in self.missing]
        if self.affected_cuts:
            lines.append(f"{len(self.affected_cuts)} cut region(s) fall in the missing span:")
            lines += [f"  - {c}" for c in self.affected_cuts]
        if self.changed:
            lines.append(f"{len(self.changed)} member(s) changed on disk:")
            lines += [f"  - {m.path.linux}" for m in self.changed]
        return "\n".join(lines)


# --------------------------------------------------------------------------------------
# the project
# --------------------------------------------------------------------------------------

_HEADER = (
    "o2k project file. Hand-editable: comments here are preserved across every rewrite.",
    "Timestamps are HH:MM:SS.mmm; a bare number of seconds is also accepted on input.",
    "Cut regions are virtual-timeline coordinates and are stored UNSNAPPED --",
    "keyframe snapping happens at render time and is never written back.",
)


class Project:
    """One session's editing intent, backed by a live ``tomlkit`` document.

    Construct with :meth:`for_session` (or the constructor) and persist with
    :meth:`save`; reopen with :meth:`load`.  Every mutation goes through the Python
    objects, and :meth:`save` reconciles them into the document it loaded, so a hand-added
    comment is still there afterwards.
    """

    def __init__(
        self,
        *,
        name: str,
        output: WinPath | str | os.PathLike[str],
        members: Sequence[Member] = (),
        cuts: Sequence[Cut] = (),
        source_kind: str = "library",
        camera: str = "",
        dates: Sequence[dt.date] = (),
        clips: Sequence[int] = (),
        created: dt.datetime | None = None,
        path: WinPath | None = None,
        doc: TOMLDocument | None = None,
        warnings: Sequence[str] = (),
    ) -> None:
        self.name = name
        self.output = WinPath.of(output)
        self.members: list[Member] = list(members)
        self.cuts: list[Cut] = list(cuts)
        self.source_kind = source_kind
        self.camera = camera
        self.dates: list[dt.date] = list(dates)
        self.clips: list[int] = list(clips)
        self.created = created or dt.datetime.now().replace(microsecond=0)
        self.path = path if path is not None else project_path_for(self.output)
        self.warnings: list[str] = list(warnings)
        self._doc = doc

    # -- construction -------------------------------------------------------------------

    @classmethod
    def for_session(
        cls,
        session: object,
        library_root: WinPath | str | os.PathLike[str],
        *,
        name: str | None = None,
        dirname: str | None = None,
    ) -> Project:
        """Build a project from a :class:`~o2k.grouping.Session`.

        Typed loosely so ``project.py`` does not import ``grouping.py``: it needs
        ``suggested_name``, ``camera``, ``dates``, ``clip_numbers`` and ``members``
        (chapters carrying ``.file`` and ``.duration``), and nothing else.
        """
        stem = name or safe_name(str(getattr(session, "suggested_name", "session")))
        output = output_path_for(stem, library_root, dirname=dirname)

        members: list[Member] = []
        offset = 0.0
        for chapter in getattr(session, "members", ()):
            source = chapter.file
            members.append(
                Member(
                    path=source.path,
                    duration=float(chapter.duration),
                    offset=offset,
                    size=source.size,
                    mtime_ns=source.mtime_ns,
                    clip=source.clip,
                    chapter=source.chapter,
                )
            )
            offset += float(chapter.duration)

        return cls(
            name=stem,
            output=output,
            members=members,
            source_kind=str(getattr(session, "origin", "library")),
            camera=str(getattr(session, "camera", "")),
            dates=list(getattr(session, "dates", ())),
            clips=list(getattr(session, "clip_numbers", ())),
        )

    # -- timeline -----------------------------------------------------------------------

    @property
    def duration(self) -> float:
        """Total length of the virtual timeline, before any cuts are applied."""
        return sum(m.duration for m in self.members)

    def member_at(self, when: float) -> Member | None:
        """Which source file covers this point in the virtual timeline."""
        for member in self.members:
            if member.contains(when):
                return member
        return None

    def rechain(self) -> list[str]:
        """Recompute every ``offset`` from the durations, in order.

        Returns a list of human-readable repairs.  The stored offsets are redundant by
        design, so they can disagree -- after a hand edit, or after a member is removed.
        The durations are the truth; the offsets are the convenience.
        """
        repairs: list[str] = []
        running = 0.0
        for member in self.members:
            running = quantise(running)
            if abs(member.offset - running) > _CHAIN_TOLERANCE:
                repairs.append(
                    f"{member.name}: offset {format_timestamp(member.offset)} does not follow "
                    f"the preceding durations; repaired to {format_timestamp(running)}"
                )
                member.offset = running
            else:
                member.offset = running
            running += member.duration
        return repairs

    def kept_segments(self) -> list[tuple[float, float]]:
        """The timeline minus the ``drop`` regions, as ``(start, end)`` pairs.

        **Unsnapped.**  ``render.py`` snaps each ``start`` *up* to a probed keyframe (see
        ``docs/ffmpeg-invariants.md`` #3); that snapping is displayed to the user and is
        never persisted, so a change of snapping policy -- or a re-encoded source -- does
        not silently move a boundary the user chose.
        """
        total = self.duration
        ordered = self.cuts_in_time_order()
        keeps = [c for c in ordered if c.kind == "keep"]
        if keeps:
            spans = sorted((max(0.0, c.start), min(total, c.end)) for c in keeps)
        else:
            spans = [(0.0, total)]

        drops = sorted(
            (max(0.0, c.start), min(total, c.end)) for c in ordered if c.kind == "drop"
        )
        out: list[tuple[float, float]] = []
        for start, end in spans:
            cursor = start
            for drop_start, drop_end in drops:
                if drop_end <= cursor or drop_start >= end:
                    continue
                if drop_start > cursor:
                    out.append((cursor, min(drop_start, end)))
                cursor = max(cursor, drop_end)
            if cursor < end:
                out.append((cursor, end))
        return [(a, b) for a, b in out if b - a > _CHAIN_TOLERANCE]

    # -- editing ------------------------------------------------------------------------

    def add_cut(
        self, start: object, end: object, *, kind: str = "drop", label: str = ""
    ) -> Cut:
        """Append a cut region.  Accepts ``"00:12:30.000"`` or ``750``.

        Deliberately **appended, not inserted in time order** -- see :meth:`sort_cuts`.
        Use :meth:`cuts_in_time_order` when you need them sorted.
        """
        cut = Cut(start=parse_timestamp(start), end=parse_timestamp(end), kind=kind, label=label)
        self.cuts.append(cut)
        return cut

    def remove_cut(self, cut: Cut) -> None:
        """Remove a cut.  Its comments go with it -- that is what deleting one means."""
        self.cuts = [c for c in self.cuts if c is not cut]

    def cuts_in_time_order(self) -> list[Cut]:
        """The cuts sorted by start time, without touching the file's own order."""
        return sorted(self.cuts, key=lambda c: (c.start, c.end))

    def sort_cuts(self) -> None:
        """Reorder the cuts in the *file* by start time.  Only on explicit request.

        Measured tomlkit behaviour: a standalone comment written on its own line above a
        ``[[cuts]]`` header is parsed into the **preceding** table's body, not the one it
        visually introduces.  Reordering the tables therefore drags such a comment to a
        different neighbour -- so a UI that silently re-sorted after every edit would
        quietly reattach ``# waiting on grid`` to the wrong region, which is worse than
        not sorting at all.

        Hence: the document keeps the order the user's file has, new cuts are appended,
        and sorting is something the user asks for, knowing free-standing comments move
        with the cut above them.  ``label =`` is the annotation that is guaranteed to
        stay bound to its region; an inline ``# ...`` after a value is too.
        """
        self.cuts = self.cuts_in_time_order()

    # -- staleness ----------------------------------------------------------------------

    def check(self) -> StaleReport:
        """One ``os.stat`` per member.  Instant even on a 45 GB session."""
        missing: list[Member] = []
        changed: list[Member] = []
        for member in self.members:
            exists, size, mtime = member.stat_state()
            if not exists:
                missing.append(member)
                continue
            if member.size is not None and size != member.size:
                changed.append(member)
            elif member.mtime_ns is not None and mtime != member.mtime_ns:
                changed.append(member)

        affected: list[Cut] = []
        for member in missing:
            for cut in self.cuts:
                if cut.overlaps(member.offset, member.end) and cut not in affected:
                    affected.append(cut)
        return StaleReport(
            missing=tuple(missing), changed=tuple(changed), affected_cuts=tuple(affected)
        )

    @property
    def broken(self) -> bool:
        return self.check().broken

    def require_intact(self) -> None:
        """Raise :class:`BrokenProjectError` naming the missing files and affected cuts."""
        report = self.check()
        if report.broken:
            raise BrokenProjectError(f"{self.path.name} is broken:\n{report.describe()}")

    # -- persistence --------------------------------------------------------------------

    @classmethod
    def load(cls, path: WinPath | str | os.PathLike[str]) -> Project:
        """Read a project file, keeping its document so comments survive the next save."""
        wp = WinPath.of(path)
        try:
            with open(wp.linux, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            raise ProjectError(f"cannot read {wp.linux}: {exc}") from exc
        try:
            doc = tomlkit.parse(text)
        except Exception as exc:  # tomlkit raises several unrelated parse errors
            raise ProjectError(f"{wp.name}: not valid TOML: {exc}") from exc
        return cls._from_document(doc, wp)

    @classmethod
    def _from_document(cls, doc: TOMLDocument, path: WinPath) -> Project:
        warnings: list[str] = []

        version = int(doc.get("version", PROJECT_VERSION) or PROJECT_VERSION)
        if version > PROJECT_VERSION:
            warnings.append(
                f"file declares schema version {version}, this build understands "
                f"{PROJECT_VERSION}; unknown keys are preserved but ignored"
            )

        meta = doc.get("project") or {}
        name = str(meta.get("name") or path.stem.replace(PROJECT_SUFFIX, ""))
        raw_output = meta.get("output")
        output = WinPath.of(raw_output) if raw_output else path.with_name(f"{name}.MP4")

        members: list[Member] = []
        for entry in doc.get("members") or []:
            raw_path = entry.get("path")
            if not raw_path:
                warnings.append("a [[members]] entry has no path and was ignored")
                continue
            members.append(
                Member(
                    path=WinPath.of(str(raw_path)),
                    duration=parse_timestamp(entry.get("duration", 0)),
                    offset=parse_timestamp(entry.get("offset", 0)),
                    size=_opt_int(entry.get("size")),
                    mtime_ns=_opt_int(entry.get("mtime_ns")),
                    clip=_opt_int(entry.get("clip")),
                    chapter=_opt_int(entry.get("chapter")),
                    _table=entry if isinstance(entry, Table) else None,
                )
            )

        cuts: list[Cut] = []
        for entry in doc.get("cuts") or []:
            try:
                cuts.append(
                    Cut(
                        start=parse_timestamp(entry.get("start", 0)),
                        end=parse_timestamp(entry.get("end", 0)),
                        kind=str(entry.get("kind", "drop")),
                        label=str(entry.get("label", "") or ""),
                        _table=entry if isinstance(entry, Table) else None,
                    )
                )
            except ProjectError as exc:
                warnings.append(f"ignored an unusable cut region: {exc}")

        project = cls(
            name=name,
            output=output,
            members=members,
            cuts=cuts,
            source_kind=str(meta.get("source_kind") or "library"),
            camera=str(meta.get("camera") or ""),
            dates=[d for d in (_opt_date(v) for v in meta.get("dates") or []) if d],
            clips=[int(c) for c in meta.get("clips") or []],
            created=_opt_datetime(meta.get("created")),
            path=path,
            doc=doc,
            warnings=warnings,
        )
        # The offsets are redundant on purpose; verify the chain and repair it loudly.
        project.warnings.extend(project.rechain())
        return project

    def save(self, path: WinPath | str | os.PathLike[str] | None = None) -> WinPath:
        """Write the project, preserving every comment in the document it came from.

        Written to a temporary file in the same directory and renamed into place, so an
        interrupted save cannot leave a half-written project where a complete one was.
        """
        target = WinPath.of(path) if path is not None else self.path
        self.rechain()
        doc = self._sync_document()

        parent = os.path.dirname(target.linux)
        if parent:
            os.makedirs(parent, exist_ok=True)
        temporary = target.linux + ".partial"
        try:
            with open(temporary, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(tomlkit.dumps(doc))
            os.replace(temporary, target.linux)
        except OSError as exc:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise ProjectError(f"cannot write {target.linux}: {exc}") from exc

        self.path = target
        return target

    def dumps(self) -> str:
        """Serialise without touching the disk.  Same document, same comments."""
        self.rechain()
        return tomlkit.dumps(self._sync_document())

    # -- document reconciliation --------------------------------------------------------

    def _sync_document(self) -> TOMLDocument:
        """Update the loaded document in place, or build a fresh one.

        The array-of-tables entries are rebuilt from the **existing** :class:`Table`
        objects wherever a member or cut already had one.  tomlkit stores a table's
        leading comments and its trailing inline comment in that object's trivia, so
        reusing it -- even in a new position -- carries the user's annotations with it.
        Serialising from scratch would silently discard them, which is precisely the
        failure this design exists to prevent.
        """
        doc = self._doc if self._doc is not None else _new_document()
        self._doc = doc

        doc["version"] = PROJECT_VERSION

        meta = doc.get("project")
        if not isinstance(meta, Table):
            meta = table()
            doc["project"] = meta
        meta["name"] = self.name
        meta["output"] = self.output.linux
        meta["source_kind"] = self.source_kind
        if self.camera:
            meta["camera"] = self.camera
        if self.dates:
            meta["dates"] = [d.isoformat() for d in self.dates]
        if self.clips:
            meta["clips"] = list(self.clips)
        meta["created"] = self.created.isoformat(sep="T", timespec="seconds")
        meta["modified"] = dt.datetime.now().replace(microsecond=0).isoformat(
            sep="T", timespec="seconds"
        )
        meta["duration"] = format_timestamp(self.duration)

        members = AoT([])
        for member in self.members:
            entry = _trim(member._table) if isinstance(member._table, Table) else table()
            entry["path"] = member.path.linux
            if member.clip is not None:
                entry["clip"] = member.clip
            if member.chapter is not None:
                entry["chapter"] = member.chapter
            entry["offset"] = format_timestamp(member.offset)
            entry["duration"] = format_timestamp(member.duration)
            if member.size is not None:
                entry["size"] = member.size
            if member.mtime_ns is not None:
                entry["mtime_ns"] = member.mtime_ns
            member._table = entry
            members.append(entry)
        _blank_line_after_last(members)
        doc["members"] = members

        cuts = AoT([])
        for cut in self.cuts:
            entry = _trim(cut._table) if isinstance(cut._table, Table) else table()
            entry["start"] = format_timestamp(cut.start)
            entry["end"] = format_timestamp(cut.end)
            if cut.kind != "drop":
                entry["kind"] = cut.kind
            elif "kind" in entry:
                entry["kind"] = cut.kind
            if cut.label:
                entry["label"] = cut.label
            elif "label" in entry:
                del entry["label"]
            cut._table = entry
            cuts.append(entry)
        doc["cuts"] = cuts

        return doc

    # -- niceties -----------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self.members)

    def __iter__(self) -> Iterator[Member]:
        return iter(self.members)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Project({self.name!r}, {len(self.members)} member(s), "
            f"{len(self.cuts)} cut(s), {format_timestamp(self.duration)})"
        )


def _blank_line_after_last(aot: AoT) -> None:
    """Separate the last table of an array-of-tables from whatever section follows.

    :func:`_trim` strips every trailing blank line to keep saves idempotent, which would
    otherwise butt ``[[cuts]]`` straight up against the final ``[[members]]`` entry.  One
    newline is put back; the next load trims it and this puts it back again, so the file
    is still a fixed point.
    """
    if len(aot) == 0:
        return
    aot[len(aot) - 1].value.body.append((None, Whitespace("\n")))


def _trim(tbl: Table) -> Table:
    """Drop trailing blank lines from a table body.

    Re-assigning an array-of-tables adds one newline to the last table each time, so a
    load/edit/save cycle would otherwise grow a blank line per save and the file would
    stop diffing cleanly.  Only *trailing* whitespace goes: blank lines the user put
    between entries, and every comment, are left exactly where they are.  With this the
    serialisation is a fixed point -- saving an unchanged project produces a byte-identical
    file.
    """
    body = tbl.value.body
    while body and body[-1][0] is None and isinstance(body[-1][1], Whitespace):
        body.pop()
    return tbl


def _new_document() -> TOMLDocument:
    doc = document()
    for line in _HEADER:
        doc.add(comment(line))
    doc.add(nl())
    return doc


def _opt_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _opt_date(value: object) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _opt_datetime(value: object) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min)
    if value is None:
        return None
    try:
        return dt.datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def load_all(directory: WinPath | str | os.PathLike[str]) -> list[Project]:
    """Every ``*.o2k.toml`` in a directory, oldest first.  Unreadable ones are skipped."""
    root = WinPath.of(directory)
    if not root.is_dir():
        return []
    out: list[Project] = []
    for name in sorted(os.listdir(root.linux)):
        if not name.endswith(PROJECT_SUFFIX):
            continue
        try:
            out.append(Project.load(root / name))
        except ProjectError as exc:
            log.warning("skipping %s: %s", name, exc)
    return out
