"""Footage discovery: turn a directory tree into an ordered list of source files.

Two source shapes sit behind one :class:`SourceMode` interface:

* **Library** -- ``/mnt/d/VideoMaking/GoPro/<YYYY-MM-DD>/<Camera Name>/``.  The *folder
  date is authoritative*; nothing here ever second-guesses it.  A directory named
  ``edits`` is the tool's own output folder and is skipped, as are dotfiles.
* **Card** -- ``<mount>/DCIM/1NNGOPRO/``, flat: no date folders, no camera folders.  The
  date has to be derived from ``creation_time`` (with a manual override), and ``.LRV``
  proxies sit beside each clip.

The first filter is the filename grammar::

    ^(?P<enc>GH|GX)(?P<chapter>\\d{2})(?P<clip>\\d{4})\\.MP4$

**Chapter comes before clip**: ``GH010481``, ``GH020481``, ``GH030481`` are chapters 1-3
of clip 481.  ``GH`` is h264 (HERO8), ``GX`` is hevc (HERO13).

Anything that does not match is **not an input**.  That rule excludes every previous merge
output sitting in the source folders (``endurance.MP4``, ``sprintcup.MP4``, yt-dlp
downloads with emoji in the name...).  Deliberately no size or duration heuristic: a short
GoPro clip and a short merge output are indistinguishable by either.

The grammar is **necessary but not sufficient**, and that took a near miss to establish.
Two camera folders contain a ``Proxies/`` subdirectory holding 720p h264 re-encodes made
by the user's own ``generate_proxies.bat`` -- and they carry *the same filenames as their
originals one level up*, with the same clip number and the same duration::

    2025-07-12/HERO13 Black 2/GX010081.MP4           3840x2160 hevc, 23 MB, has gpmd
    2025-07-12/HERO13 Black 2/Proxies/GX010081.MP4    406x720  h264, 468 KB, no gpmd

Nothing about the *name* separates those.  Three independent defences, in order of how
much they can be relied on:

1. **Depth.**  Library sources live at exactly ``<root>/<date>/<camera>/<file>``.  This
   module enumerates that depth and never recurses past it, so a ``Proxies/`` folder is
   invisible whatever it is called.
2. **An excluded-directory set** (:data:`DEFAULT_EXCLUDED_DIRS`), matched
   case-insensitively.  Belt and braces on top of the depth rule.
3. **A duplicate-identity check.**  If any two files in one scan resolve to the same
   ``(date, camera, clip, chapter)``, the scan raises :class:`DuplicateIdentityError`
   naming both paths.  This is the defence that generalises: it catches the next variant
   of this bug without anyone having to notice a folder name first.  Never pick one
   silently -- a merge built on a 406x720 proxy is worthless and unrecoverable after the
   originals have been archived.

Ordering is ``(date, camera, clip, chapter)``.  **Never order by ``creation_time``** --
it is broken on the HERO8, where distinct clips report an identical timestamp.  It is
used only as a *hint*, and only after :func:`assess_creation_times` has found it strictly
monotonic in clip order and within a day of the folder date.

Discovery never probes.  It is ``os.scandir`` plus ``os.stat``, so scanning the whole
1.2 TB library is milliseconds; ``grouping.py`` does the probing.  The one exception is
card mode, where the date cannot be known without ``creation_time`` -- and that is an
injectable callable so the path stays exercisable without a card, and without ffmpeg.
"""

from __future__ import annotations

import abc
import datetime as dt
import logging
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from .winexec import WinPath

__all__ = [
    "CLIP_RE",
    "DEFAULT_EXCLUDED_DIRS",
    "DEFAULT_LIBRARY_ROOT",
    "EDITS_DIRNAME",
    "PROXY_SUFFIX",
    "THUMB_SUFFIX",
    "CardSource",
    "ClipName",
    "DiscoveryError",
    "DuplicateIdentityError",
    "LibrarySource",
    "NoSourceError",
    "ScanResult",
    "SkippedEntry",
    "SourceFile",
    "SourceMode",
    "TimeTrust",
    "assess_creation_times",
    "camera_slug",
    "detect_cards",
    "folder_key",
    "open_source",
    "parse_creation_time",
]

log = logging.getLogger("o2k.discover")


# --------------------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------------------

#: The only thing that makes a file an input.  Case-insensitive: cards have been seen
#: with a lowercase extension after a filesystem round trip.
CLIP_RE = re.compile(r"^(?P<enc>GH|GX)(?P<chapter>\d{2})(?P<clip>\d{4})\.MP4$", re.IGNORECASE)

