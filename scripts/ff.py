"""The Windows ffmpeg binaries and the WSL -> Windows path bridge."""
import json
import subprocess

FFMPEG = "/mnt/c/Users/Pedro/scoop/shims/ffmpeg.exe"
FFPROBE = "/mnt/c/Users/Pedro/scoop/shims/ffprobe.exe"


def win(path) -> str:
    """Windows form of an existing WSL path, forward slashes (C:/Users/...)."""
    r = subprocess.run(["wslpath", "-m", str(path)], check=True, capture_output=True, text=True)
    return r.stdout.strip()


def probe(path) -> dict:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", win(path)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(r.stdout)


def duration(path) -> float:
    return float(probe(path)["format"]["duration"])
