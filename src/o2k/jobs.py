"""Supervising a render: progress, cancellation, verification, atomic publication.

A render here is one ffmpeg process writing one 40 GB file for forty minutes across the
WSL/Windows interop boundary.  Four things about that shape everything below.

**Never ``communicate()``.**  It blocks until the process exits, which is useless for
progress, and a full 64 KB stderr pipe buffer deadlocks ffmpeg outright.  ``stdout``
(``-progress pipe:1``) and ``stderr`` are drained on two dedicated threads for the whole
life of the process.

**``out_time_us``, never ``out_time_ms``.**  The ``_ms`` key is misnamed: it carries
microseconds too.  Reading it as milliseconds inflates every position by 1000x.  Since the
whole multi-segment render is a single process writing a single output timeline,
``out_time_us`` *is* the global position -- there is no per-segment bookkeeping to do.
ETA is driven from ``total_size`` against the planned byte total instead of from time:
the job is I/O-bound on a ~130 MB/s drive and per-stint bitrate varies enough that a
time-based ETA swings wildly.  ffmpeg's own ``speed`` figure is surfaced untouched; on
this hardware it is the most honest indicator of disk thrashing.

**Cancellation must cross the interop boundary politely.**  ``Popen.terminate()`` kills
the WSL relay process, not ``ffmpeg.exe``, and can orphan a Windows process still holding
a 40 GB file open.  So: write ``q\\n`` to stdin -- ffmpeg finalises the moov and exits 0,
leaving a *valid* shorter file -- and only after a timeout fall back to a PowerShell kill
**targeted by the job UUID embedded in the temp filename**, so an unrelated ffmpeg is
never touched.  (invariants doc section 10)

**Publication is atomic.**  Output goes to ``.<name>.o2k-<uuid>.partial.mp4`` in the
destination directory, is verified with a cheap ffprobe (moov readable, expected stream
count, ``gpmd`` handler ``GoPro MET`` when mapped, duration within half a second of
planned, no negative start timestamp), and only then ``os.rename``\\d into place -- same
directory, so the rename is atomic rather than a 40 GB copy.  A failed verification keeps
the temp file and says so loudly; it is evidence, not garbage.

**Resume is a segment-granular restart.**  A partial MP4 has no moov; there is nothing to
append to.  With ``--split-output`` the finished units are real files and are simply
skipped on the next run.  Nothing here ever tries to continue a half-written file.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .concat import sweep_work_dir, work_dir_for
from .keyframes import KeyframeIndex, default_index
from .probe import GPMD_HANDLER, GPMD_TAG, TMCD_TAG, ProbeError, parse_probe_json, probe_json
from .render import (
    PARTIAL_RE,
    RenderRequest,
    RenderUnit,
    argv_for_unit,
    new_job_id,
    write_unit_script,
)
from .winexec import WinPath, popen, run

__all__ = [
    "JobError",
    "JobResult",
    "JobState",
    "Progress",
    "RenderJob",
    "UnitResult",
    "VerificationError",
    "list_partials",
    "sweep_partials",
]

log = logging.getLogger("o2k.jobs")

#: How long ffmpeg gets to finalise the moov after ``q`` before the targeted kill.
#: Writing the moov for a 40 GB file is seconds, not minutes, but the drive may be busy.
GRACE_SECONDS = 45.0

#: Output duration must land within this of the plan, or the render is not published.
DURATION_TOLERANCE = 0.5

#: A start timestamp below this is a negative-timestamp leak (invariants #3/#4).
_START_TOLERANCE = -0.001

#: Partial files older than this are debris from a crashed run.
STALE_PARTIAL_SECONDS = 24 * 3600

_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"

_STDERR_KEEP = 400


class JobError(RuntimeError):
    """A render process failed."""


class VerificationError(JobError):
    """The written file did not pass its post-render probe.  The temp file is kept."""


class JobState:
    PENDING = "pending"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


# --------------------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Progress:
    """One progress sample, already global across the whole job."""

    unit: int
    unit_count: int
    out_time: float
    """Position in the *current* unit's output timeline, seconds (from ``out_time_us``)."""

    total_size: int
    """Bytes written to the current unit so far."""

    speed: float
    """ffmpeg's own multiplier.  The best single indicator of disk contention here."""

    fps: float
    frame: int
    bitrate: str
    elapsed: float

    done_bytes: int
    """Bytes across finished units plus the current one."""

    done_duration: float
    planned_bytes: int
    planned_duration: float

    @property
    def fraction(self) -> float:
        """Monotonic 0..1.  Byte-driven when possible; the job is I/O-bound."""
        if self.planned_bytes > 0:
            return min(1.0, self.done_bytes / self.planned_bytes)
        if self.planned_duration > 0:
            return min(1.0, self.done_duration / self.planned_duration)
        return 0.0

    @property
    def percent(self) -> float:
        return 100.0 * self.fraction

    @property
    def eta_seconds(self) -> float | None:
        """Remaining seconds from the observed byte rate.  ``None`` until it is real."""
        if self.elapsed < 2.0 or self.done_bytes <= 0 or self.planned_bytes <= 0:
            return None
        rate = self.done_bytes / self.elapsed
        if rate <= 0:
            return None
        return max(0.0, (self.planned_bytes - self.done_bytes) / rate)

    def describe(self) -> str:  # pragma: no cover - display only
        eta = self.eta_seconds
        eta_text = "--:--" if eta is None else f"{int(eta) // 60:d}:{int(eta) % 60:02d}"
        unit = f"[{self.unit + 1}/{self.unit_count}] " if self.unit_count > 1 else ""
        return (
            f"{unit}{self.percent:5.1f}%  {self.out_time:8.2f}s  "
            f"{self.done_bytes / 1024**3:6.2f} GiB  {self.speed:5.2f}x  ETA {eta_text}"
        )