#: Output folder under the library root.  Never an input, never walked into.
EDITS_DIRNAME = "edits"

#: Directory names never descended into, matched case-insensitively.  ``Proxies`` holds
#: 720p re-encodes with *identical GoPro filenames* to their originals -- see the module
#: docstring.  This is defence in depth: the depth rule already excludes both.
DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset({EDITS_DIRNAME, "proxies"})

#: Low-resolution proxy GoPro writes beside each clip on the card (~960x540).  It is a
#: perfectly valid MP4 despite the extension -- never sniff by suffix, just open it.
PROXY_SUFFIX = ".LRV"

#: JPEG thumbnail, card only.
THUMB_SUFFIX = ".THM"

DEFAULT_LIBRARY_ROOT = "/mnt/d/VideoMaking/GoPro"

#: ``<mount>/DCIM/<this>`` -- 100GOPRO, 101GOPRO, ... as the card rolls over.
_CARD_DIR_RE = re.compile(r"^1\d{2}GOPRO$", re.IGNORECASE)

#: ``YYYY-MM-DD`` library date folder.
_DATE_DIR_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

_ENC_CODEC = {"GH": "h264", "GX": "hevc"}

#: How far ``creation_time`` may sit from the authoritative folder date before we stop
#: believing it.  One day: the camera clock drifts, and a session that starts at 23:50
#: legitimately writes files stamped the next day.
_TRUST_WINDOW = dt.timedelta(days=1)


class DiscoveryError(RuntimeError):
    """A source tree could not be scanned."""


class NoSourceError(DiscoveryError):
    """No library root or card was found where one was expected."""


class DuplicateIdentityError(DiscoveryError):
    """Two files in one scan claim the same ``(date, camera, clip, chapter)``.

    Always fatal, never resolved by picking one.  The originating case was a ``Proxies/``
    folder holding 406x720 re-encodes under their originals' filenames: silently choosing
    the wrong one produces a render that looks complete and is worthless.  Whatever the
    next cause turns out to be, the right response is the same -- stop and name both
    files, because only the user knows which is real.
    """

    def __init__(self, identity: tuple[object, ...], paths: Sequence[WinPath]) -> None:
        self.identity = identity
        self.paths = tuple(paths)
        date, camera, clip, chapter = identity
        listing = "\n  ".join(p.linux for p in self.paths)
        super().__init__(
            f"two files claim the same recording position "
            f"({date}, {camera!r}, clip {clip:04d}, chapter {chapter:02d}):\n  {listing}\n"
            "Refusing to guess which is the real source."
        )


# --------------------------------------------------------------------------------------
# filename grammar
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, order=True)
class ClipName:
    """A parsed GoPro filename.

    Ordered ``(clip, chapter)`` deliberately -- the digits appear the other way round in
    the filename, and sorting the raw string would interleave chapters of different
    clips.
    """

    clip: int
    chapter: int
    enc: str
    """``"GH"`` (h264, HERO8) or ``"GX"`` (hevc, HERO13).  Always upper case."""

    @classmethod
    def parse(cls, name: str) -> ClipName | None:
        """Parse a bare filename.  ``None`` when it is not a GoPro input."""
        match = CLIP_RE.match(name)
        if match is None:
            return None
        return cls(
            clip=int(match.group("clip")),
            chapter=int(match.group("chapter")),
            enc=match.group("enc").upper(),
        )

    @property
    def codec_hint(self) -> str:
        """``"h264"`` / ``"hevc"``.  A *hint* only -- the probe is authoritative."""
        return _ENC_CODEC.get(self.enc, "unknown")

    @property
    def filename(self) -> str:
        return f"{self.enc}{self.chapter:02d}{self.clip:04d}.MP4"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.filename


def camera_slug(camera: str) -> str:
    """``"HERO13 Black 2"`` -> ``"HERO13-Black-2"``.

    Used for output filenames.  Camera folder names in this library contain spaces,
    ``|`` (U+FF5C) and emoji; strip everything that is not safe in a filename on both
    sides of the WSL boundary.
    """
    cleaned = re.sub(r"[^\w.-]+", "-", camera, flags=re.UNICODE)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-._")
    return cleaned or "camera"


def folder_key(file: SourceFile) -> tuple[dt.date | None, str]:
    """``(date, camera)`` -- the unit ``creation_time`` trust is assessed over."""
    return (file.date, file.camera)


