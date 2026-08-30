"""In-process application state for the o2k app shell.

One process, one user, one library.  Everything the UI needs between requests lives in a
single :class:`AppState` guarded by a lock; nothing here touches ffmpeg directly.

Three things shape this module:

**The engine is synchronous and slow.**  ``scan()`` walks a 1.2 TB tree, ``probe_many()``
shells out to ``ffprobe.exe`` 394 times, a render runs for 10-30 minutes.  None of that may
run on the event loop, so every engine call goes through :func:`AppState.run_blocking`
(a thread pool) and the long ones publish progress as they go.

**Cuts are drop regions; the engine wants keeps.**  The UI expresses "cut this out"; the
timeline builder wants the complement.  :meth:`SessionEdit.keeps` is the only place that
conversion happens.

**A render has to survive a page reload.**  The job record, its whole progress history and
its log ring live here, not in the browser, so re-opening ``/render/<id>`` mid-render
re-renders the current state server-side and the socket picks up from there.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..discover import CardSource, ScanResult, detect_cards, open_source
from ..grouping import ClipSet, Session, SessionSet, build_clips, propose_sessions
from ..jobs import JobResult, JobState, Progress, RenderJob
from ..keyframes import KeyframeIndex, default_index
from ..preflight import PreflightReport, preflight
from ..probe import MediaInfo, probe_many
from ..project import output_path_for, safe_name
from ..render import RenderOptions, RenderRequest, prepare
from ..timeline import RenderPlan, TimelineMember, build_plan, members_from_media
from ..winexec import WinPath

log = logging.getLogger("o2k.web.state")

DEFAULT_LIBRARY = "/mnt/d/VideoMaking/GoPro"
PROBE_CHUNK = 24
LOG_KEEP = 400
PROGRESS_KEEP = 2000


# --------------------------------------------------------------------------------------
# scan
# --------------------------------------------------------------------------------------


@dataclass
class ScanState:
    """Phase-level progress for a scan+probe+group cycle.

    ``probe_many`` has no callback, so :meth:`AppState._do_scan` feeds it in chunks and
    updates ``done``/``total`` between them.  That is the only reason the chunking exists.
    """

    status: str = "idle"  # idle | running | done | error
    phase: str = ""
    done: int = 0
    total: int = 0
    message: str = ""
    root: str = ""
    error: str = ""
    started: float = 0.0
    finished: float = 0.0

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(100.0, 100.0 * self.done / self.total)

    @property
    def elapsed(self) -> float:
        if not self.started:
            return 0.0
        end = self.finished or time.time()
        return end - self.started

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "phase": self.phase,
            "done": self.done,
            "total": self.total,
            "percent": round(self.percent, 1),
            "message": self.message,
            "root": self.root,
            "error": self.error,
            "elapsed": round(self.elapsed, 2),
        }


# --------------------------------------------------------------------------------------
# per-session editing state
# --------------------------------------------------------------------------------------


@dataclass
class Seam:
    """A join between two timeline members.

    ``kind`` distinguishes the two very different boundaries the timeline contains:
    ``"chapter"`` is a 4 GB split inside one continuous recording (nothing happened there),
    ``"clip"`` is the camera being stopped and started again -- which is where the dead
    time the user wants gone actually lives.
    """

    index: int
    at: float
    kind: str
    before: str
    after: str
    before_clip: int | None
    after_clip: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "at": round(self.at, 3),
            "kind": self.kind,
            "before": self.before,
            "after": self.after,
            "before_clip": self.before_clip,
            "after_clip": self.after_clip,
        }


@dataclass
class SessionEdit:
    """The cuts the user has drawn on one session, plus the derived plan.

    Cuts are stored exactly as drawn -- unsnapped, in virtual-timeline seconds -- so the
    UI can always say what was *asked for* next to what the engine actually resolved.
    """

    session_id: str
    members: tuple[TimelineMember, ...]
    infos: tuple[MediaInfo, ...]
    cuts: list[tuple[float, float]] = field(default_factory=list)
    _plan: RenderPlan | None = None

    @property
    def duration(self) -> float:
        return sum(m.duration for m in self.members)

    def seams(self) -> list[Seam]:
        out: list[Seam] = []
        for i, member in enumerate(self.members[1:], start=1):
            prev = self.members[i - 1]
            a, b = _clip_number(prev.name), _clip_number(member.name)
            kind = "chapter" if (a is not None and a == b) else "clip"
            out.append(
                Seam(
                    index=i,
                    at=member.offset,
                    kind=kind,
                    before=prev.name,
                    after=member.name,
                    before_clip=a,
                    after_clip=b,
                )
            )
        return out

    # -- cuts ----------------------------------------------------------------------

    def add_cut(self, start: float, end: float) -> tuple[float, float]:
        """Add a drop region, merging it into anything it touches.

        Overlapping regions are merged rather than stacked: two drops that touch are one
        drop, and the user should see one.
        """
        start, end = max(0.0, min(start, end)), min(self.duration, max(start, end))
        if end - start <= 0:
            raise ValueError("a cut needs a non-zero duration")
        merged = [(start, end)]
        for a, b in self.cuts:
            if b < merged[0][0] or a > merged[0][1]:
                merged.append((a, b))
            else:
                merged[0] = (min(a, merged[0][0]), max(b, merged[0][1]))
        self.cuts = sorted(merged)
        self._plan = None
        return merged[0] if merged else (start, end)

    def remove_cut(self, index: int) -> None:
        if not 0 <= index < len(self.cuts):
            raise IndexError(f"no cut {index}")
        del self.cuts[index]
        self._plan = None

    def clear(self) -> None:
        self.cuts = []
        self._plan = None

    def keeps(self) -> list[tuple[float, float]]:
        """The complement of the drop regions -- what ``timeline.build_plan`` wants.

        The UI talks in cuts because that is what a user draws; the engine talks in keeps.
        This is the only place the two meet.
        """
        keeps: list[tuple[float, float]] = []
        cursor = 0.0
        for a, b in sorted(self.cuts):
            if a > cursor:
                keeps.append((cursor, a))
            cursor = max(cursor, b)
        if cursor < self.duration:
            keeps.append((cursor, self.duration))
        return keeps

    def plan(self, *, index: KeyframeIndex | None = None) -> RenderPlan:
        """Build (and cache) the render plan for the current cuts.

        Blocking: snapping probes keyframes.  Call it off the event loop.
        """
        if self._plan is None:
            from ..render import keyframe_snapper

            keeps = self.keeps() or None
            self._plan = build_plan(self.members, keeps, snap_up=keyframe_snapper(index))
        return self._plan


def _clip_number(filename: str) -> int | None:
    """``GX010081.MP4`` -> 81.  Chapter is the *first* pair, clip the second."""
    stem = filename.rsplit(".", 1)[0]
    if len(stem) == 8 and stem[:2] in ("GH", "GX") and stem[2:].isdigit():
        return int(stem[4:])
    return None


# --------------------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------------------


@dataclass
class JobRecord:
    """One render attempt, and everything a reloaded page needs to redraw it."""

    id: str
    session_id: str
    session_label: str
    outputs: tuple[str, ...]
    planned_duration: float
    planned_bytes: int
    state: str = JobState.PENDING
    job: Any = None
    """The engine's job object.

    ``RenderJob`` for a render, ``youtube.DownloadJob`` for a download.  Both expose a
    ``job_id`` and a thread-safe ``cancel()``, which is all ``/api/job/<id>/cancel``
    needs -- and cancellation must be reachable for both, so this field is deliberately
    not narrowed to ``RenderJob``.
    """

    latest: Progress | None = None
    result: JobResult | None = None
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float = 0.0
    log: deque[str] = field(default_factory=lambda: deque(maxlen=LOG_KEEP))
    history: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=PROGRESS_KEEP))
    listeners: set[asyncio.Queue] = field(default_factory=set)

    @property
    def elapsed(self) -> float:
        return (self.finished or time.time()) - self.started

    @property
    def active(self) -> bool:
        return self.state in (JobState.PENDING, JobState.RUNNING, JobState.CANCELLING)

    @property
    def kind(self) -> str:
        """``render`` here; ``youtube`` on :class:`o2k.web.ytstate.YtJobRecord`."""
        return "render"

    @property
    def page_url(self) -> str:
        """Where to watch this job.

        Every job lives in ``AppState.jobs`` and speaks the same socket, so the nav bar
        has to ask the record itself which screen draws it rather than assuming a render.
        """
        return f"/render/{self.id}"

    def progress_dict(self) -> dict[str, Any]:
        p = self.latest
        if p is None:
            return {
                "percent": 0.0,
                "out_time": 0.0,
                "speed": 0.0,
                "fps": 0.0,
                "total_size": 0,
                "eta": None,
                "unit": 0,
                "unit_count": 0,
                "bitrate": "",
            }
        return {
            "percent": round(p.percent, 2),
            "out_time": round(p.out_time, 2),
            "speed": round(p.speed, 3),
            "fps": round(p.fps, 1),
            "total_size": p.total_size,
            "done_bytes": p.done_bytes,
            "planned_bytes": p.planned_bytes,
            "planned_duration": round(p.planned_duration, 2),
            "eta": (round(p.eta_seconds, 1) if p.eta_seconds is not None else None),
            "unit": p.unit,
            "unit_count": p.unit_count,
            "bitrate": p.bitrate,
        }

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "session_id": self.session_id,
            "session_label": self.session_label,
            "state": self.state,
            "active": self.active,
            "outputs": list(self.outputs),
            "planned_duration": round(self.planned_duration, 2),
            "planned_bytes": self.planned_bytes,
            "elapsed": round(self.elapsed, 1),
            "error": self.error,
            "log": list(self.log),
            "progress": self.progress_dict(),
        }
        if self.result is not None:
            d["result"] = {
                "status": self.result.status,
                "ok": self.result.ok,
                "elapsed": round(self.result.elapsed, 1),
                "messages": list(self.result.messages),
                "stderr_tail": list(self.result.stderr_tail),
                "outputs": [p.linux for p in self.result.outputs],
                "kept_partials": [p.linux for p in self.result.kept_partials],
                "units": [
                    {
                        "unit": u.unit,
                        "status": u.status,
                        "output": u.output.linux,
                        "output_name": u.output.name,
                        "partial": u.partial.linux,
                        "partial_name": u.partial.name,
                        "published": u.published,
                        "duration": round(u.duration, 2),
                        "size": u.size,
                        "message": u.message,
                        "verification": list(u.verification),
                    }
                    for u in self.result.units
                ],
            }
        return d


# --------------------------------------------------------------------------------------
# the state
# --------------------------------------------------------------------------------------


class AppState:
    """Everything the app knows, in one place, behind one lock."""

    def __init__(
        self,
        *,
        library_root: str = DEFAULT_LIBRARY,
        output_root: str | None = None,
        edits_dirname: str = "edits",
        max_workers: int = 4,
        youtube_dest: str | None = None,
    ) -> None:
        self.library_root = library_root
        self.output_root = output_root or library_root
        self.edits_dirname = edits_dirname
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="o2k-web")
        self.loop: asyncio.AbstractEventLoop | None = None

        self.scan_state = ScanState(root=library_root)
        self.scan: ScanResult | None = None
        self.infos: list[MediaInfo] = []
        self.info_by_path: dict[str, MediaInfo] = {}
        self.clipset: ClipSet | None = None
        self.sessionset: SessionSet | None = None
        self.cards: list[CardSource] = []
        self.card_error: str = ""

        self.edits: dict[str, SessionEdit] = {}
        self.jobs: dict[str, JobRecord] = {}
        self._kf_index: KeyframeIndex | None = None
        self._youtube: Any = None
        self.youtube_dest = youtube_dest

    # -- plumbing ------------------------------------------------------------------

    @property
    def keyframe_index(self) -> KeyframeIndex:
        if self._kf_index is None:
            self._kf_index = default_index()
        return self._kf_index

    @property
    def youtube(self) -> Any:
        """The YouTube screen's state, built on first use.

        Imported lazily: ``ytstate`` needs :class:`JobRecord` from here, and a download
        job record lives in ``self.jobs`` alongside the renders so one socket serves both.
        """
        if self._youtube is None:
            from .ytstate import YouTubeState

            self._youtube = YouTubeState(self, dest=self.youtube_dest)
        return self._youtube

    async def run_blocking(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Run one engine call in the pool.  Nothing slow may touch the event loop."""
        loop = asyncio.get_running_loop()
        self.loop = loop
        return await loop.run_in_executor(self.pool, lambda: fn(*args, **kwargs))

    def shutdown(self) -> None:
        for record in list(self.jobs.values()):
            if record.active and record.job is not None:
                try:
                    record.job.cancel()
                except Exception:  # pragma: no cover - best effort on the way out
                    log.exception("cancel on shutdown failed for %s", record.id)
        self.pool.shutdown(wait=False, cancel_futures=True)

    # -- cards ---------------------------------------------------------------------

    def refresh_cards(self) -> list[CardSource]:
        try:
            self.cards = detect_cards()
            self.card_error = ""
        except Exception as exc:  # a missing/odd mount must not break the page
            self.cards = []
            self.card_error = str(exc)
            log.warning("card detection failed: %s", exc)
        return self.cards

    # -- scan ----------------------------------------------------------------------

    def start_scan(self, root: str | None = None) -> None:
        """Kick off a scan on the pool.  Idempotent while one is already running."""
        with self.lock:
            if self.scan_state.status == "running":
                return
            target = root or self.library_root
            self.library_root = target
            self.scan_state = ScanState(
                status="running", phase="scan", root=target, started=time.time(), message="walking"
            )
        self.pool.submit(self._do_scan, target)

    def _set_scan(self, **kw: Any) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self.scan_state, k, v)

    def _do_scan(self, root: str) -> None:
        try:
            source = open_source(root)
            self._set_scan(phase="scan", message=f"enumerating {root}")
            scan = source.scan()

            paths = list(scan.paths)
            self._set_scan(
                phase="probe", done=0, total=len(paths), message=f"probing {len(paths)} files"
            )
            infos: list[MediaInfo] = []
            for i in range(0, len(paths), PROBE_CHUNK):
                infos.extend(probe_many(paths[i : i + PROBE_CHUNK]))
                self._set_scan(done=len(infos), message=f"probed {len(infos)}/{len(paths)}")

            self._set_scan(phase="group", message="grouping clips and proposing sessions")
            clipset = build_clips(scan, infos)
            sessionset = propose_sessions(clipset)

            with self.lock:
                self.scan = scan
                self.infos = infos
                self.info_by_path = {i.path.win: i for i in infos}
                self.clipset = clipset
                self.sessionset = sessionset
                self.edits.clear()
                self.scan_state.status = "done"
                self.scan_state.phase = "done"
                self.scan_state.finished = time.time()
                self.scan_state.message = (
                    f"{len(scan.files)} files -> {len(clipset.clips)} clips -> "
                    f"{len(sessionset.sessions)} sessions"
                )
        except Exception as exc:
            log.exception("scan failed")
            with self.lock:
                self.scan_state.status = "error"
                self.scan_state.error = f"{type(exc).__name__}: {exc}"
                self.scan_state.finished = time.time()

    # -- sessions ------------------------------------------------------------------

    def session(self, session_id: str) -> Session:
        with self.lock:
            if self.sessionset is None:
                raise KeyError("no scan yet")
            for s in self.sessionset.sessions:
                if s.id == session_id:
                    return s
        raise KeyError(session_id)

    def split_session(self, session_id: str, at: int) -> None:
        with self.lock:
            if self.sessionset is None:
                raise KeyError("no scan yet")
            self.sessionset = self.sessionset.split(session_id, at)
            self.edits.pop(session_id, None)

    def join_sessions(self, first: str, second: str, *, allow_incompatible: bool = False) -> None:
        with self.lock:
            if self.sessionset is None:
                raise KeyError("no scan yet")
            self.sessionset = self.sessionset.join(
                first, second, allow_incompatible=allow_incompatible
            )
            self.edits.pop(first, None)
            self.edits.pop(second, None)

    def edit_for(self, session_id: str) -> SessionEdit:
        """The edit state for a session, built on first use from its probed members."""
        with self.lock:
            edit = self.edits.get(session_id)
            if edit is not None:
                return edit
        session = self.session(session_id)
        infos = tuple(ch.info for ch in session.members)
        members = members_from_media(infos)
        edit = SessionEdit(session_id=session_id, members=members, infos=infos)
        with self.lock:
            self.edits[session_id] = edit
        return edit

    # -- render --------------------------------------------------------------------

    def output_for(self, session: Session, *, name: str | None = None) -> WinPath:
        """Where this session's merged file goes.

        ``output_root`` defaults to the library root, but during development it is pointed
        at ``scratch/`` -- rule 5: nothing is ever written under the real library.
        """
        stem = safe_name(name or session.suggested_name)
        return output_path_for(stem, self.output_root, dirname=self.edits_dirname)

    def build_request(
        self,
        session_id: str,
        *,
        name: str | None = None,
        split_output: bool = False,
    ) -> tuple[RenderRequest, PreflightReport, Session, SessionEdit]:
        """Prepare + preflight one session.  Blocking; run it on the pool."""
        session = self.session(session_id)
        edit = self.edit_for(session_id)
        output = self.output_for(session, name=name)
        _ensure_dir(output.parent)
        plan = edit.plan(index=self.keyframe_index)
        request = prepare(
            edit.infos,
            output,
            keeps=edit.keeps() or None,
            options=RenderOptions(split_output=split_output),
            index=self.keyframe_index,
            plan=plan,
        )
        problems = [p for clip in session.clips for p in clip.problems]
        report = preflight(request, index=self.keyframe_index, clip_problems=problems)
        return request, report, session, edit

    def start_job(self, request: RenderRequest, session: Session) -> JobRecord:
        """Register and launch a render.  Progress is marshalled back to the loop.

        The job id comes from :class:`RenderJob` itself, never from the incoming request:
        ``prepare()`` leaves ``job_id`` empty and the UUID is what names the concat script,
        the ``.partial`` file and the kill target.  Taking it from anywhere else would give
        the UI an id that identifies nothing.
        """
        job = RenderJob(
            request,
            on_progress=lambda p: on_progress(p),
            on_log=lambda line: on_log(line),
            index=self.keyframe_index,
        )
        record = JobRecord(
            id=job.job_id,
            session_id=session.id,
            session_label=session.label,
            outputs=tuple(p.linux for p in job.request.outputs),
            planned_duration=job.request.planned_duration,
            planned_bytes=job.request.planned_bytes,
        )
        loop = self.loop

        def on_progress(p: Progress) -> None:
            record.latest = p
            record.history.append({"t": round(record.elapsed, 1), **record.progress_dict()})
            _publish(loop, record, {"type": "progress", **record.as_dict()})

        def on_log(line: str) -> None:
            record.log.append(line)
            _publish(loop, record, {"type": "log", "line": line, "state": record.state})

        record.job = job
        with self.lock:
            self.jobs[record.id] = record

        def run() -> None:
            record.state = JobState.RUNNING
            _publish(loop, record, {"type": "state", **record.as_dict()})
            try:
                result = job.run()
                record.result = result
                record.state = result.status
            except Exception as exc:
                log.exception("render job %s failed", record.id)
                record.state = JobState.FAILED
                record.error = f"{type(exc).__name__}: {exc}"
            finally:
                record.finished = time.time()
                _publish(loop, record, {"type": "done", **record.as_dict()})

        self.pool.submit(run)
        return record

    def job(self, job_id: str) -> JobRecord:
        with self.lock:
            record = self.jobs.get(job_id)
        if record is None:
            raise KeyError(job_id)
        return record

    def active_jobs(self) -> list[JobRecord]:
        with self.lock:
            return [r for r in self.jobs.values() if r.active]


