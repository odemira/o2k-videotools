"""GoPro HERO13 GPS (GPS9 records) -> samples -> start/finish line and lap crossings."""
import argparse
import bisect
import json
import math
import struct
import subprocess
import sys

from ff import FFMPEG, duration, probe, win


def parse_gps9(buf: bytes) -> list:
    """(lat, lon, fix) for every GPS9 sample in a raw gpmd stream, no-fix samples included."""
    out = []

    def walk(data):
        scal, i = None, 0
        while i + 8 <= len(data):
            key, typ, size = data[i:i + 4], data[i + 4], data[i + 5]
            n = size * int.from_bytes(data[i + 6:i + 8], "big")
            payload = data[i + 8:i + 8 + n]
            i += 8 + (n + 3) // 4 * 4
            if key == b"\0\0\0\0":
                return
            if typ == 0:
                walk(payload)
            elif key == b"SCAL" and size:
                scal = [int.from_bytes(payload[j:j + size], "big", signed=True) for j in range(0, n, size)]
            elif key == b"GPS9" and size == 32 and scal and len(scal) >= 2:
                for j in range(0, len(payload) - 31, 32):
                    v = struct.unpack(">7l2H", payload[j:j + 32])
                    out.append((v[0] / scal[0], v[1] / scal[1], v[8]))

    walk(buf)
    return out


def gpmd_bytes(path) -> bytes:
    idx = next((s["index"] for s in probe(path)["streams"] if s.get("codec_tag_string") == "gpmd"), None)
    if idx is None:
        return b""
    r = subprocess.run(
        [FFMPEG, "-v", "error", "-i", win(path), "-map", f"0:{idx}", "-c", "copy", "-f", "data", "-"],
        check=True, capture_output=True,
    )
    return r.stdout


def samples(paths) -> list:
    """(t, lat, lon) with a fix, t in seconds into the joined recording."""
    out, base = [], 0.0
    for p in paths:
        pts, dur = parse_gps9(gpmd_bytes(p)), duration(p)
        # ponytail: samples are assumed evenly spread over the file (GPS9 is a steady 10 Hz).
        # Good to ~0.1 s. If the HUD drifts, use each gpmd packet's own timestamp instead.
        out += [(base + i * dur / len(pts), lat, lon) for i, (lat, lon, fix) in enumerate(pts) if fix >= 2]
        base += dur
    if not out:
        print("no GPS fix in these clips", file=sys.stderr)
        raise SystemExit(3)
    return out


def line_at(samples, t, half_width_m=15.0):
    """A start/finish line across the track where the kart was at time t."""
    i = min(max(bisect.bisect_right([s[0] for s in samples], t) - 1, 0), len(samples) - 2)
    a, b = samples[i], samples[i + 1]
    f = (t - a[0]) / (b[0] - a[0])
    lat, lon = a[1] + f * (b[1] - a[1]), a[2] + f * (b[2] - a[2])
    k = math.cos(math.radians(lat))
    hx, hy = (b[2] - a[2]) * k, b[1] - a[1]
    n = math.hypot(hx, hy)
    if n == 0:
        raise SystemExit("the kart is not moving at that time; pick a moment at speed")
    d = half_width_m / 111320  # metres -> degrees of latitude
    px, py = -hy / n * d, hx / n * d
    return (lat + py, lon + px / k), (lat - py, lon - px / k)


def crossings(samples, line, min_lap=20.0) -> list:
    """Times at which the track crosses the line, at least min_lap seconds apart."""
    (la1, lo1), (la2, lo2) = line
    k = math.cos(math.radians(la1))
    cx, cy = lo1 * k, la1
    sx, sy = lo2 * k - cx, la2 - cy
    out = []
    for (t0, a0, o0), (t1, a1, o1) in zip(samples, samples[1:]):
        px, py = o0 * k, a0
        rx, ry = o1 * k - px, a1 - py
        den = rx * sy - ry * sx
        if den == 0:
            continue
        u = ((cx - px) * sy - (cy - py) * sx) / den  # along this GPS step
        w = ((cx - px) * ry - (cy - py) * rx) / den  # along the line
        if 0 <= u < 1 and 0 <= w <= 1:
            t = t0 + u * (t1 - t0)
            if not out or t - out[-1] >= min_lap:
                out.append(t)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["line", "laps"])
    ap.add_argument("--at", type=float, help="line: recording seconds when the kart crosses start/finish")
    ap.add_argument("--line", help="laps: lat1,lon1,lat2,lon2")
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    pts = samples(a.files)
    if a.cmd == "line":
        (la1, lo1), (la2, lo2) = line_at(pts, a.at)
        print(f"line = [{la1:.7f}, {lo1:.7f}, {la2:.7f}, {lo2:.7f}]")
    else:
        la1, lo1, la2, lo2 = (float(x) for x in a.line.split(","))
        print(json.dumps([round(t, 3) for t in crossings(pts, ((la1, lo1), (la2, lo2)))]))