# --------------------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceFile:
    """One discovered input file.  Frozen: use :func:`dataclasses.replace` to amend."""

    path: WinPath
    name: ClipName
    camera: str
    """Camera folder name in library mode; the card's directory label in card mode."""

    date: dt.date | None
    """Authoritative in library mode.  ``None`` in card mode until resolved."""

    date_source: str
    """``"folder"`` | ``"creation_time"`` | ``"override"`` | ``"unresolved"``."""

    size: int
    mtime_ns: int
    origin: str
    """``"library"`` or ``"card"``."""

    root: WinPath
    """The scanned root this file came from."""

    proxy: WinPath | None = None
    """``.LRV`` sidecar.  **Prefer this for every preview/thumbnail read** -- it is a
    valid MP4 at ~960x540, so a strip costs a fraction of decoding the 5.3K original.
    ``thumbs.py`` consumes this field."""

    thumbnail: WinPath | None = None
    """``.THM`` JPEG sidecar, card only."""

    # -- derived ------------------------------------------------------------------------

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def clip(self) -> int:
        return self.name.clip

    @property
    def chapter(self) -> int:
        return self.name.chapter

    @property
    def codec_hint(self) -> str:
        return self.name.codec_hint

    @property
    def clip_key(self) -> tuple[dt.date | None, str, int]:
        """Identity of the recording this file is a chapter of."""
        return (self.date, self.camera, self.name.clip)

    @property
    def sort_key(self) -> tuple[bool, dt.date, str, int, int]:
        """``(date, camera, clip, chapter)``, with undated files sorted last.

        Never ``creation_time``: see the module docstring.
        """
        return (
            self.date is None,
            self.date or dt.date.min,
            self.camera,
            self.name.clip,
            self.name.chapter,
        )

    def stat_matches(self) -> bool:
        """Cheap staleness check -- ``os.stat`` only, never a re-probe."""
        try:
            st = os.stat(self.path.linux)
        except OSError:
            return False
        return st.st_size == self.size and st.st_mtime_ns == self.mtime_ns


