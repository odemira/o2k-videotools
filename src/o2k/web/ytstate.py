"""YouTube retrieval: the app-shell half of ``o2k.youtube``.

The engine owns every decision here -- format selection, chapter arithmetic, preflight,
the process tree.  This module only holds what the *screen* needs between requests:

* the destination and cookie choice, so a reload lands on the same setup;
* a probed cookie verdict, cached, because probing spawns yt-dlp and the answer does not
  change while Edge stays open (and this app launched Edge, so it is open);
* one :class:`YtJobRecord` per download, shaped exactly like ``state.JobRecord`` so the
  existing ``/ws/job/<id>`` socket, ``/api/job/<id>`` and ``/api/job/<id>/cancel`` work
  on a download with no special-casing at all.

Nothing here builds a Windows path, a yt-dlp argv or a section spec: those come from the
engine.  The one filesystem read that is not an engine call is the ``.part`` sweep in
:func:`part_files`, which lists a directory the engine handed us so a cancelled download
can say what actually survived.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .. import youtube as yt
from ..jobs import JobState, Progress
from .state import AppState, JobRecord
from .state import _publish as publish_event

log = logging.getLogger("o2k.web.youtube")

#: How long a cookie probe verdict is trusted.  Edge's lock on its cookie database is
#: held for as long as Edge runs, so re-probing on every page view buys nothing but a
#: yt-dlp spawn.  The user can always force a re-probe from the screen.
COOKIE_TTL = 120.0

MODES = ("whole", "chapters", "split", "range", "last")

#: The engine's ``preflight`` hard-blocks a destination under this tree, but it blocks
#: *after* ``plan_download`` has already created ``<dest>/.o2k-yt/<id>/`` and written an
#: ``info.json`` into it.  The GoPro library and its merged outputs are irreplaceable and
#: nothing in this app may create so much as a folder there, so the screen refuses the
#: path one step earlier -- before planning, not during it.  The engine's own check still
#: stands behind this one; it is not replaced.
FORBIDDEN_DEST = "/mnt/d/VideoMaking/GoPro"


def _forbidden(dest: str) -> bool:
    path = (dest or "").rstrip("/")
    return path == FORBIDDEN_DEST or path.startswith(FORBIDDEN_DEST + "/")


# --------------------------------------------------------------------------------------
# payload -> engine values
# --------------------------------------------------------------------------------------


def cookie_source(mode: str, cookie_file: str = "", browser: str = "edge") -> yt.CookieSource:
    """The user's auth choice, as the engine's own type.

    Three states, and the middle one is the normal one on this machine: cookies from the
    browser (which fails while Edge runs), cookies from an exported file (which always
    works), or none at all.
    """
    if mode == "off":
        return yt.CookieSource.disabled()
    if mode == "file":
        return yt.CookieSource(browser=None, cookie_file=cookie_file or None)
    return yt.CookieSource(browser=browser or "edge")


def sections_from(payload: dict[str, Any], meta: yt.VideoMeta) -> tuple[
    tuple[yt.Section, ...] | None, list[int] | None
]:
    """``(sections, chapter_numbers)`` for :func:`o2k.youtube.plan_download`.

    Chapters are passed as **numbers**, never as sections built here, so the engine's
    numeric derivation is the only one that exists.  Timestamps go through the engine's
    :func:`o2k.youtube.parse_timestamp`, which raises rather than guessing.
    """
    mode = (payload.get("mode") or "whole").strip()
    if mode not in MODES:
        raise yt.YouTubeError(f"unknown selection mode {mode!r}")

    if mode in ("whole", "split"):
        return None, None

    if mode == "chapters":
        numbers = [int(n) for n in (payload.get("chapters") or ())]
        if not numbers:
            raise yt.YouTubeError(
                "no chapters are selected. Tick at least one, or choose 'whole video'."
            )
        for number in numbers:
            meta.chapter(number)  # engine's own bounds check and message
        return None, sorted(set(numbers))

    if mode == "last":
        raw = str(payload.get("last") or "").strip()
        if not raw:
            raise yt.YouTubeError("'last' needs a duration, e.g. 2:00 for the last two minutes")
        seconds = yt.parse_timestamp(raw)
        if seconds <= 0:
            raise yt.YouTubeError("'last' must be greater than zero")
        return (yt.Section(start=seconds, from_end=True, label=f"last {raw}"),), None

    out: list[yt.Section] = []
    for entry in payload.get("ranges") or ():
        start_text = str(entry.get("start") or "").strip()
        end_text = str(entry.get("end") or "").strip()
        if not start_text:
            raise yt.YouTubeError("a range needs a start time")
        start = yt.parse_timestamp(start_text)
        end = None if end_text.lower() in ("", "inf", "end") else yt.parse_timestamp(end_text)
        out.append(yt.Section(start=start, end=end, label=str(entry.get("label") or "")))
    if not out:
        raise yt.YouTubeError("no time range was given")
    return tuple(out), None


def options_from(payload: dict[str, Any], dest: str, cookies: yt.CookieSource) -> yt.DownloadOptions:
    container = (payload.get("container") or "mkv").strip().lower()
    trim = (payload.get("trim") or yt.TRIM_NONE).strip()
    return yt.DownloadOptions(
        dest=dest,
        container=container,
        audio_only=bool(payload.get("audio_only")),
        cookies=cookies,
        overwrite=bool(payload.get("overwrite")),
        trim=trim,
        split_chapters=(payload.get("mode") == "split"),
    )


# --------------------------------------------------------------------------------------
# serialisation
# --------------------------------------------------------------------------------------


def chapter_dict(chapter: yt.Chapter) -> dict[str, Any]:
    return {
        "number": chapter.index + 1,
        "index": chapter.index,
        "title": chapter.title,
        "start": round(chapter.start, 3),
        "end": round(chapter.end, 3),
        "duration": round(chapter.duration, 3),
    }


def format_dict(fmt: yt.FormatInfo) -> dict[str, Any]:
    return {
        "format_id": fmt.format_id,
        "ext": fmt.ext,
        "protocol": fmt.protocol,
        "vcodec": fmt.vcodec,
        "acodec": fmt.acodec,
        "width": fmt.width,
        "height": fmt.height,
        "fps": fmt.fps,
        "tbr": fmt.tbr,
        "filesize": fmt.filesize,
        "note": fmt.format_note,
        "hls": fmt.is_hls,
        "range_addressable": fmt.is_range_addressable,
    }


def meta_dict(meta: yt.VideoMeta) -> dict[str, Any]:
    """Everything the screen draws about one video.

    Titles on this channel carry ``｜`` (U+FF5C) and emoji.  They are handed over as text
    and escaped by the JSON encoder and by Jinja -- never routed through ``--print`` or
    any other channel that would strip them (invariants section 24).
    """
    return {
        "video_id": meta.video_id,
        "title": meta.title,
        "duration": round(meta.duration, 3),
        "uploader": meta.uploader,
        "channel": meta.channel,
        "upload_date": meta.upload_date,
        "webpage_url": meta.webpage_url,
        "availability": meta.availability,
        "is_live": meta.is_live,
        "age": round(meta.age, 1) if meta.age != float("inf") else None,
        "urls_probably_expired": meta.urls_probably_expired,
        "has_chapters": meta.has_chapters,
        "chapters": [chapter_dict(c) for c in meta.chapters],
        "formats": [format_dict(f) for f in meta.formats],
    }


def check_dict(check: yt.Check) -> dict[str, Any]:
    """One preflight verdict, drawn exactly like the render screen's.

    ``o2k.preflight.Check`` carries a title and a detail; the YouTube engine's carries a
    code and one message.  The mapping keeps the message **verbatim** -- the whole point
    of the panel is that the user reads the engine's own numbers.
    """
    return {
        "code": check.code,
        "severity": check.severity,
        "blocking": check.blocking,
        "ok": check.severity == "info",
        "title": check.code.replace("_", " "),
        "detail": check.message,
    }


def section_dict(section: yt.Section, duration: float) -> dict[str, Any]:
    try:
        start, end = section.resolved(duration)
    except yt.YouTubeError:
        start, end = 0.0, 0.0
    return {
        "start": round(start, 3),
        "end": round(end, 3),
        "duration": round(max(0.0, end - start), 3),
        "label": section.label,
        "chapter": None if section.chapter_index is None else section.chapter_index + 1,
        "from_end": section.from_end,
        "spec": section.spec(duration),
        "describe": section.describe(),
    }


def request_dict(request: yt.DownloadRequest) -> dict[str, Any]:
    meta = request.meta
    opts = request.options
    return {
        "video_id": meta.video_id,
        "title": meta.title,
        "video_duration": round(meta.duration, 3),
        "dest": request.dest.linux,
        "dest_win": request.dest.win,
        "container": opts.container,
        "audio_only": opts.audio_only,
        "trim": opts.trim,
        "overwrite": opts.overwrite,
        "split_chapters": opts.split_chapters,
        "format_id": request.selection.format_id,
        "format_desc": request.selection.describe(),
        "formats": [format_dict(f) for f in request.selection.formats],
        "full_bytes": request.selection.full_bytes,
        "planned_bytes": request.planned_bytes,
        "planned_duration": round(request.planned_duration, 3),
        "has_sections": request.has_sections,
        "cookies": {
            "usable": request.cookies.usable,
            "message": request.cookies.message,
            "effective": request.cookies.effective.describe(),
        },
        "units": [
            {
                "index": u.index,
                "kind": u.kind,
                "label": u.label,
                "planned_bytes": u.planned_bytes,
                "planned_duration": round(u.planned_duration, 3),
                "work_dir": u.work_dir.linux,
                "section": None if u.section is None else section_dict(u.section, meta.duration),
            }
            for u in request.units
        ],
    }


def outcome_dict(outcome: yt.SectionOutcome) -> dict[str, Any]:
    """``--download-sections`` padding, in full.

    Head-only, real and variable: 2.4 s measured at 2160p, 10.0 s on a 480p source
    (invariants section 22).  Every number the user needs to understand what they got is
    here, plus the engine's own sentence.
    """
    return {
        "requested_start": round(outcome.requested_start, 3),
        "requested_end": round(outcome.requested_end, 3),
        "requested_duration": round(outcome.requested_duration, 3),
        "delivered_duration": round(outcome.delivered_duration, 3),
        "head_pad": round(outcome.head_pad, 3),
        "actual_start": round(outcome.actual_start, 3),
        "video_first_pts": round(outcome.video_first_pts, 3),
        "actual_video_start": round(outcome.actual_video_start, 3),
        "local_offset_of_request": round(outcome.local_offset_of_request, 3),
        "describe": outcome.describe(),
    }


def trim_dict(trim: yt.TrimResult) -> dict[str, Any]:
    return {
        "applied": trim.applied,
        "requested_start": round(trim.requested_start, 3),
        "resolved_start": round(trim.resolved_start, 3),
        "overshoot": round(trim.overshoot, 3),
        "duration": round(trim.duration, 3),
        "message": trim.message,
        "max_overshoot": yt.MAX_SNAP_OVERSHOOT,
    }


def part_files(request: yt.DownloadRequest) -> list[dict[str, Any]]:
    """The ``.part`` files still sitting in the work directories, with sizes.

    A cancelled download is a *tree kill*, not a graceful stop (invariants section 26), so
    what survives is yt-dlp's own resume file.  The screen must name it rather than say
    "cancelled" and leave the user guessing whether 281 MB was thrown away.

    The directories come from the engine (``DownloadUnit.work_dir``); this only lists
    them.  There is no engine call that does it, which is the one gap this module fills.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for unit in request.units:
        work = unit.work_dir
        if work.linux in seen:
            continue
        seen.add(work.linux)
        try:
            names = sorted(os.listdir(work.linux))
        except OSError:
            continue
        for name in names:
            if not name.endswith((".part", ".ytdl")):
                continue
            path = work.joinpath(name)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            out.append({"path": path.linux, "name": name, "size": size})
    return out


