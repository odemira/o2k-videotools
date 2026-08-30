"""The o2k app shell: a local FastAPI app worn as a chromeless Edge window."""

from __future__ import annotations

from .state import AppState

__all__ = ["AppState", "create_app"]


def create_app(*args, **kwargs):
    """Late import so ``o2k.web.state`` is usable without FastAPI installed."""
    from .app import create_app as _create_app

    return _create_app(*args, **kwargs)
