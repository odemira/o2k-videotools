"""FastAPI app: five screens, a JSON API for the interactive bits, one WebSocket.

Pages are server-rendered so a reload always lands on the truth -- particularly the render
screen, which has to survive a reload thirty minutes into a job.  JavaScript only adds the
things HTML cannot do: the drag on the seam picker, the YouTube chapter picker, and the
live progress socket.

The YouTube screen shares the job machinery wholesale -- ``/ws/job/<id>``,
``/api/job/<id>`` and ``/api/job/<id>/cancel`` serve a download exactly as they serve a
render, because ``o2k.youtube.DownloadJob`` normalises its progress into the same
``jobs.Progress`` type.

Bound to 127.0.0.1 by the launcher.  This process can write to irreplaceable footage, so
nothing here listens on anything else.
"""

from __future__ import annotations

import logging
import mimetypes
import os
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import youtube as yt
from ..grouping import IncompatibleGroupError
from ..jobs import JobState
from . import thumbstrip, ytstate
from .state import AppState, hms, hmsf, human_bytes, iso_dates

log = logging.getLogger("o2k.web")

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "templates"
STATIC = HERE / "static"

#: Directories a ``/thumb`` request may read from.  Anything else is a 403 -- the browser
#: must never be able to turn this process into a general file reader.
_THUMB_ROOTS: list[str] = []