@dataclass(frozen=True, slots=True)
class SkippedEntry:
    """Something in the tree that is not an input, and why.

    Kept rather than discarded so the UI can answer "why is ``sprintcup.MP4`` not
    listed?" without a second scan.
    """

    path: WinPath
    reason: str
    """``"not-gopro-filename"`` | ``"excluded-folder"`` | ``"nested-directory"`` |
    ``"not-a-date-folder"`` | ``"dotfile"`` | ``"sidecar"`` | ``"unreadable"``."""


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Everything one scan found, already in ``(date, camera, clip, chapter)`` order."""

    root: WinPath
    origin: str
    files: tuple[SourceFile, ...]
    skipped: tuple[SkippedEntry, ...] = ()
    warnings: tuple[str, ...] = ()

    def __iter__(self) -> Iterator[SourceFile]:
        return iter(self.files)

    def __len__(self) -> int:
        return len(self.files)

    @property
    def paths(self) -> tuple[WinPath, ...]:
        return tuple(f.path for f in self.files)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def clip_keys(self) -> tuple[tuple[dt.date | None, str, int], ...]:
        seen: dict[tuple[dt.date | None, str, int], None] = {}
        for f in self.files:
            seen.setdefault(f.clip_key, None)
        return tuple(seen)

    @property
    def n_clips(self) -> int:
        return len(self.clip_keys)

    @property
    def dates(self) -> tuple[dt.date, ...]:
        return tuple(sorted({f.date for f in self.files if f.date is not None}))

    @property
    def cameras(self) -> tuple[str, ...]:
        return tuple(sorted({f.camera for f in self.files}))

    def by_folder(self) -> dict[tuple[dt.date | None, str], tuple[SourceFile, ...]]:
        out: dict[tuple[dt.date | None, str], list[SourceFile]] = {}
        for f in self.files:
            out.setdefault(folder_key(f), []).append(f)
        return {k: tuple(v) for k, v in out.items()}

    def skipped_for(self, reason: str) -> tuple[SkippedEntry, ...]:
        return tuple(s for s in self.skipped if s.reason == reason)

    def with_files(self, files: Iterable[SourceFile], *, warnings: Sequence[str] = ()) -> ScanResult:
        """Copy with a new file list, re-sorted, warnings appended."""
        return replace(
            self,
            files=tuple(sorted(files, key=lambda f: f.sort_key)),
            warnings=self.warnings + tuple(warnings),
        )


# --------------------------------------------------------------------------------------
# shared walking
# --------------------------------------------------------------------------------------


def _sidecar(directory: str, stem: str, suffix: str) -> WinPath | None:
    """Find ``<stem><suffix>`` case-insensitively without a second listdir per file."""
    for candidate in (stem + suffix, stem + suffix.lower()):
        full = os.path.join(directory, candidate)
        if os.path.isfile(full):
            return WinPath.from_linux(full)
    return None


def _stat_file(path: str) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError as exc:  # pragma: no cover - permissions / vanished file
        log.warning("cannot stat %s: %s", path, exc)
        return None


def _assert_unique(files: Sequence[SourceFile]) -> None:
    """Raise if any two files occupy the same position in the same recording.

    The generic backstop behind the depth rule and the excluded-directory set.  It costs
    one dict over a few hundred entries and catches every future variant of "a second
    file with the same GoPro name turned up somewhere unexpected".

    Note the identity includes ``camera``, and in card mode ``camera`` is derived from the
    ``1NNGOPRO`` directory itself -- so ``100GOPRO/GX010001.MP4`` and
    ``101GOPRO/GX010001.MP4`` are distinct recordings, which is what a card rollover
    actually means, rather than a spurious collision.
    """
    seen: dict[tuple[object, ...], SourceFile] = {}
    for f in files:
        identity = (f.date, f.camera, f.name.clip, f.name.chapter)
        previous = seen.get(identity)
        if previous is not None:
            raise DuplicateIdentityError(identity, (previous.path, f.path))
        seen[identity] = f


def _entries(directory: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError as exc:
        raise DiscoveryError(f"cannot read {directory}: {exc}") from exc


# --------------------------------------------------------------------------------------
# the interface
# --------------------------------------------------------------------------------------


class SourceMode(abc.ABC):
    """A place footage can be discovered from.

    Implementations differ only in how they find files and where the *date* comes from.
    Everything downstream -- grouping, projects, rendering -- sees only
    :class:`ScanResult`.
    """

    origin: str = "unknown"

    def __init__(self, root: WinPath | str | os.PathLike[str]) -> None:
        self.root = WinPath.of(root)

    @abc.abstractmethod
    def scan(self) -> ScanResult:
        """Walk the source and return every input file, ordered."""

    @property
    def label(self) -> str:
        return f"{self.origin}:{self.root.linux}"

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{type(self).__name__}({self.root.linux!r})"


# --------------------------------------------------------------------------------------
# library mode
# --------------------------------------------------------------------------------------


class LibrarySource(SourceMode):
    """``<root>/<YYYY-MM-DD>/<Camera Name>/GH010481.MP4``.

    The folder date is authoritative and is never cross-checked against
    ``creation_time`` -- the camera clock is the thing that is wrong, not the folder.

    **Enumeration is depth-restricted, not recursive.**  Only ``<root>/<date>/<camera>/``
    is listed for files; anything deeper is not a source, whatever it is named.  See the
    module docstring for the ``Proxies/`` case that makes this load-bearing.

    On top of that, :data:`DEFAULT_EXCLUDED_DIRS` (``edits``, ``proxies``) and any dotted
    directory are skipped by name, case-insensitively, and the whole scan is checked for
    duplicate ``(date, camera, clip, chapter)`` identities before it is returned.

    Files directly under a date folder, with no camera folder, are still picked up with an
    empty camera name and a warning: the shape is unusual but the files are real.
    """

    origin = "library"

    def __init__(
        self,
        root: WinPath | str | os.PathLike[str] = DEFAULT_LIBRARY_ROOT,
        *,
        edits_dirname: str = EDITS_DIRNAME,
        excluded_dirs: Iterable[str] = DEFAULT_EXCLUDED_DIRS,
    ) -> None:
        super().__init__(root)
        self.edits_dirname = edits_dirname
        self.excluded_dirs = frozenset(n.casefold() for n in excluded_dirs) | {
            edits_dirname.casefold()
        }

    def _excluded(self, name: str) -> bool:
        return name.casefold() in self.excluded_dirs

    def scan(self) -> ScanResult:
        if not self.root.is_dir():
            raise NoSourceError(f"library root is not a directory: {self.root.linux}")

        files: list[SourceFile] = []
        skipped: list[SkippedEntry] = []
        warnings: list[str] = []

        for entry in _entries(self.root.linux):
            if entry.name.startswith("."):
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "dotfile"))
                continue
            if self._excluded(entry.name):
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "excluded-folder"))
                continue
            if not entry.is_dir():
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "not-gopro-filename"))
                continue

            date = _parse_date_dir(entry.name)
            if date is None:
                warnings.append(
                    f"{entry.name}: not a YYYY-MM-DD folder, skipped "
                    f"(the folder date is authoritative, so an unparseable name has no date)"
                )
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "not-a-date-folder"))
                continue

            self._scan_date_dir(entry.path, date, files, skipped, warnings)

        files.sort(key=lambda f: f.sort_key)
        _assert_unique(files)
        return ScanResult(
            root=self.root,
            origin=self.origin,
            files=tuple(files),
            skipped=tuple(skipped),
            warnings=tuple(warnings),
        )

    # -- internals ---------------------------------------------------------------------

    def _scan_date_dir(
        self,
        date_dir: str,
        date: dt.date,
        files: list[SourceFile],
        skipped: list[SkippedEntry],
        warnings: list[str],
    ) -> None:
        loose: list[os.DirEntry[str]] = []
        for entry in _entries(date_dir):
            if entry.name.startswith("."):
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "dotfile"))
                continue
            if entry.is_dir():
                if self._excluded(entry.name):
                    skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "excluded-folder"))
                    continue
                self._collect(entry.path, date, entry.name, files, skipped, warnings)
            else:
                loose.append(entry)

        if loose:
            found = self._collect_entries(date_dir, loose, date, "", files, skipped, warnings)
            if found:
                warnings.append(
                    f"{os.path.basename(date_dir)}: {found} input file(s) sit directly in the "
                    "date folder with no camera folder; camera recorded as empty"
                )

    def _collect(
        self,
        directory: str,
        date: dt.date,
        camera: str,
        files: list[SourceFile],
        skipped: list[SkippedEntry],
        warnings: list[str],
    ) -> int:
        return self._collect_entries(
            directory, _entries(directory), date, camera, files, skipped, warnings
        )

    def _collect_entries(
        self,
        directory: str,
        entries: Sequence[os.DirEntry[str]],
        date: dt.date,
        camera: str,
        files: list[SourceFile],
        skipped: list[SkippedEntry],
        warnings: list[str],
    ) -> int:
        found = 0
        for entry in entries:
            if entry.name.startswith("."):
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "dotfile"))
                continue
            if entry.is_dir():
                # A directory inside a camera folder is not part of the library shape, so
                # it is never descended into.  This is load-bearing, not tidiness:
                # `2025-07-12/HERO13 Black 2/Proxies/` and `2025-08-01/.../Proxies/` hold
                # 720p h264 re-encodes produced by the user's own `generate_proxies.bat`,
                # and they carry the **same GoPro filenames as the originals one level
                # up**.  The filename grammar cannot tell them apart; only the directory
                # depth can.  Recursing would double-count 32 files and offer a proxy as a
                # stream-copy input.
                reason = "excluded-folder" if self._excluded(entry.name) else "nested-directory"
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), reason))
                lookalikes = _count_gopro_names(entry.path)
                if lookalikes:
                    warnings.append(
                        f"{date}/{camera}/{entry.name}: contains {lookalikes} file(s) with GoPro "
                        "names but sits below the camera folder, so it is not an input "
                        "(re-encoded proxies share their originals' filenames)"
                    )
                continue
            parsed = ClipName.parse(entry.name)
            if parsed is None:
                skipped.append(
                    SkippedEntry(
                        WinPath.from_linux(entry.path),
                        "sidecar" if _is_sidecar(entry.name) else "not-gopro-filename",
                    )
                )
                continue
            st = _stat_file(entry.path)
            if st is None:
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "unreadable"))
                continue
            stem = os.path.splitext(entry.name)[0]
            files.append(
                SourceFile(
                    path=WinPath.from_linux(entry.path),
                    name=parsed,
                    camera=camera,
                    date=date,
                    date_source="folder",
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    origin=self.origin,
                    root=self.root,
                    proxy=_sidecar(directory, stem, PROXY_SUFFIX),
                    thumbnail=_sidecar(directory, stem, THUMB_SUFFIX),
                )
            )
            found += 1
        return found


def _parse_date_dir(name: str) -> dt.date | None:
    match = _DATE_DIR_RE.match(name)
    if match is None:
        return None
    try:
        return dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _count_gopro_names(directory: str) -> int:
    """How many GoPro-named files sit in a directory we are deliberately not descending."""
    try:
        with os.scandir(directory) as it:
            return sum(1 for e in it if e.is_file() and ClipName.parse(e.name) is not None)
    except OSError:  # pragma: no cover - unreadable directory
        return 0


def _is_sidecar(name: str) -> bool:
    suffix = os.path.splitext(name)[1].upper()
    return suffix in {PROXY_SUFFIX, THUMB_SUFFIX}


# --------------------------------------------------------------------------------------
# card mode
# --------------------------------------------------------------------------------------

#: Signature of the probe callable card mode needs.  Deliberately narrow: it takes paths
#: and returns objects carrying ``.path`` and ``.creation_time``, which is what
#: ``probe.probe_many`` already gives.  Injectable so the card path is exercisable
#: against a synthetic tree, and testable with no ffmpeg at all.
Prober = Callable[[Sequence[WinPath]], Sequence[object]]


class CardSource(SourceMode):
    """``<mount>/DCIM/1NNGOPRO/`` -- flat, undated, with ``.LRV`` proxies.

    **No card was available while this was written**, so nothing here may be trusted
    until one is inserted; it is written against a synthetic tree and kept strictly out
    of library mode's way.  Verification checklist for the first real insert:

    1. ``detect_cards()`` finds the mount and the ``1NNGOPRO`` directory (several, once
       the card has rolled past 999 clips);
    2. every ``.MP4`` has an ``.LRV`` beside it, and the ``.LRV`` opens as MP4 despite
       the extension;
    3. ``creation_time`` is present and sane -- confirm against what the camera's own
       clock said, and check whether it is local time or UTC;
    4. a card spanning midnight produces two dates, not one.

    Date resolution order: explicit ``date_override`` -> ``creation_time`` (per clip, so
    a card spanning midnight yields two dates) -> unresolved, with a loud warning.
    GPMF GPS time is the documented future fallback for a camera whose clock was never
    set; it is **not** implemented here, and parsing GPMF just to get a date is not worth
    it until a real card proves ``creation_time`` insufficient.
    """

    origin = "card"

    def __init__(
        self,
        directory: WinPath | str | os.PathLike[str],
        *,
        date_override: dt.date | None = None,
        prober: Prober | None = None,
        camera: str | None = None,
    ) -> None:
        super().__init__(directory)
        self.date_override = date_override
        self.prober = prober
        self.camera = camera if camera is not None else _card_label(self.root)

    def scan(self) -> ScanResult:
        if not self.root.is_dir():
            raise NoSourceError(f"card directory is not a directory: {self.root.linux}")

        files: list[SourceFile] = []
        skipped: list[SkippedEntry] = []
        warnings: list[str] = []

        for entry in _entries(self.root.linux):
            if entry.name.startswith("."):
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "dotfile"))
                continue
            if entry.is_dir():
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "not-gopro-filename"))
                continue
            parsed = ClipName.parse(entry.name)
            if parsed is None:
                skipped.append(
                    SkippedEntry(
                        WinPath.from_linux(entry.path),
                        "sidecar" if _is_sidecar(entry.name) else "not-gopro-filename",
                    )
                )
                continue
            st = _stat_file(entry.path)
            if st is None:
                skipped.append(SkippedEntry(WinPath.from_linux(entry.path), "unreadable"))
                continue
            stem = os.path.splitext(entry.name)[0]
            proxy = _sidecar(self.root.linux, stem, PROXY_SUFFIX)
            files.append(
                SourceFile(
                    path=WinPath.from_linux(entry.path),
                    name=parsed,
                    camera=self.camera,
                    date=self.date_override,
                    date_source="override" if self.date_override else "unresolved",
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    origin=self.origin,
                    root=self.root,
                    proxy=proxy,
                    thumbnail=_sidecar(self.root.linux, stem, THUMB_SUFFIX),
                )
            )

        missing_proxy = [f.filename for f in files if f.proxy is None]
        if missing_proxy:
            warnings.append(
                f"{len(missing_proxy)} clip(s) have no .LRV proxy "
                f"({', '.join(missing_proxy[:4])}{'...' if len(missing_proxy) > 4 else ''}); "
                "preview work will have to decode the full-resolution originals"
            )

        files.sort(key=lambda f: f.sort_key)
        _assert_unique(files)
        result = ScanResult(
            root=self.root,
            origin=self.origin,
            files=tuple(files),
            skipped=tuple(skipped),
            warnings=tuple(warnings),
        )
        if self.date_override is None and files:
            result = self.resolve_dates(result)
        return result

    def resolve_dates(
        self, result: ScanResult, *, prober: Prober | None = None, override: dt.date | None = None
    ) -> ScanResult:
        """Fill in :attr:`SourceFile.date` from ``creation_time`` (or an override).

        Per *clip*, from its first chapter, so a card that recorded across midnight is
        split into two dates rather than being flattened onto one.
        """
        if override is not None:
            return result.with_files(
                replace(f, date=override, date_source="override") for f in result.files
            )

        probe_fn = prober or self.prober or _default_prober()
        if probe_fn is None:  # pragma: no cover - only when probe.py cannot be imported
            return result.with_files(
                result.files, warnings=("no prober available; card dates unresolved",)
            )

        try:
            infos = probe_fn([f.path for f in result.files])
        except Exception as exc:
            log.warning("card date resolution failed: %s", exc)
            return result.with_files(
                result.files,
                warnings=(
                    f"could not read creation_time from the card ({exc}); dates unresolved. "
                    "Set one explicitly with date_override.",
                ),
            )

        stamps = _creation_times_by_path(infos)

        # One date per clip, taken from its lowest-numbered chapter.
        per_clip: dict[int, dt.date] = {}
        for f in sorted(result.files, key=lambda f: (f.clip, f.chapter)):
            when = stamps.get(f.path.linux)
            if when is not None and f.clip not in per_clip:
                per_clip[f.clip] = when.date()

        warnings: list[str] = []
        unresolved = sorted({f.clip for f in result.files if f.clip not in per_clip})
        if unresolved:
            warnings.append(
                f"no usable creation_time for clip(s) "
                f"{', '.join(f'{c:04d}' for c in unresolved)}; their date is unresolved. "
                "GPMF GPS time is the documented fallback and is not implemented; supply "
                "date_override instead."
            )

        updated = [
            replace(f, date=per_clip[f.clip], date_source="creation_time")
            if f.clip in per_clip
            else f
            for f in result.files
        ]
        return result.with_files(updated, warnings=warnings)


def _card_label(directory: WinPath) -> str:
    """``/mnt/e/DCIM/100GOPRO`` -> ``"card 100GOPRO"``.

    Card mode has no camera folder, so the model needs *something* stable to key on that
    will not collide with a library camera name.
    """
    return f"card {directory.name}"


def _default_prober() -> Prober | None:
    try:
        from .probe import probe_many
    except Exception:  # pragma: no cover - defensive
        return None

    def _run(paths: Sequence[WinPath]) -> Sequence[object]:
        return probe_many(list(paths))

    return _run


def detect_cards(
    mount_root: str | None = None,
    *,
    drives: str = "defghijklmnopqrstuvwxyz",
    **kwargs: object,
) -> list[CardSource]:
    """Scan ``/mnt/[d-z]`` for ``DCIM/1NNGOPRO`` directories.

    ``C:`` is excluded on purpose: it is the system drive and never a camera.  A card
    that has rolled past 999 clips has several ``1NNGOPRO`` directories, and each becomes
    its own :class:`CardSource` -- they are separate directories, not one flat pool, and
    clip numbers restart.
    """
    root = mount_root
    if root is None:
        from .winexec import mount_root as _mount_root

        root = _mount_root()

    out: list[CardSource] = []
    for letter in drives:
        dcim = os.path.join(root, letter, "DCIM")
        if not os.path.isdir(dcim):
            continue
        try:
            names = sorted(os.listdir(dcim))
        except OSError as exc:  # pragma: no cover - unreadable mount
            log.warning("cannot list %s: %s", dcim, exc)
            continue
        for name in names:
            full = os.path.join(dcim, name)
            if _CARD_DIR_RE.match(name) and os.path.isdir(full):
                out.append(CardSource(full, **kwargs))  # type: ignore[arg-type]
    return out


def open_source(path: WinPath | str | os.PathLike[str], **kwargs: object) -> SourceMode:
    """Pick the right :class:`SourceMode` for ``path`` by shape.

    A path that is (or contains) ``DCIM/1NNGOPRO`` is a card; anything else is a library
    root.  Pointing this at a card's mount point works too.
    """
    wp = WinPath.of(path)
    parts = wp.linux.strip("/").split("/")
    if len(parts) >= 2 and _CARD_DIR_RE.match(parts[-1]) and parts[-2].upper() == "DCIM":
        return CardSource(wp, **kwargs)  # type: ignore[arg-type]
    dcim = wp / "DCIM"
    if dcim.is_dir():
        try:
            names = sorted(os.listdir(dcim.linux))
        except OSError:
            names = []
        for name in names:
            if _CARD_DIR_RE.match(name) and os.path.isdir(os.path.join(dcim.linux, name)):
                return CardSource(dcim / name, **kwargs)  # type: ignore[arg-type]
    return LibrarySource(wp, **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# creation_time: a hint, and only sometimes
# --------------------------------------------------------------------------------------


def parse_creation_time(text: str | None) -> dt.datetime | None:
    """Parse the mp4 ``creation_time`` tag into a naive UTC datetime.

    ffprobe emits ``2025-02-15T13:44:21.000000Z``.  The trailing ``Z`` is dropped rather
    than honoured: GoPro writes the camera's *local* clock into a field the spec says is
    UTC, so attaching a timezone would be a lie.  Every comparison here is between two
    values from the same camera, so a consistent naive reading is what is wanted.
    """
    if not text:
        return None
    raw = text.strip()
    if not raw or raw.upper() in {"N/A", "NONE"}:
        return None
    raw = raw.rstrip("Zz")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(raw, fmt)
        except ValueError:
            continue
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def _creation_times_by_path(infos: Iterable[object]) -> dict[str, dt.datetime]:
    out: dict[str, dt.datetime] = {}
    for info in infos:
        path = getattr(info, "path", None)
        when = parse_creation_time(getattr(info, "creation_time", None))
        linux = getattr(path, "linux", None)
        if linux and when is not None:
            out[linux] = when
    return out


@dataclass(frozen=True, slots=True)
class TimeTrust:
    """Whether ``creation_time`` may be used as a hint inside one folder.

    Two independent tests, both of which must pass:

    * **strictly monotonic in clip order** -- the HERO8 fails this outright: distinct
      clips report an *identical* timestamp, which is the whole reason ordering is
      ``(date, camera, clip, chapter)`` and never time;
    * **within a day of the authoritative folder date** -- catches a camera whose clock
      was never set, or was reset by a flat battery.

    When this is false, ``grouping.py`` must not split on time gaps: it has no usable
    clock, and a bogus gap would propose a session boundary out of nothing.
    """

    key: tuple[dt.date | None, str]
    trusted: bool
    reason: str
    monotonic: bool
    within_window: bool
    n_clips: int
    first: dt.datetime | None = None
    last: dt.datetime | None = None

    @property
    def label(self) -> str:
        date, camera = self.key
        return f"{date or 'undated'}/{camera or '(no camera)'}"


def assess_creation_times(
    files: Sequence[SourceFile],
    infos: Mapping[str, object] | Iterable[object],
    *,
    window: dt.timedelta = _TRUST_WINDOW,
) -> dict[tuple[dt.date | None, str], TimeTrust]:
    """Decide, per ``(date, camera)`` folder, whether ``creation_time`` is usable.

    ``infos`` may be a mapping of linux path -> probe result, or any iterable of probe
    results carrying ``.path`` and ``.creation_time``.
    """
    if isinstance(infos, Mapping):
        stamps = _creation_times_by_path(infos.values())
    else:
        stamps = _creation_times_by_path(infos)

    folders: dict[tuple[dt.date | None, str], list[SourceFile]] = {}
    for f in files:
        folders.setdefault(folder_key(f), []).append(f)

    out: dict[tuple[dt.date | None, str], TimeTrust] = {}
    for key, group in folders.items():
        date, _camera = key
        # One timestamp per clip, from its first chapter -- chapters within a clip share
        # a start time closely enough that comparing them proves nothing.
        per_clip: dict[int, dt.datetime] = {}
        for f in sorted(group, key=lambda f: (f.clip, f.chapter)):
            when = stamps.get(f.path.linux)
            if when is not None and f.clip not in per_clip:
                per_clip[f.clip] = when

        ordered = [per_clip[c] for c in sorted(per_clip)]
        n = len(ordered)
        if n == 0:
            out[key] = TimeTrust(key, False, "no creation_time on any clip", False, False, 0)
            continue

        monotonic = all(a < b for a, b in zip(ordered, ordered[1:], strict=False))
        if n == 1:
            monotonic = True

        if date is None:
            within = True
            window_reason = ""
        else:
            lo = dt.datetime.combine(date, dt.time.min) - window
            hi = dt.datetime.combine(date, dt.time.max) + window
            outliers = [t for t in ordered if not (lo <= t <= hi)]
            within = not outliers
            window_reason = (
                "" if within else f"{len(outliers)} clip(s) stamped more than a day from {date}"
            )

        if not monotonic:
            reason = (
                "creation_time is not strictly increasing in clip order "
                "(the HERO8 stamps distinct clips identically)"
            )
        elif not within:
            reason = window_reason
        else:
            reason = "strictly monotonic in clip order and consistent with the folder date"

        out[key] = TimeTrust(
            key=key,
            trusted=monotonic and within,
            reason=reason,
            monotonic=monotonic,
            within_window=within,
            n_clips=n,
            first=ordered[0],
            last=ordered[-1],
        )
    return out
