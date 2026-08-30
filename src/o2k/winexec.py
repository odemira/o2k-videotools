"""WSL -> Windows binary bridge.

This module is the **only** place in o2k that constructs a Windows path, and the only
place that spawns a Windows ``.exe``.  Everything else consumes :class:`WinPath` values
and :class:`WinBinary` handles from here.

Three representations of the same file are carried together and are never conflated:

* ``linux``    -- ``/mnt/d/...``  for Python's own ``os.stat`` / ``os.rename`` / ``open``
* ``win``      -- ``D:\\...``      for argv arguments handed to the Windows binaries
* ``win_fwd``  -- ``D:/...``      **required inside ffconcat scripts** -- the concat
  parser treats ``\\`` as an escape and mangles a backslash path
  (``D:\\VideoMaking\\GoPro\\2025-11-13`` -> ``GoPro\\x025-11-13``).

Never ``shell=True``.  Real filenames in this library contain spaces, ``|`` (U+FF5C) and
emoji; argv lists are the only safe way to pass them across the interop boundary.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "BINARY_NAMES",
    "DEFAULT_BIN_DIR",
    "BinaryNotFoundError",
    "BinaryRegistry",
    "BinaryValidationError",
    "PathTranslationError",
    "WinBinary",
    "WinExecError",
    "WinPath",
    "binaries",
    "mount_root",
    "popen",
    "reset_binaries",
    "run",
]


# --------------------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------------------


class WinExecError(RuntimeError):
    """Base class for every failure raised by this module."""


class PathTranslationError(WinExecError):
    """A path could not be translated between WSL and Windows form."""


class BinaryNotFoundError(WinExecError):
    """A required Windows binary could not be located."""


class BinaryValidationError(WinExecError):
    """A binary was found but did not respond to its version probe."""


# --------------------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------------------

ENV_MOUNT_ROOT = "O2K_WSL_MOUNT_ROOT"
ENV_BIN_DIRS = "O2K_WIN_BIN_DIRS"

#: Where the scoop shims live on this machine.  Overridable via ``O2K_WIN_BIN_DIRS``
#: (``os.pathsep``-separated) or per-binary via ``O2K_FFMPEG`` / ``O2K_FFPROBE`` /
#: ``O2K_YT_DLP``.
DEFAULT_BIN_DIR = "/mnt/c/Users/Pedro/scoop/shims"

DEFAULT_MOUNT_ROOT = "/mnt"

BINARY_NAMES: tuple[str, ...] = ("ffmpeg", "ffprobe", "yt-dlp")


@functools.lru_cache(maxsize=1)
def mount_root() -> str:
    """Return the WSL automount root (normally ``/mnt``).

    Resolution order: ``O2K_WSL_MOUNT_ROOT`` -> ``[automount] root`` in ``/etc/wsl.conf``
    -> ``/mnt``.  Read once per process.
    """
    env = os.environ.get(ENV_MOUNT_ROOT)
    if env and env.strip():
        return "/" + env.strip().strip("/")
    try:
        with open("/etc/wsl.conf", encoding="utf-8", errors="replace") as fh:
            section = ""
            for raw_line in fh:
                line = raw_line.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip().lower()
                elif section == "automount" and "=" in line:
                    key, value = (part.strip() for part in line.split("=", 1))
                    if key.lower() == "root":
                        value = value.strip("\"'").strip()
                        if value:
                            return "/" + value.strip("/")
    except OSError:
        pass
    return DEFAULT_MOUNT_ROOT


@functools.lru_cache(maxsize=1)
def _mnt_drive_re() -> re.Pattern[str]:
    """``/mnt/d/rest`` matcher, built against the live automount root."""
    return re.compile(rf"^{re.escape(mount_root())}/([A-Za-z])(?:/(.*))?$", re.DOTALL)


#: ``D:\rest`` / ``D:/rest`` / ``D:\``.  A separator is required so that drive-relative
#: forms such as ``D:foo`` are rejected rather than silently mistranslated.
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:[\\/](.*))?$", re.DOTALL)

#: ``D:foo`` -- relative to that drive's current directory.  Never guessable from WSL.
_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:[^\\/]")


# --------------------------------------------------------------------------------------
# path translation
# --------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=8192)
def _wslpath(flag: str, value: str) -> str:
    """Shell out to ``wslpath`` for the cases pure translation cannot handle.

    Only used for non-``/mnt`` paths (``\\\\wsl.localhost\\...`` and friends).  A library
    scan touches hundreds of files under ``/mnt/d``; those never reach here, and the
    lru_cache keeps even pathological callers from forking repeatedly.
    """
    try:
        proc = subprocess.run(
            ["wslpath", flag, value],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - env dependent
        raise PathTranslationError(f"wslpath {flag} {value!r} failed: {exc}") from exc
    if proc.returncode != 0:
        raise PathTranslationError(
            f"wslpath {flag} {value!r} exited {proc.returncode}: {proc.stderr.strip()}"
        )
    out = proc.stdout.strip("\r\n")
    if not out:
        raise PathTranslationError(f"wslpath {flag} {value!r} produced no output")
    return out


def _to_fwd(win: str) -> str:
    return win.replace("\\", "/")


@dataclass(frozen=True, slots=True, order=True)
class WinPath:
    """One file, in all three representations, derived once at construction.

    Frozen and hashable, so it can be a dict key and live inside other frozen
    dataclasses.  Never re-derive one representation from another at a call site --
    build a ``WinPath`` and read the field you need.
    """

    linux: str
    """POSIX path as seen from WSL.  Use for ``os.stat``, ``os.rename``, ``open``."""

    win: str
    r"""Windows path with backslashes.  Use for argv arguments to the ``.exe`` binaries."""

    win_fwd: str
    """Windows path with forward slashes.  **Required** inside ffconcat scripts."""

    # -- construction ------------------------------------------------------------------

    @classmethod
    def from_linux(cls, path: str | os.PathLike[str]) -> WinPath:
        """Translate an absolute WSL path.

        ``/mnt/<drive>/...`` is handled in pure Python; anything else falls back to
        ``wslpath -w``.
        """
        raw = path.linux if isinstance(path, WinPath) else os.fspath(path)
        if isinstance(raw, bytes):  # pragma: no cover - defensive
            raw = os.fsdecode(raw)
        if not raw:
            raise PathTranslationError("empty path")
        if not raw.startswith("/"):
            raise PathTranslationError(f"not an absolute WSL path: {raw!r}")
        norm = os.path.normpath(raw)

        match = _mnt_drive_re().match(norm)
        if match:
            drive = match.group(1)
            rest = (match.group(2) or "").strip("/")
            win = f"{drive.upper()}:\\" + rest.replace("/", "\\")
            # WSL automounts drives under a lowercase letter; normalise so that two
            # WinPath values for the same file always compare (and hash) equal, since
            # they are used as dict and probe-cache keys.
            linux = f"{mount_root()}/{drive.lower()}"
            if rest:
                linux = f"{linux}/{rest}"
            return cls(linux=linux, win=win, win_fwd=_to_fwd(win))

        win = _wslpath("-w", norm)
        return cls(linux=norm, win=win, win_fwd=_to_fwd(win))

    @classmethod
    def from_windows(cls, path: str) -> WinPath:
        """Translate a Windows path back into a :class:`WinPath`.

        ``D:\\...`` and ``D:/...`` are handled in pure Python; UNC forms fall back to
        ``wslpath -u``.
        """
        raw = str(path).strip()
        if not raw:
            raise PathTranslationError("empty path")

        if _DRIVE_RELATIVE_RE.match(raw):
            raise PathTranslationError(
                f"drive-relative Windows path is ambiguous, refuse to guess: {raw!r}"
            )
        match = _WIN_DRIVE_RE.match(raw)
        if match:
            drive = match.group(1)
            rest = (match.group(2) or "").replace("\\", "/")
            # normpath on the posix form collapses '//', '.' and '..' uniformly.
            rest_norm = os.path.normpath("/" + rest).strip("/")
            win = f"{drive.upper()}:\\" + rest_norm.replace("/", "\\")
            linux = f"{mount_root()}/{drive.lower()}"
            if rest_norm:
                linux = f"{linux}/{rest_norm}"
            return cls(linux=linux, win=win, win_fwd=_to_fwd(win))

        linux = _wslpath("-u", raw)
        return cls(linux=os.path.normpath(linux), win=raw, win_fwd=_to_fwd(raw))

    @classmethod
    def of(cls, path: str | os.PathLike[str] | WinPath) -> WinPath:
        """Accept anything path-shaped and return a :class:`WinPath`.

        Windows-looking strings go through :meth:`from_windows`, everything else through
        :meth:`from_linux`.
        """
        if isinstance(path, WinPath):
            return path
        raw = os.fspath(path)
        if isinstance(raw, bytes):  # pragma: no cover - defensive
            raw = os.fsdecode(raw)
        if _WIN_DRIVE_RE.match(raw) or raw.startswith("\\\\"):
            return cls.from_windows(raw)
        return cls.from_linux(raw)

    # -- pathlib-ish conveniences ------------------------------------------------------

    def __fspath__(self) -> str:
        """Return the *linux* path, so ``os.stat(wp)`` and ``open(wp)`` just work.

        Note that ``winexec.run`` deliberately refuses ``WinPath`` in argv: which
        representation an argument wants is a decision the call site must make.
        """
        return self.linux

    def __str__(self) -> str:
        return self.linux

    @property
    def name(self) -> str:
        return os.path.basename(self.linux)

    @property
    def stem(self) -> str:
        return os.path.splitext(self.name)[0]

    @property
    def suffix(self) -> str:
        return os.path.splitext(self.name)[1]

    @property
    def parent(self) -> WinPath:
        return WinPath.from_linux(os.path.dirname(self.linux) or "/")

    def joinpath(self, *parts: str) -> WinPath:
        return WinPath.from_linux(os.path.join(self.linux, *parts))

    def __truediv__(self, other: str) -> WinPath:
        return self.joinpath(other)

    def with_name(self, name: str) -> WinPath:
        return self.parent.joinpath(name)

    def exists(self) -> bool:
        return os.path.exists(self.linux)

    def is_file(self) -> bool:
        return os.path.isfile(self.linux)

    def is_dir(self) -> bool:
        return os.path.isdir(self.linux)

    def stat(self) -> os.stat_result:
        return os.stat(self.linux)


# --------------------------------------------------------------------------------------
# binary registry
# --------------------------------------------------------------------------------------

_SHIM_PATH_RE = re.compile(
    r"""^\s*path\s*=\s*(?:"([^"]*)"|'([^']*)'|(\S.*?))\s*$""", re.MULTILINE
)