ProgressFn = Callable[[Progress], None]
LogFn = Callable[[str], None]


# --------------------------------------------------------------------------------------
# results
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UnitResult:
    unit: int
    output: WinPath
    partial: WinPath
    status: str
    duration: float = 0.0
    size: int = 0
    published: bool = False
    message: str = ""
    verification: tuple[str, ...] = ()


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
        return self.status == JobState.COMPLETED

    @property
    def outputs(self) -> tuple[WinPath, ...]:
        return tuple(u.output for u in self.units if u.published)

    @property
    def kept_partials(self) -> tuple[WinPath, ...]:
        """Temp files deliberately left behind -- a cancel, or a failed verification."""
        return tuple(u.partial for u in self.units if not u.published and u.partial.exists())

    def describe(self) -> str:  # pragma: no cover - display only
        lines = [f"job {self.job_id}: {self.status} in {self.elapsed:.1f}s"]
        for unit in self.units:
            mark = "->" if unit.published else "..."
            lines.append(
                f"  {mark} {unit.output.name}: {unit.status} "
                f"{unit.duration:.3f}s {unit.size / 1024**2:.1f} MiB {unit.message}"
            )
        lines += [f"  ! {m}" for m in self.messages]
        return "\n".join(lines)


# --------------------------------------------------------------------------------------
# partial sweeping
# --------------------------------------------------------------------------------------


def list_partials(directory: WinPath | str | os.PathLike[str]) -> list[WinPath]:
    """Every ``.<name>.o2k-<uuid>.partial.mp4`` in ``directory``."""
    target = WinPath.of(directory)
    try:
        entries = os.listdir(target.linux)
    except OSError:
        return []
    return [target.joinpath(e) for e in sorted(entries) if PARTIAL_RE.match(e)]


def sweep_partials(
    directory: WinPath | str | os.PathLike[str],
    *,
    max_age: float = STALE_PARTIAL_SECONDS,
    keep: Sequence[str] = (),
    dry_run: bool = False,
) -> list[WinPath]:
    """Delete stale partials left by a crashed run.  Call this at startup.

    A partial belonging to a *live* job is protected by ``keep`` (its job UUID) and by the
    age floor: nothing younger than ``max_age`` is touched, so a second o2k process
    rendering right now is never sabotaged.
    """
    removed: list[WinPath] = []
    now = time.time()
    for path in list_partials(directory):
        match = PARTIAL_RE.match(path.name)
        if match and match.group("job") in set(keep):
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
        log.info("swept stale partial %s", path.linux)
    return removed


