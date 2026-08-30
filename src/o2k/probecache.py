"""Cache for raw ``ffprobe -of json`` output.

A cold library scan costs ~0.16-0.25 s per file; at ~430 files that is over a minute.
Every subsequent scan must be effectively instant, so the raw probe JSON is cached on
``(win_path, size, mtime_ns, probe_version)``.

Design notes:

* **Raw JSON is stored, not extracted fields.**  Extraction logic in ``probe.py`` will
  keep growing; re-parsing a cached blob is free, re-probing 430 files is not.
* ``probe_version`` is part of the key, so changing the ffprobe command line invalidates
  everything cheaply without a migration.
* :meth:`ProbeCache.get_many` does one batched lookup, not one per file -- a scan issues
  a couple of queries total.
* **Two interchangeable backends.**  SQLite is preferred.  When the interpreter was
  built without the ``sqlite3`` extension module -- which is the case for the pyenv
  3.11.1 on this machine, built with no ``libsqlite3-dev`` present -- the cache falls
  back to a single JSON file rather than degrading to uncached probing.  A few thousand
  entries in a dict loaded once and written back atomically is entirely adequate, and
  costs no new dependency.
* Every backend failure degrades to *warn and continue*.  A corrupt, locked or
  unwritable cache must never stop a render.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

try:  # pragma: no cover - depends on how the interpreter was built
    import sqlite3
except ImportError as _sqlite_import_error:  # pyenv builds without libsqlite3-dev land here
    sqlite3 = None  # type: ignore[assignment]
    _SQLITE_ERROR: str | None = str(_sqlite_import_error)

    class _SqliteError(Exception):
        """Stand-in so the ``except _SqliteError`` clauses below still compile."""

else:
    _SQLITE_ERROR = None
    _SqliteError = sqlite3.Error  # type: ignore[misc, assignment]

__all__ = [
    "SQLITE_AVAILABLE",
    "CacheKey",
    "CacheStats",
    "ProbeCache",
    "cache_dir",
    "cache_path",
    "default_cache",
    "key_for",
    "reset_default_cache",
]

log = logging.getLogger("o2k.probecache")

#: False when the running interpreter was built without the sqlite3 extension module.
SQLITE_AVAILABLE = sqlite3 is not None

ENV_CACHE_DIR = "O2K_CACHE_DIR"
ENV_CACHE_DISABLE = "O2K_NO_PROBE_CACHE"
ENV_CACHE_BACKEND = "O2K_PROBE_CACHE_BACKEND"

SQLITE_BACKEND = "sqlite"
JSON_BACKEND = "json"
NULL_BACKEND = "none"

#: sqlite's default SQLITE_MAX_VARIABLE_NUMBER is 999; stay well clear.
_CHUNK = 400

#: Unflushed JSON writes tolerated before rewriting the file.  A 430-file cold scan
#: costs two rewrites; a warm scan costs none.
_JSON_FLUSH_EVERY = 256

_SCHEMA = """
CREATE TABLE IF NOT EXISTS probe (
    win_path      TEXT    NOT NULL,
    size          INTEGER NOT NULL,
    mtime_ns      INTEGER NOT NULL,
    probe_version INTEGER NOT NULL,
    probed_at     REAL    NOT NULL,
    payload       TEXT    NOT NULL,
    PRIMARY KEY (win_path, size, mtime_ns, probe_version)
) WITHOUT ROWID;
"""


def cache_dir() -> str:
    """``$O2K_CACHE_DIR`` or ``$XDG_CACHE_HOME/o2k`` or ``~/.cache/o2k``."""
    base = os.environ.get(ENV_CACHE_DIR) or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "o2k"
    )
    return os.path.expanduser(base)


def cache_path(backend: str = SQLITE_BACKEND) -> str:
    """``<cache_dir>/probe.sqlite`` or ``<cache_dir>/probe.json``."""
    suffix = "json" if backend == JSON_BACKEND else "sqlite"
    return os.path.join(cache_dir(), f"probe.{suffix}")


@dataclass(frozen=True, slots=True)
class CacheKey:
    """Identity of one probed file.  Any change to size or mtime is a miss."""

    win_path: str
    size: int
    mtime_ns: int


def key_for(win_path: str, linux_path: str | os.PathLike[str]) -> CacheKey:
    """Build a :class:`CacheKey` by ``stat``-ing the WSL side of the file."""
    st = os.stat(linux_path)
    return CacheKey(win_path=win_path, size=st.st_size, mtime_ns=st.st_mtime_ns)


@dataclass(slots=True)
class CacheStats:
    hits: int = 0
    misses: int = 0
    writes: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "writes": self.writes,
            "errors": self.errors,
        }


# --------------------------------------------------------------------------------------
# backends
#
# One tiny interface, so callers of ProbeCache cannot tell which store is live.  Each
# backend raises _BackendError for anything unrecoverable; ProbeCache turns that into a
# warning plus a switch to the null backend.
# --------------------------------------------------------------------------------------


class _BackendError(Exception):
    """Unrecoverable backend failure.  Always caught; never reaches a caller."""


class _Backend:
    """Base class and no-op implementation: everything misses, nothing is written."""

    name: str = NULL_BACKEND

    def __init__(self, path: str = "", probe_version: int = 1) -> None:
        self.path = path
        self._probe_version = probe_version

    def get_many(self, keys: Sequence[CacheKey]) -> dict[CacheKey, dict[str, Any]]:
        return {}

    def put_many(self, items: Sequence[tuple[CacheKey, Mapping[str, Any]]]) -> int:
        return 0

    def invalidate(self, win_path: str) -> None:
        return None

    def clear(self) -> None:
        return None

    def count(self) -> int:
        return 0

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class _SqliteBackend(_Backend):
    name = SQLITE_BACKEND

    def __init__(self, path: str, probe_version: int) -> None:
        if sqlite3 is None:  # pragma: no cover - guarded by the caller
            raise _BackendError(f"no sqlite3 module: {_SQLITE_ERROR}")
        super().__init__(path, probe_version)
        self._conn = self._open(path, allow_recreate=True)

    @staticmethod
    def _looks_corrupt(exc: BaseException) -> bool:
        message = str(exc).lower()
        return "not a database" in message or "malformed" in message or "corrupt" in message

    def _open(self, path: str, *, allow_recreate: bool) -> Any:
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            conn = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SCHEMA)
            conn.commit()
            return conn
        except (_SqliteError, OSError) as exc:
            if allow_recreate and self._looks_corrupt(exc):
                # A corrupt db file is worth exactly one attempt at deletion.
                log.warning("probe cache at %s looks corrupt; recreating: %s", path, exc)
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.unlink(path + suffix)
                    except OSError:
                        pass
                return self._open(path, allow_recreate=False)
            raise _BackendError(f"cannot open {path}: {exc}") from exc

    def get_many(self, keys: Sequence[CacheKey]) -> dict[CacheKey, dict[str, Any]]:
        wanted: dict[tuple[str, int, int], CacheKey] = {
            (k.win_path, k.size, k.mtime_ns): k for k in keys
        }
        paths = sorted({k.win_path for k in keys})
        out: dict[CacheKey, dict[str, Any]] = {}
        try:
            for start in range(0, len(paths), _CHUNK):
                chunk = paths[start : start + _CHUNK]
                placeholders = ",".join("?" * len(chunk))
                rows = self._conn.execute(
                    "SELECT win_path, size, mtime_ns, payload FROM probe "
                    f"WHERE probe_version = ? AND win_path IN ({placeholders})",
                    (self._probe_version, *chunk),
                ).fetchall()
                for win_path, size, mtime_ns, payload in rows:
                    key = wanted.get((win_path, size, mtime_ns))
                    if key is None or key in out:
                        continue
                    try:
                        decoded = json.loads(payload)
                    except (ValueError, TypeError):
                        continue  # a corrupt blob is just a miss
                    if isinstance(decoded, dict):
                        out[key] = decoded
        except _SqliteError as exc:
            raise _BackendError(f"read failed: {exc}") from exc
        return out

    def put_many(self, items: Sequence[tuple[CacheKey, Mapping[str, Any]]]) -> int:
        written = 0
        now = time.time()
        probe_version = self._probe_version
        try:
            with self._conn:
                for key, payload in items:
                    try:
                        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
                        log.warning("probe cache: unserialisable payload for %s: %s", key.win_path, exc)
                        continue
                    # Drop stale rows for this path so an edited file does not accumulate
                    # one row per historic (size, mtime).
                    self._conn.execute(
                        "DELETE FROM probe WHERE win_path = ? AND probe_version = ?",
                        (key.win_path, probe_version),
                    )
                    self._conn.execute(
                        "INSERT OR REPLACE INTO probe "
                        "(win_path, size, mtime_ns, probe_version, probed_at, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (key.win_path, key.size, key.mtime_ns, probe_version, now, blob),
                    )
                    written += 1
        except _SqliteError as exc:
            raise _BackendError(f"write failed: {exc}") from exc
        return written

    def invalidate(self, win_path: str) -> None:
        try:
            with self._conn:
                self._conn.execute("DELETE FROM probe WHERE win_path = ?", (win_path,))
        except _SqliteError as exc:
            raise _BackendError(f"invalidate failed: {exc}") from exc

    def clear(self) -> None:
        try:
            with self._conn:
                self._conn.execute("DELETE FROM probe")
        except _SqliteError as exc:
            raise _BackendError(f"clear failed: {exc}") from exc

    def count(self) -> int:
        try:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM probe WHERE probe_version = ?", (self._probe_version,)
            ).fetchone()
        except _SqliteError as exc:
            raise _BackendError(f"count failed: {exc}") from exc
        return int(row[0]) if row else 0

    def close(self) -> None:
        try:
            self._conn.commit()
            self._conn.close()
        except _SqliteError:
            pass


class _JsonBackend(_Backend):
    """Whole-cache-in-a-dict fallback, persisted as one JSON file.

    Loaded once on open, written back atomically (temp file in the same directory plus
    ``os.replace``) on close or once :data:`_JSON_FLUSH_EVERY` writes have accumulated.
    One entry per ``win_path``, which prunes stale ``(size, mtime)`` rows for free.
    """

    name = JSON_BACKEND
    _FORMAT = 1

    def __init__(self, path: str, probe_version: int) -> None:
        super().__init__(path, probe_version)
        self._entries: dict[str, dict[str, Any]] = {}
        self._dirty = 0
        self._writable = True
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                document = json.load(fh)
        except FileNotFoundError:
            document = None
        except (OSError, ValueError) as exc:
            # Corrupt or unreadable: start empty and let the next flush overwrite it.
            log.warning("probe cache at %s unreadable, starting empty: %s", self.path, exc)
            document = None
        if isinstance(document, Mapping) and isinstance(document.get("entries"), Mapping):
            if document.get("format") == self._FORMAT:
                self._entries = {
                    str(k): v for k, v in document["entries"].items() if isinstance(v, dict)
                }

    def get_many(self, keys: Sequence[CacheKey]) -> dict[CacheKey, dict[str, Any]]:
        out: dict[CacheKey, dict[str, Any]] = {}
        for key in keys:
            entry = self._entries.get(key.win_path)
            if entry is None:
                continue
            if (
                entry.get("size") != key.size
                or entry.get("mtime_ns") != key.mtime_ns
                or entry.get("probe_version") != self._probe_version
            ):
                continue
            payload = entry.get("payload")
            if isinstance(payload, dict):
                out[key] = payload
        return out

    def put_many(self, items: Sequence[tuple[CacheKey, Mapping[str, Any]]]) -> int:
        written = 0
        for key, payload in items:
            self._entries[key.win_path] = {
                "size": key.size,
                "mtime_ns": key.mtime_ns,
                "probe_version": self._probe_version,
                "probed_at": time.time(),
                "payload": dict(payload),
            }
            written += 1
        self._dirty += written
        if self._dirty >= _JSON_FLUSH_EVERY:
            self.flush()
        return written

    def invalidate(self, win_path: str) -> None:
        if self._entries.pop(win_path, None) is not None:
            self._dirty += 1

    def clear(self) -> None:
        if self._entries:
            self._entries.clear()
            self._dirty += 1
        self.flush()

    def count(self) -> int:
        return sum(
            1 for e in self._entries.values() if e.get("probe_version") == self._probe_version
        )

    def flush(self) -> None:
        if not self._dirty or not self._writable:
            return
        document = {"format": self._FORMAT, "entries": self._entries}
        directory = os.path.dirname(self.path) or "."
        tmp_name: str | None = None
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".probe-", suffix=".json.tmp", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(document, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
            tmp_name = None
            self._dirty = 0
        except (OSError, ValueError, TypeError) as exc:
            # Reads keep working from memory for the rest of the process; only the
            # persistence is lost.
            log.warning("probe cache at %s could not be written: %s", self.path, exc)
            self._writable = False
            raise _BackendError(f"write failed: {exc}") from exc
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def close(self) -> None:
        try:
            self.flush()
        except _BackendError:
            pass  # already warned; persistence is lost, correctness is not


def _select_backend(explicit: str | None, path: str | None) -> str:
    """Decide which backend to use: explicit arg, env override, suffix, then sqlite."""
    for candidate in (explicit, os.environ.get(ENV_CACHE_BACKEND)):
        if candidate and candidate.strip():
            name = candidate.strip().lower()
            if name in (SQLITE_BACKEND, JSON_BACKEND, NULL_BACKEND):
                return name
            log.warning("unknown probe cache backend %r, ignoring", candidate)
    if path is not None and path.lower().endswith(".json"):
        return JSON_BACKEND
    return SQLITE_BACKEND if SQLITE_AVAILABLE else JSON_BACKEND


def _env_disabled() -> bool:
    return os.environ.get(ENV_CACHE_DISABLE, "").strip().lower() in {"1", "true", "yes", "on"}


class ProbeCache:
    """Keyed store of raw ffprobe JSON, over whichever backend is available.

    Thread-safe.  Disables itself on the first unrecoverable backend error and logs a
    warning; callers keep working, just slower.
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        probe_version: int = 1,
        enabled: bool = True,
        backend: str | None = None,
    ) -> None:
        self.probe_version = int(probe_version)
        self.stats = CacheStats()
        self._lock = threading.RLock()
        self._backend: _Backend | None = None
        self._write_disabled = False
        self._requested_backend = _select_backend(backend, os.fspath(path) if path is not None else None)
        self.path = os.fspath(path) if path is not None else cache_path(self._requested_backend)
        self._enabled = enabled and not _env_disabled() and self._requested_backend != NULL_BACKEND
        if self._enabled and self._requested_backend == SQLITE_BACKEND and not SQLITE_AVAILABLE:
            # Should not happen (_select_backend guards it), but an explicit request can.
            log.warning(
                "probe cache: sqlite3 unavailable (%s), falling back to the JSON backend",
                _SQLITE_ERROR,
            )
            self._requested_backend = JSON_BACKEND
            if path is None:
                self.path = cache_path(JSON_BACKEND)

    # -- lifecycle ---------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """False once lookups have been given up on entirely."""
        return self._enabled

    @property
    def writable(self) -> bool:
        """False once a write failed; lookups still work."""
        return self._enabled and not self._write_disabled

    @property
    def backend(self) -> str:
        """Name of the live backend: ``sqlite``, ``json`` or ``none``.

        Purely diagnostic -- behaviour is identical either way.  Reading it opens the
        backend, so it reports what is actually in use rather than what was requested.
        """
        with self._lock:
            store = self._open()
            return store.name if store is not None else NULL_BACKEND

    def _open(self) -> _Backend | None:
        if not self._enabled:
            return None
        if self._backend is not None:
            return self._backend
        try:
            store: _Backend
            if self._requested_backend == JSON_BACKEND:
                store = _JsonBackend(self.path, self.probe_version)
            else:
                store = _SqliteBackend(self.path, self.probe_version)
        except _BackendError as exc:
            if self._requested_backend == SQLITE_BACKEND:
                # An unopenable sqlite file is still no reason to give up caching.
                log.warning("probe cache: sqlite backend unusable (%s), trying JSON", exc)
                self._requested_backend = JSON_BACKEND
                self.path = cache_path(JSON_BACKEND)
                try:
                    store = _JsonBackend(self.path, self.probe_version)
                except _BackendError as exc2:
                    self._disable(exc2)
                    return None
            else:
                self._disable(exc)
                return None
        self._backend = store
        return store

    def _write_error(self, exc: BaseException) -> None:
        """A failed write is not a reason to lose the reads we already have.

        The store stops being persisted, but lookups keep serving whatever is already
        loaded, so a scan that half-succeeded is not re-probed within this process.
        """
        if not self._write_disabled:
            log.warning("probe cache: writes disabled, lookups continue: %s", exc)
            self._write_disabled = True
        self.stats.errors += 1

    def _disable(self, exc: BaseException) -> None:
        if self._enabled:
            log.warning(
                "probe cache disabled, probing uncached from here on (~0.2 s per file): %s", exc
            )
        self._enabled = False
        self.stats.errors += 1
        store, self._backend = self._backend, None
        if store is not None:
            store.close()

    def close(self) -> None:
        with self._lock:
            store, self._backend = self._backend, None
            if store is not None:
                store.close()

    def flush(self) -> None:
        """Persist anything buffered.  A no-op for the sqlite backend."""
        with self._lock:
            store = self._open()
            if store is None or self._write_disabled:
                return
            try:
                store.flush()
            except _BackendError as exc:
                self._write_error(exc)

    def __enter__(self) -> ProbeCache:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- reads -------------------------------------------------------------------------

    def get(self, key: CacheKey) -> dict[str, Any] | None:
        """Return cached JSON for one key, or ``None``."""
        return self.get_many((key,)).get(key)

    def get_many(
        self, keys: Sequence[CacheKey] | Iterable[CacheKey]
    ) -> dict[CacheKey, dict[str, Any]]:
        """Batch lookup: one pass over the store, never one query per file.

        Only keys whose stored ``size``/``mtime_ns``/``probe_version`` still match are
        returned, so a touched file naturally misses.
        """
        key_list = list(keys)
        if not key_list:
            return {}
        with self._lock:
            store = self._open()
            if store is None:
                self.stats.misses += len(key_list)
                return {}
            try:
                out = store.get_many(key_list)
            except _BackendError as exc:
                self._disable(exc)
                self.stats.misses += len(key_list)
                return {}
            self.stats.hits += len(out)
            self.stats.misses += len(key_list) - len(out)
            return out

    # -- writes ------------------------------------------------------------------------

    def put(self, key: CacheKey, payload: Mapping[str, Any]) -> None:
        self.put_many(((key, payload),))

    def put_many(self, items: Iterable[tuple[CacheKey, Mapping[str, Any]]]) -> None:
        """Insert or replace a batch of probes in a single transaction."""
        rows = list(items)
        if not rows:
            return
        with self._lock:
            store = self._open()
            if store is None or self._write_disabled:
                return
            try:
                self.stats.writes += store.put_many(rows)
            except _BackendError as exc:
                self._write_error(exc)

    # -- maintenance -------------------------------------------------------------------

    def invalidate(self, win_path: str) -> None:
        with self._lock:
            store = self._open()
            if store is None:
                return
            try:
                store.invalidate(win_path)
            except _BackendError as exc:
                self._write_error(exc)

    def clear(self) -> None:
        with self._lock:
            store = self._open()
            if store is None:
                return
            try:
                store.clear()
            except _BackendError as exc:
                self._write_error(exc)

    def count(self) -> int:
        with self._lock:
            store = self._open()
            if store is None:
                return 0
            try:
                return store.count()
            except _BackendError as exc:
                self._disable(exc)
                return 0


_default: ProbeCache | None = None
_default_lock = threading.Lock()
_atexit_registered = False


def default_cache(probe_version: int = 1) -> ProbeCache:
    """Process-wide cache singleton under :func:`cache_dir`."""
    global _default, _atexit_registered
    if _default is None or _default.probe_version != probe_version:
        with _default_lock:
            if _default is None or _default.probe_version != probe_version:
                if _default is not None:
                    _default.close()
                _default = ProbeCache(probe_version=probe_version)
                if not _atexit_registered:
                    import atexit

                    # The JSON backend buffers; without this a process that never calls
                    # close() would throw away the tail of a cold scan.
                    atexit.register(_flush_default)
                    _atexit_registered = True
    return _default


def _flush_default() -> None:
    cache = _default
    if cache is not None:
        try:
            cache.close()
        except Exception:  # pragma: no cover - atexit must never raise
            pass


def reset_default_cache() -> None:
    """Close and drop the singleton.  For tests."""
    global _default
    with _default_lock:
        if _default is not None:
            _default.close()
        _default = None