@dataclass(frozen=True, slots=True)
class _Spec:
    name: str
    env_var: str
    version_args: tuple[str, ...]
    version_re: re.Pattern[str]


_SPECS: dict[str, _Spec] = {
    "ffmpeg": _Spec(
        "ffmpeg", "O2K_FFMPEG", ("-version",), re.compile(r"^ffmpeg version (\S+)")
    ),
    "ffprobe": _Spec(
        "ffprobe", "O2K_FFPROBE", ("-version",), re.compile(r"^ffprobe version (\S+)")
    ),
    "yt-dlp": _Spec(
        "yt-dlp", "O2K_YT_DLP", ("--version",), re.compile(r"^(\d[\w.\-+]*)")
    ),
}


@dataclass(frozen=True, slots=True)
class WinBinary:
    """A resolved, version-checked Windows executable."""

    name: str
    path: WinPath
    version: str
    """Parsed version, e.g. ``9.0.1-full_build-www.gyan.dev`` or ``2026.08.19``."""
    version_line: str
    """First line of the tool's own ``-version`` output, verbatim."""
    via_shim: bool
    """True when we are invoking the scoop shim wrapper rather than the real binary."""

    def argv(self, *args: str) -> list[str]:
        """Build an argv list for this binary.  Always a list; never a shell string."""
        return [self.path.linux, *args]

    @property
    def short_version(self) -> str:
        """Just the numeric head of :attr:`version` (``9.0.1``)."""
        match = re.match(r"^[\d.]+", self.version)
        return match.group(0).rstrip(".") if match else self.version


