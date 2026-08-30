"""The one seam between the UI and ``o2k.thumbs``.

The engine does all the work: :func:`o2k.thumbs.thumbnailer_for_media` builds the member
offsets with the *same* ``timeline.members_from_media`` the render plan uses, so a
thumbnail's ``virtual_time`` and a cut's virtual time are the same number by construction.
Nothing here recomputes a position.

This module exists for two reasons only:

1. **JPEGs live on disk and the browser needs URLs.**  Frame paths are turned into
   ``/thumb?p=...`` links, and :data:`cache_root` is what that route validates against, so
   the app can never be talked into serving an arbitrary file.
2. **A thumbnail failure must degrade the picker, not break it.**  If ``o2k.thumbs`` is
   missing or an extraction fails, the strip comes back ``available: false`` with the
   reason, and the UI draws a live time ruler instead.  The drag, the snapping and the cut
   maths never depend on a picture existing.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

log = logging.getLogger("o2k.web.thumbs")

#: Half-width of a seam strip, in seconds.  Twelve seconds either side is enough to see a
#: chequered flag before the stop and the pit exit after it, and costs a second or two.
WINDOW = 12.0

_lock = threading.Lock()
_thumbnailers: dict[str, Any] = {}
_prewarm: dict[str, Any] = {}


def _engine():
    try:
        from .. import thumbs as engine

        return engine
    except Exception as exc:  # pragma: no cover - only while thumbs.py is absent
        log.debug("o2k.thumbs unavailable: %s", exc)
        return None


def engine_available() -> bool:
    return _engine() is not None


def cache_root() -> str | None:
    """The directory ``/thumb`` is allowed to serve from."""
    engine = _engine()
    if engine is None:
        return None
    try:
        return os.path.realpath(engine.thumb_cache_dir())
    except Exception:
        return None


def thumbnailer_for(edit) -> Any:
    """One :class:`~o2k.thumbs.Thumbnailer` per session, built once and kept.

    Building it probes nothing new -- it reuses the ``MediaInfo`` the scan already has --
    but it does own the tile cache handle, so sharing one across every strip of a session
    is what makes the second seam open instantly.
    """
    engine = _engine()
    if engine is None:
        return None
    with _lock:
        existing = _thumbnailers.get(edit.session_id)
    if existing is not None:
        return existing
    made = engine.thumbnailer_for_media(list(edit.infos))
    with _lock:
        _thumbnailers.setdefault(edit.session_id, made)
        return _thumbnailers[edit.session_id]


def forget(session_id: str) -> None:
    """Drop cached state for a session whose membership changed (a split or a join)."""
    with _lock:
        _thumbnailers.pop(session_id, None)
        task = _prewarm.pop(session_id, None)
    if task is not None:
        try:
            task.cancel()
        except Exception:
            pass


def seam_strip(edit, seam_index: int, *, window: float = WINDOW) -> dict[str, Any]:
    """Frames either side of one seam, in virtual-timeline coordinates.

    Never raises for a thumbnail problem: the picker has to keep working without pictures.
    """
    members = edit.members
    if not 0 < seam_index < len(members):
        raise IndexError(f"no seam {seam_index}")
    at = members[seam_index].offset
    total = members[-1].end
    fallback = {
        "seam_index": seam_index,
        "at": round(at, 3),
        "start": round(max(0.0, at - window), 3),
        "end": round(min(total, at + window), 3),
        "available": False,
        "frames": [],
        "warnings": [],
        "message": "",
        "cadence": 0.0,
        "cached": 0,
        "rendered": 0,
        "elapsed": 0.0,
    }

    thumbnailer = thumbnailer_for(edit)
    if thumbnailer is None:
        fallback["message"] = "thumbnails unavailable: o2k.thumbs is not importable"
        return fallback
    try:
        strip = thumbnailer.seam_strip(seam_index, window=window)
    except Exception as exc:
        log.warning("seam strip %d failed: %s", seam_index, exc)
        fallback["message"] = f"thumbnails unavailable: {type(exc).__name__}: {exc}"
        return fallback

    frames = [
        {
            "virtual_time": round(f.virtual_time, 3),
            "member_local_time": round(f.local_time, 3),
            "member_name": f.member_name,
            "source": f.source,
            "width": f.width,
            "height": f.height,
            "url": thumb_url(f.path),
        }
        for f in strip.frames
        if f.path
    ]
    return {
        "seam_index": seam_index,
        "at": round(strip.seam if strip.seam is not None else at, 3),
        "start": round(strip.start, 3),
        "end": round(strip.end, 3),
        "available": bool(frames),
        "frames": frames,
        # The engine's own words about what it could not do -- clamped windows, sparse
        # keyframes, a proxy it refused.  Shown, not swallowed.
        "warnings": list(strip.warnings),
        "clamped": strip.clamped,
        "message": "" if frames else "no frames came back for this seam",
        "cadence": round(strip.cadence, 3),
        "cached": strip.tiles_cached,
        "rendered": strip.tiles_rendered,
        "elapsed": round(strip.elapsed, 2),
    }


def start_prewarm(edit, *, window: float = WINDOW) -> dict[str, Any]:
    """Extract every seam's frames in the background, once per session.

    Opening the seam list is the moment the user has decided to work on this session, and
    every seam is about to be looked at.  Warming them costs a second or two each on a
    thread that is not the event loop, and turns each later expand into a cache hit.
    """
    engine = _engine()
    thumbnailer = thumbnailer_for(edit)
    if engine is None or thumbnailer is None:
        return {"running": False, "message": "thumbnails unavailable"}
    with _lock:
        task = _prewarm.get(edit.session_id)
    if task is None:
        try:
            task = thumbnailer.prewarm_seams(window=window, start=True)
        except Exception as exc:
            log.warning("prewarm failed to start: %s", exc)
            return {"running": False, "message": f"{type(exc).__name__}: {exc}"}
        with _lock:
            _prewarm.setdefault(edit.session_id, task)
            task = _prewarm[edit.session_id]
    return prewarm_status(edit.session_id)


def prewarm_status(session_id: str) -> dict[str, Any]:
    with _lock:
        task = _prewarm.get(session_id)
    if task is None:
        return {"running": False, "message": "not started"}
    p = task.progress
    return {
        "running": not (p.finished or p.cancelled),
        "done": p.done,
        "total": p.total,
        "current": p.current,
        "cached": p.cached,
        "rendered": p.rendered,
        "finished": p.finished,
        "cancelled": p.cancelled,
        "error": p.error,
        "percent": round(100.0 * p.fraction, 1),
        "message": p.error or ("finished" if p.finished else f"warming {p.current}"),
    }


def thumb_url(path: str) -> str:
    from urllib.parse import quote

    return "/thumb?p=" + quote(path, safe="")
