r"""The ffconcat script writer.

**This is the only module in o2k that emits ffconcat text.**  Everything about the format
is quietly hostile, and the failures are silent rather than loud:

* **Forward-slash Windows paths** (``WinPath.win_fwd``).  The concat parser treats ``\``
  as an escape, so ``D:\VideoMaking\GoPro\2025-11-13\...`` is read as
  ``GoPro\x025-11-13`` -- a path that does not exist, reported as a generic open failure.
  Measured; invariants doc section 5.
* **Single-quote every path**, escaping an embedded ``'`` as ``'\''``.  Real filenames in
  this library contain spaces, ``｜`` (U+FF5C), emoji and apostrophes
  (``it's a lap.MP4``).
* **Directives follow the ``file`` line they modify.**  ``inpoint``/``outpoint`` written
  before their ``file`` apply to the *previous* entry.
* **Absolute paths only.**
* **Never emit ``duration`` next to ``inpoint``/``outpoint``.**  The demuxer derives the
  length from the two points; a ``duration`` that disagrees desynchronises everything
  downstream of it.
* The same file may appear **twice**.  That is exactly how a cut interior to one file is
  expressed, and it is correct.

The script is written to a real file, never fed on stdin: stdin has to stay free for the
``q\n`` graceful-cancel path (invariants doc section 10).  Job files go in a work
directory beside the output, not ``/tmp`` -- ``/tmp`` lives inside the WSL VHD, on a
different volume from ``D:``, and the Windows ffmpeg reaches it only over a slow UNC path.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterable, Sequence

from .timeline import Segment
from .winexec import WinPath

__all__ = [
    "WORK_DIRNAME",
    "ConcatError",
    "quote_path",
    "script_text",
    "sweep_work_dir",
    "work_dir_for",
    "write_script",
]

log = logging.getLogger("o2k.concat")

#: Work directory name, created beside the output file so job files land on the same
#: volume as the render.
WORK_DIRNAME = ".o2k-work"

#: Job files older than this are debris from a crashed run.
_STALE_SECONDS = 7 * 24 * 3600


class ConcatError(RuntimeError):
    """A concat script could not be built or written."""


def quote_path(win_fwd: str) -> str:
    r"""Single-quote one path for the concat parser.

    ``it's a lap.MP4`` -> ``'D:/x/it'\''s a lap.MP4'``: close the quote, emit an escaped
    literal ``'``, reopen.  This is the shell-style idiom the parser implements, and the
    only escaping it understands inside single quotes.
    """
    if "\\" in win_fwd:
        raise ConcatError(
            f"backslash in a concat path: {win_fwd!r}. The concat parser eats it as an "
            "escape -- use WinPath.win_fwd, never WinPath.win, inside a script."
        )
    if "\n" in win_fwd or "\r" in win_fwd:
        raise ConcatError(f"newline in a concat path: {win_fwd!r}")
    return "'" + win_fwd.replace("'", "'\\''") + "'"


def _check_absolute(path: WinPath) -> None:
    fwd = path.win_fwd
    absolute = (len(fwd) > 2 and fwd[1] == ":" and fwd[2] == "/") or fwd.startswith("//")
    if not absolute:
        raise ConcatError(
            f"concat paths must be absolute; got {fwd!r}. Relative entries resolve "
            "against the script's own directory, which is not where the media lives."
        )


def script_text(segments: Sequence[Segment], *, header: str = "") -> str:
    """Render the full script.

    One ``file`` line per segment, followed by only the directives that segment actually
    needs.  A whole-file segment gets neither ``inpoint`` nor ``outpoint``: an
    ``inpoint 0`` is a pointless seek, and an ``outpoint`` at exactly the file duration
    can drop the last frame to a container/video-track rounding difference.
    """
    if not segments:
        raise ConcatError("refusing to write an empty concat script")

    lines = ["ffconcat version 1.0", ""]
    if header:
        lines[1:1] = [f"# {line}" for line in header.splitlines()]
        lines.append("")

    for segment in segments:
        path = segment.path
        _check_absolute(path)
        lines.append(f"file {quote_path(path.win_fwd)}")
        # Directives AFTER the file line they modify -- before it, they would silently
        # apply to the previous entry.
        if segment.inpoint is not None:
            lines.append(f"inpoint {segment.inpoint:.6f}")
        if segment.outpoint is not None:
            lines.append(f"outpoint {segment.outpoint:.6f}")
        # Deliberately no `duration`: it would disagree with outpoint - inpoint by a
        # rounding error and desynchronise the rest of the list.
    lines.append("")
    return "\n".join(lines)


def work_dir_for(output: WinPath, *, dirname: str = WORK_DIRNAME) -> WinPath:
    """``<output dir>/.o2k-work``, created if absent.

    Same volume as the output on purpose: the concat script, and later the ``.partial``
    output, must both be reachable by the Windows binaries over the fast drive-letter
    path rather than the UNC route into the WSL VHD.
    """
    directory = output.parent.joinpath(dirname)
    try:
        os.makedirs(directory.linux, exist_ok=True)
    except OSError as exc:
        raise ConcatError(f"cannot create work directory {directory.linux}: {exc}") from exc
    return directory


def write_script(
    segments: Sequence[Segment],
    work_dir: WinPath,
    job_id: str,
    *,
    suffix: str = "",
    header: str = "",
) -> WinPath:
    """Write the script and return its path.

    Named by job UUID so the cancellation sweep and the PowerShell-targeted kill can both
    find every artefact belonging to one run.
    """
    text = script_text(segments, header=header)
    name = f"o2k-{job_id}{suffix}.ffconcat"
    target = work_dir.joinpath(name)
    try:
        with open(target.linux, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ConcatError(f"cannot write concat script {target.linux}: {exc}") from exc
    log.debug("wrote concat script %s (%d segments)", target.linux, len(segments))
    return target


def sweep_work_dir(
    work_dir: WinPath, *, keep: Iterable[str] = (), max_age: float = _STALE_SECONDS
) -> list[str]:
    """Delete stale ``o2k-*.ffconcat`` scripts.  Returns what was removed."""
    keep_ids = set(keep)
    removed: list[str] = []
    try:
        entries = os.listdir(work_dir.linux)
    except OSError:
        return removed
    now = time.time()
    for entry in entries:
        if not entry.startswith("o2k-") or not entry.endswith(".ffconcat"):
            continue
        if any(job_id in entry for job_id in keep_ids):
            continue
        full = os.path.join(work_dir.linux, entry)
        try:
            if now - os.path.getmtime(full) < max_age:
                continue
            os.unlink(full)
        except OSError:
            continue
        removed.append(full)
    return removed