def create_app(state: AppState | None = None, **kwargs: Any) -> FastAPI:
    app = FastAPI(title="o2k", docs_url=None, redoc_url=None, openapi_url=None)
    st = state or AppState(**kwargs)
    app.state.o2k = st

    templates = Jinja2Templates(directory=str(TEMPLATES))
    templates.env.filters["hms"] = hms
    templates.env.filters["hmsf"] = hmsf
    templates.env.filters["bytes"] = human_bytes
    templates.env.filters["dates"] = iso_dates
    templates.env.globals["notices"] = session_notices
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

    _THUMB_ROOTS.clear()
    _THUMB_ROOTS.extend(_thumb_roots())

    def page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
        base = {
            "request": request,
            "state": st,
            "scan": st.scan_state,
            "active_jobs": st.active_jobs(),
            "thumbs_ok": thumbstrip.engine_available(),
        }
        base.update(ctx)
        return templates.TemplateResponse(name, base)

    # ---------------------------------------------------------------- lifecycle

    @app.on_event("startup")
    async def _startup() -> None:
        import asyncio

        st.loop = asyncio.get_running_loop()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        st.shutdown()

    # ---------------------------------------------------------------- 1. sources

    @app.get("/", response_class=HTMLResponse)
    async def sources(request: Request) -> HTMLResponse:
        if not st.cards and not st.card_error:
            await st.run_blocking(st.refresh_cards)
        by_reason: dict[str, list] = {}
        if st.scan is not None:
            for entry in st.scan.skipped:
                by_reason.setdefault(entry.reason, []).append(entry)
        return page(
            request,
            "sources.html",
            scan_result=st.scan,
            skipped_by_reason=sorted(by_reason.items()),
            cards=st.cards,
        )

    @app.post("/api/scan")
    async def api_scan(payload: dict = Body(default={})) -> JSONResponse:
        root = (payload or {}).get("root") or None
        st.start_scan(root)
        return JSONResponse(st.scan_state.as_dict())

    @app.get("/api/scan")
    async def api_scan_state() -> JSONResponse:
        d = st.scan_state.as_dict()
        d["has_result"] = st.scan is not None
        if st.sessionset is not None:
            d["sessions"] = len(st.sessionset.sessions)
        return JSONResponse(d)

    @app.post("/api/cards/refresh")
    async def api_cards() -> JSONResponse:
        cards = await st.run_blocking(st.refresh_cards)
        return JSONResponse(
            {
                "cards": [{"label": c.label, "path": str(getattr(c, "directory", ""))} for c in cards],
                "error": st.card_error,
            }
        )

    # ---------------------------------------------------------------- 2. sessions

    @app.get("/sessions", response_class=HTMLResponse)
    async def sessions(request: Request) -> HTMLResponse:
        if st.sessionset is None:
            return RedirectResponse("/", status_code=303)
        return page(request, "sessions.html", sessions=st.sessionset.sessions, ss=st.sessionset)

    @app.post("/api/sessions/{session_id}/split")
    async def api_split(session_id: str, payload: dict = Body(...)) -> JSONResponse:
        at = int(payload.get("at", 0))
        try:
            st.split_session(session_id, at)
            thumbstrip.forget(session_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"ok": True})

    @app.post("/api/sessions/join")
    async def api_join(payload: dict = Body(...)) -> JSONResponse:
        first, second = payload.get("first"), payload.get("second")
        allow = bool(payload.get("allow_incompatible"))
        if not first or not second:
            raise HTTPException(400, "join needs two session ids")
        try:
            st.join_sessions(first, second, allow_incompatible=allow)
            thumbstrip.forget(first)
            thumbstrip.forget(second)
        except IncompatibleGroupError as exc:
            # The engine's verdict, with its own suggested resolutions -- not "error".
            compat = getattr(exc, "compat", None)
            return JSONResponse(
                {
                    "ok": False,
                    "incompatible": True,
                    "message": str(exc),
                    "reasons": list(getattr(compat, "reasons", ()) or ()),
                    "resolutions": [
                        {
                            "action": r.action,
                            "label": r.label,
                            "detail": r.detail,
                            "lossy": r.lossy,
                            "cost": r.cost,
                        }
                        for r in (compat.resolutions() if compat is not None else ())
                    ],
                },
                status_code=409,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"ok": True})

    # ---------------------------------------------------------------- 3. seam picker

    @app.get("/session/{session_id}", response_class=HTMLResponse)
    async def session_page(request: Request, session_id: str) -> HTMLResponse:
        try:
            session = st.session(session_id)
        except KeyError:
            raise HTTPException(404, f"no session {session_id}") from None
        edit = await st.run_blocking(st.edit_for, session_id)
        plan = await st.run_blocking(edit.plan, index=st.keyframe_index)
        return page(
            request,
            "seams.html",
            session=session,
            edit=edit,
            seams=edit.seams(),
            plan=plan,
            payload=_session_payload(st, session_id),
        )

    @app.get("/api/session/{session_id}")
    async def api_session(session_id: str) -> JSONResponse:
        try:
            return JSONResponse(await st.run_blocking(_session_payload, st, session_id))
        except KeyError:
            raise HTTPException(404, f"no session {session_id}") from None

    @app.post("/api/session/{session_id}/cuts")
    async def api_add_cut(session_id: str, payload: dict = Body(...)) -> JSONResponse:
        edit = st.edit_for(session_id)
        try:
            edit.add_cut(float(payload["start"]), float(payload["end"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(400, f"bad cut: {exc}") from exc
        return JSONResponse(await st.run_blocking(_session_payload, st, session_id))

    @app.delete("/api/session/{session_id}/cuts/{index}")
    async def api_del_cut(session_id: str, index: int) -> JSONResponse:
        edit = st.edit_for(session_id)
        try:
            edit.remove_cut(index)
        except IndexError as exc:
            raise HTTPException(404, str(exc)) from exc
        return JSONResponse(await st.run_blocking(_session_payload, st, session_id))

    @app.post("/api/session/{session_id}/cuts/clear")
    async def api_clear_cuts(session_id: str) -> JSONResponse:
        st.edit_for(session_id).clear()
        return JSONResponse(await st.run_blocking(_session_payload, st, session_id))

    @app.get("/api/session/{session_id}/seam/{index}")
    async def api_seam(
        session_id: str, index: int, window: float = Query(thumbstrip.WINDOW)
    ) -> JSONResponse:
        edit = st.edit_for(session_id)
        try:
            strip = await st.run_blocking(
                thumbstrip.seam_strip, edit, index, window=window
            )
        except IndexError as exc:
            raise HTTPException(404, str(exc)) from exc
        return JSONResponse(strip)

    @app.post("/api/session/{session_id}/prewarm")
    async def api_prewarm(session_id: str) -> JSONResponse:
        edit = st.edit_for(session_id)
        return JSONResponse(await st.run_blocking(thumbstrip.start_prewarm, edit))

    @app.get("/api/session/{session_id}/prewarm")
    async def api_prewarm_state(session_id: str) -> JSONResponse:
        return JSONResponse(thumbstrip.prewarm_status(session_id))

    @app.get("/thumb")
    async def thumb(p: str = Query(...)) -> FileResponse:
        real = os.path.realpath(p)
        if not any(real.startswith(root) for root in _THUMB_ROOTS):
            raise HTTPException(403, "not a thumbnail path")
        if not os.path.isfile(real):
            raise HTTPException(404, "no such thumbnail")
        media = mimetypes.guess_type(real)[0] or "image/jpeg"
        return FileResponse(real, media_type=media)

    # ---------------------------------------------------------------- 4. render

    @app.get("/session/{session_id}/render", response_class=HTMLResponse)
    async def render_page(request: Request, session_id: str) -> HTMLResponse:
        try:
            st.session(session_id)
        except KeyError:
            raise HTTPException(404, f"no session {session_id}") from None
        split = request.query_params.get("split") in ("1", "true", "on")
        try:
            request_obj, report, session, edit = await st.run_blocking(
                st.build_request, session_id, split_output=split
            )
        except Exception as exc:
            return page(
                request,
                "render.html",
                session=st.session(session_id),
                prepare_error=f"{type(exc).__name__}: {exc}",
                report=None,
                req=None,
                split=split,
            )
        return page(
            request,
            "render.html",
            session=session,
            edit=edit,
            req=request_obj,
            report=report,
            split=split,
            prepare_error="",
        )

    @app.post("/api/session/{session_id}/render")
    async def api_render(session_id: str, payload: dict = Body(default={})) -> JSONResponse:
        payload = payload or {}
        split = bool(payload.get("split_output"))
        force = bool(payload.get("force"))
        try:
            request_obj, report, session, _edit = await st.run_blocking(
                st.build_request, session_id, name=payload.get("name") or None, split_output=split
            )
        except KeyError:
            raise HTTPException(404, f"no session {session_id}") from None
        except Exception as exc:
            raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
        if report.blockers and not force:
            return JSONResponse(
                {"ok": False, "blocked": True, "report": _report_dict(report)}, status_code=409
            )
        record = st.start_job(request_obj, session)
        return JSONResponse({"ok": True, "job_id": record.id})

    @app.get("/render/{job_id}", response_class=HTMLResponse)
    async def job_page(request: Request, job_id: str) -> HTMLResponse:
        try:
            record = st.job(job_id)
        except KeyError:
            raise HTTPException(404, f"no job {job_id}") from None
        return page(request, "job.html", record=record, snapshot=record.as_dict())

    @app.get("/api/job/{job_id}")
    async def api_job(job_id: str) -> JSONResponse:
        try:
            return JSONResponse(st.job(job_id).as_dict())
        except KeyError:
            raise HTTPException(404, f"no job {job_id}") from None

    @app.get("/api/jobs")
    async def api_jobs() -> JSONResponse:
        return JSONResponse({"jobs": [r.as_dict() for r in st.jobs.values()]})

    @app.post("/api/job/{job_id}/cancel")
    async def api_cancel(job_id: str) -> JSONResponse:
        try:
            record = st.job(job_id)
        except KeyError:
            raise HTTPException(404, f"no job {job_id}") from None
        if record.job is not None and record.active:
            # Blocking: a render writes `q` and waits, a download runs a PowerShell tree
            # kill (measured 1.1 s).  Either can outlive the job itself -- the download
            # above finished *during* its own cancel -- so the terminal state the job
            # thread wrote must not be overwritten with "cancelling" afterwards.
            await st.run_blocking(record.job.cancel)
            if not record.finished:
                record.state = JobState.CANCELLING
        return JSONResponse(record.as_dict())

    @app.websocket("/ws/job/{job_id}")
    async def ws_job(ws: WebSocket, job_id: str) -> None:
        import asyncio

        await ws.accept()
        try:
            record = st.job(job_id)
        except KeyError:
            await ws.send_json({"type": "error", "message": f"no job {job_id}"})
            await ws.close()
            return
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        record.listeners.add(queue)
        try:
            # Always open with the full current state: a page reloaded thirty minutes in
            # must redraw completely before the next sample arrives.
            await ws.send_json({"type": "snapshot", **record.as_dict()})
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=10.0)
                except TimeoutError:
                    await ws.send_json({"type": "tick", "elapsed": round(record.elapsed, 1),
                                        "state": record.state})
                    continue
                await ws.send_json(payload)
                if payload.get("type") == "done":
                    break
        except WebSocketDisconnect:
            pass
        except Exception:  # pragma: no cover
            log.exception("job socket %s failed", job_id)
        finally:
            record.listeners.discard(queue)
            try:
                await ws.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- 5. youtube

    @app.get("/youtube", response_class=HTMLResponse)
    async def youtube_home(request: Request) -> HTMLResponse:
        yts = st.youtube
        status = yts.cached_status()
        return page(
            request,
            "yt.html",
            yts=yts,
            recent=[r.as_dict() for r in yts.recent],
            cookie=None if status is None else yts.cookie_dict(status),
            default_dest=yt.DEFAULT_DEST,
        )

    @app.get("/youtube/{video_id}", response_class=HTMLResponse)
    async def youtube_video(request: Request, video_id: str) -> HTMLResponse:
        """One video, server-rendered from the engine's metadata cache.

        A warm cache read was measured at 0.000 s against 6.27 s cold, so this is a
        normal page load and not something that has to be fetched by script.  It still
        goes through the pool: a *cold* read shells out to yt-dlp.
        """
        yts = st.youtube
        refresh = request.query_params.get("refresh") in ("1", "true", "on")
        meta = None
        error = ""
        try:
            meta = await st.run_blocking(yts.meta, video_id, refresh=refresh)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        status = yts.cached_status()
        return page(
            request,
            "ytvideo.html",
            yts=yts,
            video_id=video_id,
            meta=meta,
            payload=None if meta is None else ytstate.meta_dict(meta),
            meta_error=error,
            cookie=None if status is None else yts.cookie_dict(status),
            trim_keyframe=yt.TRIM_KEYFRAME,
            max_overshoot=yt.MAX_SNAP_OVERSHOOT,
        )

    @app.post("/api/yt/meta")
    async def api_yt_meta(payload: dict = Body(...)) -> JSONResponse:
        url = str((payload or {}).get("url") or "")
        refresh = bool((payload or {}).get("refresh"))
        try:
            meta = await st.run_blocking(st.youtube.meta, url, refresh=refresh)
        except yt.YouTubeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
        return JSONResponse({"ok": True, "video": ytstate.meta_dict(meta)})

    @app.get("/api/yt/cookies")
    async def api_yt_cookies(refresh: bool = Query(False)) -> JSONResponse:
        """The offline cookie probe.

        Not an error path.  ``--cookies-from-browser edge`` fails whenever Edge is
        running and this app is what launched Edge, so "unavailable, continuing
        anonymously" is the expected answer and is reported as a note.
        """
        yts = st.youtube
        status = await st.run_blocking(yts.cookie_status, refresh=refresh)
        return JSONResponse(yts.cookie_dict(status))

    @app.post("/api/yt/cookies")
    async def api_yt_set_cookies(payload: dict = Body(...)) -> JSONResponse:
        yts = st.youtube
        try:
            yts.set_cookies(
                str((payload or {}).get("mode") or "browser"),
                str((payload or {}).get("file") or ""),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        status = await st.run_blocking(yts.cookie_status, refresh=True)
        return JSONResponse(yts.cookie_dict(status))

    @app.post("/api/yt/dest")
    async def api_yt_dest(payload: dict = Body(...)) -> JSONResponse:
        try:
            dest = st.youtube.set_dest(str((payload or {}).get("dest") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"ok": True, "dest": dest})

    @app.post("/api/yt/plan")
    async def api_yt_plan(payload: dict = Body(...)) -> JSONResponse:
        """Plan + preflight, without downloading anything.

        Several yt-dlp invocations (format resolution, output-name prediction) and a
        cookie probe, all offline and all on the pool.
        """
        try:
            request_obj, checks = await st.run_blocking(st.youtube.plan, payload or {})
        except yt.YouTubeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
        return JSONResponse(_yt_plan_dict(request_obj, checks))

    @app.post("/api/yt/download")
    async def api_yt_download(payload: dict = Body(...)) -> JSONResponse:
        try:
            request_obj, checks = await st.run_blocking(st.youtube.plan, payload or {})
        except yt.YouTubeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
        body = _yt_plan_dict(request_obj, checks)
        if body["blocked"]:
            # The engine's verdict stands.  There is no force flag here either.
            return JSONResponse({"ok": False, **body}, status_code=409)
        record = st.youtube.start(request_obj, body["plan"])
        return JSONResponse({"ok": True, "job_id": record.id})

    @app.get("/download/{job_id}", response_class=HTMLResponse)
    async def yt_job_page(request: Request, job_id: str) -> HTMLResponse:
        try:
            record = st.job(job_id)
        except KeyError:
            raise HTTPException(404, f"no job {job_id}") from None
        if not isinstance(record, ytstate.YtJobRecord):
            return RedirectResponse(record.page_url, status_code=303)
        return page(
            request,
            "ytjob.html",
            record=record,
            snapshot=record.as_dict(),
            cancel_note=ytstate.cancel_note(record),
        )


    return app


# --------------------------------------------------------------------------------------
# payload builders
# --------------------------------------------------------------------------------------


def session_notices(session) -> list[dict[str, Any]]:
    """``Clip.problems`` and ``StreamMapPlan.issues``, merged, verbatim, de-duplicated.

    Both sources legitimately report the same fact -- ``gpmd_missing`` shows up as a clip
    problem *and* as a stream-map issue -- and showing it twice makes the user doubt it.
    Nothing is reworded or downgraded here: the clip-level wording wins because it names
    the clip, and the identical map-level line is dropped.
    """
    out: list[dict[str, Any]] = []
    seen: list[str] = []

    def add(code: str, severity: str, message: str, where: str, members) -> None:
        for prior in seen:
            if message in prior or prior in message:
                return
        seen.append(message)
        out.append(
            {
                "code": code,
                "severity": severity,
                "message": message,
                "where": where,
                "members": list(members),
            }
        )

    for p in session.all_problems:
        add(p.code, p.severity, p.message, p.where, p.members)
    plan = session.map_plan
    if plan is not None:
        for i in plan.issues:
            add(i.code, i.severity, i.message, "", i.members)
    return out



def _yt_plan_dict(request_obj, checks) -> dict[str, Any]:
    """One planned retrieval and its preflight, whole.

    Never collapsed: a blocking check is rendered with the engine's own message and its
    own numbers, exactly as the render screen renders ``preflight.Check``.
    """
    rows = [ytstate.check_dict(c) for c in checks]
    return {
        "ok": True,
        "blocked": any(r["blocking"] for r in rows),
        "counts": {
            "block": sum(1 for r in rows if r["severity"] == "block"),
            "warning": sum(1 for r in rows if r["severity"] == "warning"),
            "info": sum(1 for r in rows if r["severity"] == "info"),
        },
        "plan": ytstate.request_dict(request_obj),
        "checks": rows,
    }


def _thumb_roots() -> list[str]:
    """The only directories ``/thumb`` will read.

    The thumbnail cache is the authority; ``~/.cache/o2k`` is kept as a fallback for when
    ``o2k.thumbs`` has not loaded.  Anything outside these is a 403, so a crafted URL can
    never turn this process into a general file reader over 1.2 TB of footage.
    """
    roots = [os.path.realpath(os.path.expanduser("~/.cache/o2k"))]
    root = thumbstrip.cache_root()
    if root:
        roots.append(root)
    val = os.environ.get("O2K_THUMB_DIR")
    if val:
        roots.append(os.path.realpath(val))
    return sorted({r for r in roots if r})


def _report_dict(report) -> dict[str, Any]:
    """Preflight, whole.  Never collapsed to a boolean or a single string."""
    return {
        "ok": report.ok,
        "summary": report.summary(),
        "notes": list(report.notes),
        "checks": [
            {
                "code": c.code,
                "ok": c.ok,
                "severity": c.severity,
                "blocking": c.blocking,
                "title": c.title,
                "detail": c.detail,
            }
            for c in report.checks
        ],
    }


def _session_payload(st: AppState, session_id: str) -> dict[str, Any]:
    """Everything the seam picker draws, in virtual-timeline seconds."""
    session = st.session(session_id)
    edit = st.edit_for(session_id)
    plan = edit.plan(index=st.keyframe_index)
    return {
        "id": session.id,
        "label": session.label,
        "suggested_name": session.suggested_name,
        "camera": session.camera,
        "duration": round(edit.duration, 3),
        "members": [
            {
                "index": m.index,
                "name": m.name,
                "offset": round(m.offset, 3),
                "duration": round(m.duration, 3),
                "end": round(m.end, 3),
                "size": m.size,
                "clip": _clip_of(session, m.name),
            }
            for m in edit.members
        ],
        "seams": [s.as_dict() for s in edit.seams()],
        "cuts": [
            {"index": i, "start": round(a, 3), "end": round(b, 3), "duration": round(b - a, 3)}
            for i, (a, b) in enumerate(edit.cuts)
        ],
        "keeps": [{"start": round(a, 3), "end": round(b, 3)} for a, b in edit.keeps()],
        "plan": {
            "planned_duration": round(plan.planned_duration, 3),
            "planned_bytes": plan.planned_bytes,
            "segments": len(plan.segments),
            "files_used": len(plan.files_used),
            "dropped_members": [m.name for m in plan.dropped_members],
            "snaps": [
                {
                    "requested": round(s.requested, 3),
                    "resolved": round(s.resolved, 3),
                    "delta": round(s.delta, 3),
                    "kind": s.kind,
                    "file": s.file,
                    "moved": s.moved,
                    "text": s.describe(),
                }
                for s in plan.snaps
            ],
            "notes": [
                {"code": n.code, "severity": n.severity, "message": n.message, "where": n.where}
                for n in plan.notes
            ],
        },
        "problems": [
            {
                "code": p.code,
                "severity": p.severity,
                "message": p.message,
                "where": p.where,
                "members": list(p.members),
            }
            for p in session.all_problems
        ],
        "map_issues": _map_issues(session),
    }


def _map_issues(session) -> list[dict[str, Any]]:
    plan = session.map_plan
    if plan is None:
        return []
    return [
        {
            "code": i.code,
            "severity": i.severity,
            "message": i.message,
            "members": list(i.members),
        }
        for i in plan.issues
    ]


def _clip_of(session, filename: str) -> int | None:
    for clip in session.clips:
        if filename in clip.filenames:
            return clip.number
    return None