# --------------------------------------------------------------------------------------
# the job record
# --------------------------------------------------------------------------------------


@dataclass
class YtJobRecord(JobRecord):
    """One download attempt.

    Subclasses ``state.JobRecord`` so that everything the render screen already has --
    the listener set, the progress history, the log ring, ``elapsed``, ``active`` -- works
    unchanged, and so ``/ws/job/<id>`` needs no knowledge that this is a download.
    """

    video_id: str = ""
    video_title: str = ""
    dest: str = ""
    container: str = "mkv"
    trim: str = yt.TRIM_NONE
    request: yt.DownloadRequest | None = None
    plan: dict[str, Any] = field(default_factory=dict)
    yt_result: yt.JobResult | None = None
    partials: list[dict[str, Any]] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return "youtube"

    @property
    def page_url(self) -> str:
        return f"/download/{self.id}"

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "kind": "youtube",
            "video_id": self.video_id,
            "video_title": self.video_title,
            "session_label": self.video_title,
            "dest": self.dest,
            "container": self.container,
            "trim": self.trim,
            "state": self.state,
            "active": self.active,
            "outputs": list(self.outputs),
            "planned_duration": round(self.planned_duration, 2),
            "planned_bytes": self.planned_bytes,
            "elapsed": round(self.elapsed, 1),
            "error": self.error,
            "log": list(self.log),
            "progress": self.progress_dict(),
            "plan": self.plan,
        }
        result = self.yt_result
        if result is not None:
            d["result"] = {
                "status": result.status,
                "ok": result.ok,
                "elapsed": round(result.elapsed, 1),
                "messages": list(result.messages),
                "stderr_tail": list(result.stderr_tail),
                "partials": list(self.partials),
                "units": [
                    {
                        "unit": u.unit,
                        "kind": u.kind,
                        "status": u.status,
                        "published": u.published,
                        "outputs": [
                            {
                                "path": p.linux,
                                "name": p.name,
                                "size": u.sizes[i] if i < len(u.sizes) else 0,
                            }
                            for i, p in enumerate(u.outputs)
                        ],
                        "duration": round(u.duration, 2),
                        "size": u.size,
                        "message": u.message,
                        "verification": list(u.verification),
                        "section": None if u.section is None else outcome_dict(u.section),
                        "trim": None if u.trim is None else trim_dict(u.trim),
                    }
                    for u in result.units
                ],
            }
        return d