def _shim_target(shim_file: str) -> WinPath | None:
    """Read a scoop ``.shim`` and return the real binary it points at, if resolvable."""
    try:
        with open(shim_file, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    match = _SHIM_PATH_RE.search(text)
    if not match:
        return None
    target = next((g for g in match.groups() if g), "").strip()
    if not target:
        return None
    try:
        candidate = WinPath.from_windows(target)
    except PathTranslationError:
        return None
    return candidate if candidate.is_file() else None


def _search_dirs(explicit: Sequence[str] | None = None) -> list[str]:
    if explicit:
        return [str(d) for d in explicit]
    env = os.environ.get(ENV_BIN_DIRS)
    if env and env.strip():
        return [part for part in env.split(os.pathsep) if part.strip()]
    return [DEFAULT_BIN_DIR]


class BinaryRegistry:
    """Locates and validates ``ffmpeg`` / ``ffprobe`` / ``yt-dlp``.

    Each binary is resolved and version-probed on first access and then memoised, so a
    missing or renamed binary fails at preflight rather than halfway through a 40 GB
    render.  Call :meth:`validate` at startup to force all three.
    """

    def __init__(self, search_dirs: Sequence[str] | None = None) -> None:
        self._search_dirs = _search_dirs(search_dirs)
        self._cache: dict[str, WinBinary] = {}
        self._lock = threading.Lock()

    @property
    def search_dirs(self) -> tuple[str, ...]:
        return tuple(self._search_dirs)

    # -- resolution --------------------------------------------------------------------

    def _candidates(self, spec: _Spec) -> list[tuple[WinPath, bool]]:
        """Return ``(path, via_shim)`` candidates, best first."""
        out: list[tuple[WinPath, bool]] = []

        override = os.environ.get(spec.env_var)
        if override and override.strip():
            candidate = WinPath.of(override.strip())
            if candidate.is_file():
                out.append((candidate, False))

        for directory in self._search_dirs:
            exe = os.path.join(directory, f"{spec.name}.exe")
            shim = os.path.join(directory, f"{spec.name}.shim")
            # Prefer the real binary behind the shim: one less process in the tree, which
            # matters for the PowerShell-targeted kill path in the cancellation flow.
            real = _shim_target(shim) if os.path.isfile(shim) else None
            if real is not None:
                out.append((real, False))
            if os.path.isfile(exe):
                out.append((WinPath.from_linux(exe), real is not None))

        if not out:
            found = shutil.which(f"{spec.name}.exe") or shutil.which(spec.name)
            if found:
                out.append((WinPath.from_linux(os.path.abspath(found)), False))
        return out

    def _probe_version(self, spec: _Spec, path: WinPath) -> tuple[str, str]:
        try:
            proc = run([path.linux, *spec.version_args], timeout=60)
        except OSError as exc:
            raise BinaryValidationError(f"{spec.name}: cannot execute {path.win}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise BinaryValidationError(f"{spec.name}: {path.win} timed out on version probe") from exc
        if proc.returncode != 0:
            raise BinaryValidationError(
                f"{spec.name}: {path.win} exited {proc.returncode} on "
                f"{' '.join(spec.version_args)}: {(proc.stderr or '').strip()[:400]}"
            )
        text = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        first = text.splitlines()[0].strip() if text else ""
        match = spec.version_re.match(first)
        if not match:
            raise BinaryValidationError(
                f"{spec.name}: unrecognised version output from {path.win}: {first!r}"
            )
        return match.group(1), first

    def get(self, name: str) -> WinBinary:
        """Resolve and validate ``name``, memoising the result."""
        spec = _SPECS.get(name)
        if spec is None:
            raise KeyError(f"unknown binary {name!r}; known: {sorted(_SPECS)}")
        with self._lock:
            cached = self._cache.get(name)
            if cached is not None:
                return cached
            candidates = self._candidates(spec)
            if not candidates:
                raise BinaryNotFoundError(
                    f"{name}: not found. Looked in {self._search_dirs} "
                    f"(override with {ENV_BIN_DIRS} or {spec.env_var})."
                )
            errors: list[str] = []
            for path, via_shim in candidates:
                try:
                    version, line = self._probe_version(spec, path)
                except BinaryValidationError as exc:
                    errors.append(str(exc))
                    continue
                binary = WinBinary(
                    name=name, path=path, version=version, version_line=line, via_shim=via_shim
                )
                self._cache[name] = binary
                return binary
            raise BinaryValidationError(f"{name}: no working candidate.\n  " + "\n  ".join(errors))

    def validate(self, names: Iterable[str] = BINARY_NAMES) -> dict[str, WinBinary]:
        """Force resolution of every named binary.  Call this at startup."""
        return {name: self.get(name) for name in names}

    def versions(self, names: Iterable[str] = BINARY_NAMES) -> dict[str, str]:
        return {name: self.get(name).version for name in names}

    @property
    def ffmpeg(self) -> WinBinary:
        return self.get("ffmpeg")

    @property
    def ffprobe(self) -> WinBinary:
        return self.get("ffprobe")

    @property
    def yt_dlp(self) -> WinBinary:
        return self.get("yt-dlp")


_registry: BinaryRegistry | None = None
_registry_lock = threading.Lock()


def binaries() -> BinaryRegistry:
    """Process-wide :class:`BinaryRegistry` singleton."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = BinaryRegistry()
    return _registry


def reset_binaries() -> None:
    """Drop the singleton (and the ``wslpath`` / mount-root caches).  For tests."""
    global _registry
    with _registry_lock:
        _registry = None
    _wslpath.cache_clear()
    mount_root.cache_clear()
    _mnt_drive_re.cache_clear()


# --------------------------------------------------------------------------------------
# process helpers
# --------------------------------------------------------------------------------------


def _normalise_argv(argv: Sequence[Any]) -> list[str]:
    if isinstance(argv, (str, bytes)):
        raise TypeError(
            "argv must be a list of arguments, not a string. shell=True is never used "
            "here: real filenames contain spaces, U+FF5C and emoji."
        )
    out: list[str] = []
    for index, arg in enumerate(argv):
        if isinstance(arg, WinPath):
            raise TypeError(
                f"argv[{index}] is a WinPath; pass the representation explicitly "
                "(.win for argv, .win_fwd for ffconcat, .linux for the binary itself)."
            )
        if isinstance(arg, os.PathLike):
            out.append(os.fspath(arg))
        elif isinstance(arg, str):
            out.append(arg)
        else:
            out.append(str(arg))
    if not out:
        raise ValueError("empty argv")
    return out


def _merged_env(env: Mapping[str, str] | None, extra_env: Mapping[str, str] | None) -> dict[str, str] | None:
    if env is None and extra_env is None:
        return None
    base = dict(os.environ if env is None else env)
    if extra_env:
        base.update(extra_env)
    return base


def run(
    argv: Sequence[Any],
    *,
    input: str | None = None,
    timeout: float | None = None,
    check: bool = False,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    capture_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a (Windows) binary to completion and capture text output.

    Always an argv list, never ``shell=True``.  Pipes are forced to
    ``encoding='utf-8', errors='replace'``: the gyan build emits UTF-8 regardless of the
    WSL locale, and a mojibake decode error must never take down a render.
    """
    args = _normalise_argv(argv)
    return subprocess.run(
        args,
        input=input,
        timeout=timeout,
        check=check,
        cwd=os.fspath(cwd) if cwd is not None else None,
        env=_merged_env(env, extra_env),
        capture_output=capture_output,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def popen(
    argv: Sequence[Any],
    *,
    stdin: int | None = subprocess.PIPE,
    stdout: int | None = subprocess.PIPE,
    stderr: int | None = subprocess.PIPE,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    bufsize: int = 1,
) -> subprocess.Popen[str]:
    """Start a (Windows) binary for streamed supervision.

    ``stdin`` defaults to a pipe so the ``q\\n`` graceful-cancel path stays available.
    Drain ``stdout`` and ``stderr`` on separate threads: ``communicate()`` blocks, and a
    full stderr pipe buffer deadlocks ffmpeg.
    """
    args = _normalise_argv(argv)
    return subprocess.Popen(
        args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=os.fspath(cwd) if cwd is not None else None,
        env=_merged_env(env, extra_env),
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=bufsize,
    )