# --------------------------------------------------------------------------------------
# the job
# --------------------------------------------------------------------------------------

_PROGRESS_LINE = re.compile(r"^([A-Za-z0-9_]+)=(.*)$")


def _number(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        return 0.0


class RenderJob:
    """Runs one :class:`~o2k.render.RenderRequest` to completion, unit by unit.

    Not reusable: construct one per run so the job UUID -- which names the concat script,
    the temp output and the kill target -- identifies exactly one attempt.
    """

    def __init__(
        self,
        request: RenderRequest,
        *,
        job_id: str | None = None,
        on_progress: ProgressFn | None = None,
        on_log: LogFn | None = None,
        grace: float = GRACE_SECONDS,
        index: KeyframeIndex | None = None,
        promote_on_cancel: bool = False,
        resume: bool = False,
    ) -> None:
        self.job_id = job_id or new_job_id()
        self.request = request.with_job_id(self.job_id)
        self.on_progress = on_progress
        self.on_log = on_log
        self.grace = grace
        self.index = index if index is not None else default_index()
        self.promote_on_cancel = promote_on_cancel
        """Rename the (valid, shorter) file a cancel leaves into the final name.

        Off by default: the final name has to mean "the complete render".  The UI can
        offer it explicitly once the user has seen how much was written."""

        self.resume = resume
        self.state = JobState.PENDING

        self._cancel = threading.Event()
        self._killed = False
        self._proc: Any = None
        self._proc_lock = threading.Lock()
        self._stderr: deque[str] = deque(maxlen=_STDERR_KEEP)
        self._messages: list[str] = []
        self._done_bytes = 0
        self._done_duration = 0.0
        self._started = 0.0
        self._latest: Progress | None = None

    # -- public --------------------------------------------------------------------

    @property
    def latest(self) -> Progress | None:
        return self._latest

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        """Ask for a graceful stop.  Thread-safe; may be called from a UI thread.

        Writes ``q\\n`` to ffmpeg's stdin so it finalises the moov and leaves a valid
        shorter file.  Escalation to the targeted kill happens in :meth:`run`'s wait loop.
        """
        if self._cancel.is_set():
            return
        self._cancel.set()
        self.state = JobState.CANCELLING
        self._note("cancellation requested; asking ffmpeg to finalise (q)")
        with self._proc_lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write("q\n")
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            log.warning("could not write q to ffmpeg stdin: %s", exc)

    def run(self) -> JobResult:
        """Render every unit in order.  Blocking; returns a :class:`JobResult`."""
        self._started = time.time()
        self.state = JobState.RUNNING
        results: list[UnitResult] = []
        status = JobState.COMPLETED

        # Debris from earlier crashed runs, on the volume we are about to fill.
        for unit in self.request.units[:1]:
            sweep_partials(unit.output.parent, keep=(self.job_id,))
            sweep_work_dir(work_dir_for(unit.output), keep=(self.job_id,))

        for unit in self.request.units:
            if self._cancel.is_set():
                status = JobState.CANCELLED
                break
            if self.resume and unit.output.exists():
                self._note(f"{unit.output.name} already exists; skipping (resume)")
                results.append(
                    UnitResult(
                        unit=unit.index,
                        output=unit.output,
                        partial=unit.partial(self.job_id),
                        status="skipped",
                        published=True,
                        size=unit.output.stat().st_size,
                        message="already rendered",
                    )
                )
                self._done_bytes += unit.planned_bytes
                continue
            try:
                result = self._run_unit(unit)
            except JobError as exc:
                self._note(str(exc))
                results.append(
                    UnitResult(
                        unit=unit.index,
                        output=unit.output,
                        partial=unit.partial(self.job_id),
                        status="failed",
                        message=str(exc),
                    )
                )
                status = JobState.FAILED
                break
            results.append(result)
            if result.status == "cancelled":
                status = JobState.CANCELLED
                break
            self._done_bytes += result.size
            self._done_duration += result.duration

        if status == JobState.COMPLETED and self._cancel.is_set():
            status = JobState.CANCELLED
        self.state = status
        try:
            self.index.flush()
        except Exception:  # pragma: no cover - a cache flush must never fail a render
            log.debug("keyframe cache flush failed", exc_info=True)
        return JobResult(
            job_id=self.job_id,
            status=status,
            units=tuple(results),
            elapsed=time.time() - self._started,
            messages=tuple(self._messages),
            stderr_tail=tuple(self._stderr),
        )

    # -- one unit ------------------------------------------------------------------

    def _run_unit(self, unit: RenderUnit) -> UnitResult:
        # Create the output directory explicitly.  Preflight has already confirmed the
        # nearest existing ancestor is writable, and the settled default output location
        # (`<library>/edits/`) will not exist before the very first render.  This used to
        # work only as a side effect of `concat.work_dir_for()` making a sibling folder.
        os.makedirs(unit.output.parent.linux, exist_ok=True)
        script = write_unit_script(self.request, unit, self.job_id)
        partial = unit.partial(self.job_id)
        argv = argv_for_unit(self.request, unit, script, partial)
        log.info("render unit %d -> %s", unit.index + 1, unit.output.name)
        log.debug("argv: %s", argv)

        try:
            proc = popen(argv)
        except OSError as exc:
            raise JobError(f"cannot start ffmpeg: {exc}") from exc
        with self._proc_lock:
            self._proc = proc

        out_thread = threading.Thread(
            target=self._drain_progress, args=(proc, unit), name="o2k-progress", daemon=True
        )
        err_thread = threading.Thread(
            target=self._drain_stderr, args=(proc,), name="o2k-stderr", daemon=True
        )
        out_thread.start()
        err_thread.start()

        code = self._wait(proc)
        out_thread.join(timeout=10.0)
        err_thread.join(timeout=10.0)
        with self._proc_lock:
            self._proc = None

        cancelled = self._cancel.is_set()
        if code != 0 and not (cancelled and code in (0, 255)):
            tail = "\n".join(list(self._stderr)[-12:])
            raise JobError(
                f"ffmpeg exited {code} for {unit.output.name}. The partial file is kept at "
                f"{partial.linux}\n{tail}"
            )

        if not partial.exists():
            raise JobError(f"ffmpeg exited {code} but wrote no file at {partial.linux}")

        checks = self._verify(unit, partial, strict=not cancelled)
        size = partial.stat().st_size
        duration = self._probed_duration(partial) or 0.0

        if cancelled and not self.promote_on_cancel:
            self._note(
                f"cancelled: {partial.name} is a VALID {duration:.1f}s file "
                f"({size / 1024**3:.2f} GiB) and was left in place, not published as "
                f"{unit.output.name}"
            )
            return UnitResult(
                unit=unit.index,
                output=unit.output,
                partial=partial,
                status="cancelled",
                duration=duration,
                size=size,
                published=False,
                message="stopped early; file is valid but incomplete",
                verification=checks,
            )

        self._publish(partial, unit.output)
        return UnitResult(
            unit=unit.index,
            output=unit.output,
            partial=partial,
            status="cancelled" if cancelled else "completed",
            duration=duration,
            size=size,
            published=True,
            verification=checks,
        )

    def _wait(self, proc: Any) -> int:
        """Wait for exit, escalating a cancellation that ffmpeg ignores."""
        deadline: float | None = None
        while True:
            try:
                return proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
            if self._cancel.is_set():
                if deadline is None:
                    deadline = time.time() + self.grace
                elif time.time() > deadline and not self._killed:
                    self._kill_targeted()
                    deadline = time.time() + self.grace

    def _kill_targeted(self) -> None:
        """PowerShell kill of the ``ffmpeg.exe`` whose command line holds our job UUID.

        Never ``Popen.terminate()``: that kills the WSL interop relay and can leave a
        Windows ``ffmpeg.exe`` orphaned with a 40 GB file open.  Targeting by UUID means a
        concurrent, unrelated render is never touched.
        """
        self._killed = True
        self._note(
            f"ffmpeg did not stop within {self.grace:.0f}s of q; killing by job id "
            f"{self.job_id}"
        )
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{self.job_id}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
        )
        try:
            proc = run(
                [_POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=60,
            )
            if proc.returncode != 0:
                self._note(f"targeted kill returned {proc.returncode}: {(proc.stderr or '')[:200]}")
        except Exception as exc:  # pragma: no cover - environment dependent
            self._note(f"targeted kill failed: {exc}")

    # -- draining ------------------------------------------------------------------

    def _drain_progress(self, proc: Any, unit: RenderUnit) -> None:
        """Parse ``-progress pipe:1`` key=value blocks until stdout closes."""
        fields: dict[str, str] = {}
        stream = proc.stdout
        if stream is None:  # pragma: no cover - defensive
            return
        try:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                match = _PROGRESS_LINE.match(line)
                if match is None:
                    continue
                key, value = match.group(1), match.group(2).strip()
                fields[key] = value
                if key != "progress":
                    continue
                self._emit(fields, unit)
                if value == "end":
                    break
                fields = {}
        except (OSError, ValueError):  # pragma: no cover - pipe torn down
            pass

    def _emit(self, fields: dict[str, str], unit: RenderUnit) -> None:
        # out_time_us, NOT out_time_ms: the _ms key also carries microseconds, so reading
        # it as milliseconds inflates every position by 1000x.
        out_time = _number(fields.get("out_time_us", "0")) / 1_000_000.0
        total_size = int(_number(fields.get("total_size", "0")))
        speed_raw = fields.get("speed", "0x").rstrip("x").strip()
        progress = Progress(
            unit=unit.index,
            unit_count=len(self.request.units),
            out_time=out_time,
            total_size=total_size,
            speed=_number(speed_raw),
            fps=_number(fields.get("fps", "0")),
            frame=int(_number(fields.get("frame", "0"))),
            bitrate=fields.get("bitrate", "N/A"),
            elapsed=time.time() - self._started,
            done_bytes=self._done_bytes + total_size,
            done_duration=self._done_duration + out_time,
            planned_bytes=self.request.planned_bytes,
            planned_duration=self.request.planned_duration,
        )
        self._latest = progress
        if self.on_progress is not None:
            try:
                self.on_progress(progress)
            except Exception:  # pragma: no cover - a UI callback must not kill a render
                log.debug("progress callback raised", exc_info=True)

    def _drain_stderr(self, proc: Any) -> None:
        """Keep the stderr pipe empty.  A full 64 KB buffer deadlocks ffmpeg."""
        stream = proc.stderr
        if stream is None:  # pragma: no cover - defensive
            return
        try:
            for raw in stream:
                line = raw.rstrip()
                if not line:
                    continue
                self._stderr.append(line)
                log.debug("ffmpeg: %s", line)
                if self.on_log is not None:
                    try:
                        self.on_log(line)
                    except Exception:  # pragma: no cover
                        log.debug("log callback raised", exc_info=True)
        except (OSError, ValueError):  # pragma: no cover - pipe torn down
            pass

    # -- verification and publication ----------------------------------------------

    def _probed_duration(self, path: WinPath) -> float | None:
        try:
            info = parse_probe_json(probe_json(path), path)
        except ProbeError:
            return None
        if info.video is not None and info.video.duration:
            return float(info.video.duration)
        return float(info.duration) if info.duration else None

    def _verify(self, unit: RenderUnit, partial: WinPath, *, strict: bool) -> tuple[str, ...]:
        """Cheap post-render probe.  Raises rather than publishing a bad file."""
        try:
            document = probe_json(partial)
        except ProbeError as exc:
            raise VerificationError(
                f"{partial.name}: cannot be probed after writing -- the moov is missing or "
                f"unreadable. The file is kept at {partial.linux}. {exc}"
            ) from exc
        info = parse_probe_json(document, partial)
        notes: list[str] = []
        problems: list[str] = []

        # MEASURED, and it contradicts a naive stream count: the mov/mp4 muxer
        # regenerates its own `tmcd` timecode track from the video stream's timecode tag,
        # so a 3-stream map legitimately produces a 4-stream file.  (It does so on the
        # real HERO13 footage and not on the synthetic fixtures, which is exactly the
        # kind of difference a count-based check would trip over.)  Verify the streams we
        # asked for are present and correct, and allow the muxer its own tmcd.
        plan = self.request.map_plan
        if info.video is None:
            problems.append("no video stream in the output")
        if plan.audio_index is not None and info.audio is None:
            problems.append("audio was mapped but the output has no audio stream")
        if plan.audio_index is None and info.audio is not None:
            problems.append("the output has an audio stream that was never mapped")
        unexpected = tuple(
            s.codec_tag
            for s in info.streams
            if s.codec_type not in ("video", "audio")
            and s.codec_tag not in (GPMD_TAG, TMCD_TAG)
        )
        if unexpected:
            problems.append(f"unexpected extra stream(s) in the output: {unexpected}")
        notes.append(f"streams {info.stream_layout}")
        if info.tmcd_index is not None:
            notes.append("tmcd regenerated by the muxer (not mapped from the source)")

        if plan.has_gpmd:
            gpmd = next((s for s in info.streams if s.codec_tag == GPMD_TAG), None)
            if gpmd is None:
                problems.append(
                    "telemetry was mapped but there is no gpmd track in the output"
                )
            elif (gpmd.handler_name or "").strip().lower() != GPMD_HANDLER:
                problems.append(
                    f"gpmd track handler is {gpmd.handler_name!r}, expected 'GoPro MET' -- "
                    "the wrong track may have been mapped"
                )
            else:
                notes.append(f"gpmd at index {gpmd.index}, handler {gpmd.handler_name!r}")

        # A negative start timestamp is what -avoid_negative_ts make_zero and
        # keyframe-snapped inpoints exist to prevent.  This check is cheap but it is NOT
        # sufficient on its own: measured here, the mp4 muxer hides a negative demuxer
        # timeline in an edit list, so an unsnapped inpoint still writes a file whose
        # start_time reads positive.  The real defence is preflight's hard block on any
        # inpoint that was not resolved from a keyframe probe; this is a backstop.
        start = None
        raw_format = document.get("format") if isinstance(document, dict) else None
        if isinstance(raw_format, dict):
            try:
                start = float(raw_format.get("start_time"))
            except (TypeError, ValueError):
                start = None
        if start is not None:
            if start < _START_TOLERANCE:
                problems.append(
                    f"output starts at {start:.3f}s -- negative timestamps leaked through"
                )
            else:
                notes.append(f"start_time {start:.3f}")

        duration = None
        if info.video is not None and info.video.duration:
            duration = float(info.video.duration)
        elif info.duration:
            duration = float(info.duration)
        if duration is None:
            problems.append("no duration in the written file")
        else:
            delta = duration - unit.planned_duration
            notes.append(f"duration {duration:.3f}s (planned {unit.planned_duration:.3f}s)")
            if strict and abs(delta) > DURATION_TOLERANCE:
                problems.append(
                    f"duration {duration:.3f}s differs from the planned "
                    f"{unit.planned_duration:.3f}s by {delta:+.3f}s"
                )

        if problems:
            raise VerificationError(
                f"{partial.name} failed verification and was NOT published. It is kept at "
                f"{partial.linux} as evidence.\n  - " + "\n  - ".join(problems)
            )
        return tuple(notes)

    def _publish(self, partial: WinPath, final: WinPath) -> None:
        """``os.rename`` within one directory: atomic, and not a 40 GB copy."""
        try:
            os.replace(partial.linux, final.linux)
        except OSError as exc:
            raise JobError(
                f"could not publish {partial.linux} as {final.linux}: {exc}. "
                "The rendered file is intact under its temp name."
            ) from exc
        log.info("published %s", final.linux)

    # -- misc ----------------------------------------------------------------------

    def _note(self, message: str) -> None:
        self._messages.append(message)
        log.info("%s", message)
        if self.on_log is not None:
            try:
                self.on_log(message)
            except Exception:  # pragma: no cover
                log.debug("log callback raised", exc_info=True)