# --------------------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------------------


@dataclass
class RecentVideo:
    video_id: str
    title: str
    duration: float
    chapters: int
    seen: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "duration": round(self.duration, 1),
            "chapters": self.chapters,
            "seen": round(self.seen, 1),
        }


class YouTubeState:
    """Everything the YouTube screen keeps between requests.

    Deliberately thin.  The metadata cache lives in the engine (a warm read measured
    0.000 s against 6.27 s cold), so nothing is duplicated here except the small
    session-scoped list of videos that have been opened -- the engine's cache cannot be
    enumerated, so that list is the only "recent" the screen can offer.
    """

    def __init__(self, app: AppState, dest: str | None = None) -> None:
        self.app = app
        self.lock = threading.RLock()
        self.dest = dest or os.environ.get("O2K_YT_DEST") or yt.DEFAULT_DEST
        self.cookie_mode = "browser"
        self.cookie_file = ""
        self.browser = "edge"
        self.recent: list[RecentVideo] = []
        self._status: yt.CookieStatus | None = None
        self._status_key: tuple[str, str] | None = None
        self._status_at = 0.0

    # -- destination ---------------------------------------------------------------

    def set_dest(self, dest: str) -> str:
        value = (dest or "").strip()
        if not value:
            raise ValueError("the destination cannot be empty")
        if not value.startswith("/"):
            raise ValueError(
                f"{value!r} is not a WSL path. Use /mnt/d/... -- the engine translates it "
                "to a Windows path itself."
            )
        if _forbidden(value):
            raise ValueError(
                f"refusing {value}: {FORBIDDEN_DEST} holds the irreplaceable GoPro sources "
                "and merged outputs. The engine's preflight blocks this too, but only "
                "after planning has already created a work folder there -- so this screen "
                "refuses it first. Downloads go somewhere else entirely."
            )
        with self.lock:
            self.dest = value.rstrip("/") or "/"
        return self.dest

    # -- cookies -------------------------------------------------------------------

    def source(self) -> yt.CookieSource:
        with self.lock:
            return cookie_source(self.cookie_mode, self.cookie_file, self.browser)

    def set_cookies(self, mode: str, cookie_file: str = "") -> None:
        """Change the auth choice.  A no-op when nothing actually changed.

        Every plan re-sends the current choice, and discarding the probe verdict on each
        one would mean a fresh yt-dlp cookie-extractor spawn per keystroke of planning.
        """
        if mode not in ("browser", "file", "off"):
            raise ValueError(f"unknown cookie mode {mode!r}")
        value = (cookie_file or "").strip()
        with self.lock:
            if mode == self.cookie_mode and value == self.cookie_file:
                return
            self.cookie_mode = mode
            self.cookie_file = value
            self._status = None
            self._status_key = None

    def cookie_status(self, *, refresh: bool = False) -> yt.CookieStatus:
        """Probe cookie availability offline, and remember the verdict.

        Blocking (it spawns yt-dlp with no URL); call it on the pool.  The expected
        answer on this machine is *not usable*, because Edge holds an exclusive lock on
        its cookie database and this app is what opened Edge.  That is a note, not a
        failure: the download proceeds anonymously.
        """
        key = (self.cookie_mode, self.cookie_file)
        with self.lock:
            fresh = (
                self._status is not None
                and self._status_key == key
                and (time.time() - self._status_at) < COOKIE_TTL
            )
            if fresh and not refresh:
                return self._status  # type: ignore[return-value]
        status = yt.probe_cookies(self.source())
        with self.lock:
            self._status = status
            self._status_key = key
            self._status_at = time.time()
        return status

    def cached_status(self) -> yt.CookieStatus | None:
        """The last probe verdict, or ``None`` if nothing has been probed yet.

        Lets a page render immediately and fill the cookie note in afterwards, instead of
        holding the first paint for a yt-dlp spawn.
        """
        with self.lock:
            if self._status is not None and self._status_key == (self.cookie_mode, self.cookie_file):
                return self._status
        return None

    def cookie_dict(self, status: yt.CookieStatus) -> dict[str, Any]:
        return {
            "mode": self.cookie_mode,
            "file": self.cookie_file,
            "browser": self.browser,
            "usable": status.usable,
            "message": status.message,
            "requested": status.source.describe(),
            "effective": status.effective.describe(),
            "anonymous": not status.usable,
            "checked_at": round(self._status_at, 1),
        }

    # -- metadata ------------------------------------------------------------------

    def meta(self, url: str, *, refresh: bool = False) -> yt.VideoMeta:
        """Fetch (or read from the engine's cache) one video's metadata.  Blocking."""
        text = (url or "").strip()
        if not text:
            raise yt.YouTubeError("paste a YouTube URL or an 11-character video id")
        meta = yt.fetch_metadata(text, refresh=refresh, cookies=self.source())
        self.remember(meta)
        return meta

    def remember(self, meta: yt.VideoMeta) -> None:
        with self.lock:
            self.recent = [r for r in self.recent if r.video_id != meta.video_id]
            self.recent.insert(
                0,
                RecentVideo(
                    video_id=meta.video_id,
                    title=meta.title,
                    duration=meta.duration,
                    chapters=len(meta.chapters),
                    seen=time.time(),
                ),
            )
            del self.recent[12:]

    # -- planning ------------------------------------------------------------------

    def plan(self, payload: dict[str, Any]) -> tuple[yt.DownloadRequest, tuple[yt.Check, ...]]:
        """Plan + preflight one selection.  Blocking; several yt-dlp calls.

        ``raise_on_block=False``: a blocking verdict is something the screen *renders*,
        with the engine's numbers, not an exception the user never sees.
        """
        url = str(payload.get("video_id") or payload.get("url") or "").strip()
        meta = self.meta(url, refresh=bool(payload.get("refresh")))
        sections, chapters = sections_from(payload, meta)
        dest = str(payload.get("dest") or self.dest)
        if payload.get("dest"):
            try:
                self.set_dest(dest)
            except ValueError as exc:
                raise yt.YouTubeError(str(exc)) from exc
            dest = self.dest
        elif _forbidden(dest):  # pragma: no cover - defensive; set_dest already refuses
            raise yt.YouTubeError(f"refusing to plan into {dest}")
        mode = payload.get("cookies_mode")
        if mode:
            self.set_cookies(str(mode), str(payload.get("cookies_file") or ""))
        options = options_from(payload, dest, self.source())
        request = yt.plan_download(
            meta, options=options, sections=sections, chapters=chapters
        )
        checks = yt.preflight(request, raise_on_block=False)
        return request, checks

    # -- jobs ----------------------------------------------------------------------

    def start(self, request: yt.DownloadRequest, plan: dict[str, Any]) -> YtJobRecord:
        """Register and launch a download.

        The id comes from :class:`o2k.youtube.DownloadJob` itself: it is embedded in the
        work directory the PowerShell tree kill matches on, so an id from anywhere else
        would identify nothing.
        """
        app = self.app
        job = yt.DownloadJob(
            request,
            on_progress=lambda p: on_progress(p),
            on_log=lambda line: on_log(line),
            index=app.keyframe_index,
        )
        record = YtJobRecord(
            id=job.job_id,
            session_id=request.meta.video_id,
            session_label=request.meta.title,
            outputs=(request.dest.linux,),
            planned_duration=request.planned_duration,
            planned_bytes=request.planned_bytes,
            video_id=request.meta.video_id,
            video_title=request.meta.title,
            dest=request.dest.linux,
            container=request.options.container,
            trim=request.options.trim,
            # The base field, not a second one: /api/job/<id>/cancel reaches for
            # ``record.job`` and cancellation has to work here exactly as it does for a
            # render -- more so, since this cancel is a process-tree kill.
            job=job,
            request=request,
            plan=plan,
        )
        loop = app.loop

        def on_progress(p: Progress) -> None:
            record.latest = p
            record.history.append({"t": round(record.elapsed, 1), **record.progress_dict()})
            publish_event(loop, record, {"type": "progress", **record.as_dict()})

        def on_log(line: str) -> None:
            record.log.append(line)
            publish_event(loop, record, {"type": "log", "line": line, "state": record.state})

        with app.lock:
            app.jobs[record.id] = record

        def run() -> None:
            record.state = JobState.RUNNING
            publish_event(loop, record, {"type": "state", **record.as_dict()})
            try:
                result = job.run()
                record.yt_result = result
                record.state = result.status
            except Exception as exc:
                log.exception("download job %s failed", record.id)
                record.state = JobState.FAILED
                record.error = f"{type(exc).__name__}: {exc}"
            finally:
                record.finished = time.time()
                try:
                    record.partials = part_files(request)
                except Exception:  # pragma: no cover - reporting must not fail a job
                    log.debug("could not list .part files", exc_info=True)
                publish_event(loop, record, {"type": "done", **record.as_dict()})

        app.pool.submit(run)
        return record


def cancel_note(record: YtJobRecord) -> str:
    """What cancelling actually does here, in one sentence, for the screen."""
    return (
        "Cancelling kills the yt-dlp/ffmpeg process tree from PowerShell, matched on this "
        "job's work directory. It is not the render screen's polite 'q' -- yt-dlp does not "
        "forward stdin to the ffmpeg it spawns -- so it takes about a second to take "
        "effect (measured 1.1 s, zero survivors). The .part file is preserved and is "
        "yt-dlp's own resume point; it is never deleted."
    )


__all__ = [
    "COOKIE_TTL",
    "MODES",
    "RecentVideo",
    "YouTubeState",
    "YtJobRecord",
    "cancel_note",
    "chapter_dict",
    "check_dict",
    "cookie_source",
    "format_dict",
    "meta_dict",
    "options_from",
    "outcome_dict",
    "part_files",
    "request_dict",
    "section_dict",
    "sections_from",
    "trim_dict",
]