def _ensure_dir(path: WinPath) -> None:
    import os

    os.makedirs(path.linux, exist_ok=True)


def _publish(loop: asyncio.AbstractEventLoop | None, record: JobRecord, payload: dict) -> None:
    """Hand a job-thread event to the event loop.

    ``on_progress`` is called from the render thread; ``asyncio.Queue`` is not thread-safe,
    so every push crosses over via ``call_soon_threadsafe``.
    """
    if loop is None or loop.is_closed():
        return

    def deliver() -> None:
        for q in list(record.listeners):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    try:
        loop.call_soon_threadsafe(deliver)
    except RuntimeError:  # loop shutting down
        pass


# --------------------------------------------------------------------------------------
# formatting helpers shared by templates and JSON
# --------------------------------------------------------------------------------------


def hms(seconds: float | None) -> str:
    if seconds is None:
        return "--:--:--"
    seconds = max(0.0, float(seconds))
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}"


def hmsf(seconds: float | None) -> str:
    """``1:02:03.402`` -- used wherever a cut boundary is shown."""
    if seconds is None:
        return "--:--:--.---"
    seconds = max(0.0, float(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):d}:{int(m):02d}:{s:06.3f}"


def human_bytes(n: float | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def iso_dates(dates: Sequence[dt.date] | Iterable[dt.date]) -> str:
    vals = [d.isoformat() for d in dates if d is not None]
    if not vals:
        return "no date"
    if len(vals) == 1:
        return vals[0]
    return f"{vals[0]} .. {vals[-1]}"
