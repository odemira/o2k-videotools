"""``o2k`` -- start the local app and open it as a chromeless Edge window.

Edge is the only browser on this machine, and ``--app=`` is what makes the window read as
an application rather than a browser tab: no address bar, no tabs, its own taskbar entry.
Everything else here exists to make that one call safe.

* The port is picked by binding ``127.0.0.1:0`` and keeping the socket until uvicorn takes
  it over, so nothing can steal it in between.
* The bind address is **always** ``127.0.0.1``.  There is no flag to change it: this
  process can write to 1.2 TB of irreplaceable footage.
* If Edge is missing (or ``--no-browser`` is given) the URL is printed and the server runs
  anyway -- that is also how it is driven headless from a script or a test.
* Closing the Edge window does not stop the server; ``ctrl-c`` does, and shutdown cancels
  any running render politely rather than orphaning ``ffmpeg.exe``.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import socket
import subprocess
import sys

BIND_HOST = "127.0.0.1"
EDGE_CANDIDATES = (
    "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe",
)
DEFAULT_LIBRARY = "/mnt/d/VideoMaking/GoPro"

log = logging.getLogger("o2k")


def find_edge() -> str | None:
    """Locate ``msedge.exe``, preferring the real install over anything on ``PATH``."""
    for candidate in EDGE_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("msedge.exe") or shutil.which("msedge")
    return found


def pick_port(preferred: int = 0) -> tuple[int, socket.socket]:
    """Bind a port and hold it.

    Returning the live socket matters: a pick-then-release dance leaves a window where
    something else can take the port and the browser opens on the wrong app.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((BIND_HOST, preferred))
    sock.listen(64)
    return sock.getsockname()[1], sock


def launch_edge(url: str, *, profile_dir: str | None = None) -> subprocess.Popen | None:
    """Open ``url`` as an app window.  Never ``shell=True``; the URL is an argv element."""
    edge = find_edge()
    if edge is None:
        return None
    argv = [edge, f"--app={url}", "--window-size=1400,900", "--no-first-run"]
    if profile_dir:
        argv.append(f"--user-data-dir={profile_dir}")
    try:
        return subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
    except OSError as exc:
        log.warning("could not launch Edge: %s", exc)
        return None


def _default_output_root(library: str = DEFAULT_LIBRARY) -> str:
    """Where the ``edits/`` folder goes, by default the library root.

    That is the settled product decision: outputs live in ``<library>/edits/``, never
    beside the sources, so discovery can never mistake a render for an input.

    Deliberately **not** ``<repo>/scratch`` any more.  That was a development guard, and
    once the tool is installed it becomes a trap: an editable install still sees the
    repo, so a real 40 GB merge would silently land on the WSL VM disk instead of the
    drive the footage lives on.  Set ``O2K_OUTPUT_ROOT`` or pass ``--output-root`` to
    send renders somewhere disposable while experimenting.
    """
    return os.environ.get("O2K_OUTPUT_ROOT") or library


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="o2k", description="GoPro merge/trim app shell")
    p.add_argument(
        "--library", default=DEFAULT_LIBRARY, help=f"footage library root (default: {DEFAULT_LIBRARY})"
    )
    p.add_argument(
        "--output-root",
        default=None,
        help="where the edits/ folder is created (default: the library root)",
    )
    p.add_argument("--edits-dirname", default="edits", help="output folder name (default: edits)")
    p.add_argument("--port", type=int, default=0, help="port to bind (default: pick a free one)")
    p.add_argument("--no-browser", action="store_true", help="do not launch Edge; just print the URL")
    p.add_argument("--scan", action="store_true", help="start scanning immediately on startup")
    p.add_argument("--profile-dir", default=None, help="Edge --user-data-dir for an isolated window")
    p.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    import uvicorn

    from .web import AppState, create_app

    state = AppState(
        library_root=args.library,
        output_root=args.output_root or _default_output_root(args.library),
        edits_dirname=args.edits_dirname,
    )
    app = create_app(state)

    port, sock = pick_port(args.port)
    url = f"http://{BIND_HOST}:{port}/"

    print(f"o2k  library : {args.library}")
    print(f"o2k  outputs : {state.output_root}/{args.edits_dirname}")
    print(f"o2k  serving : {url}")

    if args.scan:
        state.start_scan()

    proc = None
    if not args.no_browser:
        proc = launch_edge(url, profile_dir=args.profile_dir)
        if proc is None:
            print("o2k  Edge not found -- open the URL above by hand.", file=sys.stderr)
    else:
        print("o2k  --no-browser: not launching Edge.")

    config = uvicorn.Config(
        app,
        host=BIND_HOST,
        port=port,
        log_level=args.log_level,
        access_log=args.log_level == "debug",
        ws="websockets",
    )
    server = uvicorn.Server(config)
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:  # pragma: no cover - interactive path
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            proc.terminate()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
