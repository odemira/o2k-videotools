"""Undistortion map for ffmpeg's remap filter: HERO13 HyperView -> straight-line 16:9."""
import array
import math
import sys

# Calibration knobs, tuned by eye on real footage with the user (2026-12-14). GoPro publishes no curve.
SENSOR_HFOV_DEG = 140.0  # horizontal view of the full 8:7 sensor image
OUT_HFOV_DEG = 138.0     # horizontal view kept in the output; lower = more crop
HYPER_K = 0.30           # how much more HyperView stretches the edges than the centre; 0 = even
# How straight the output is. 1 = every line straight (edges stretch, centre shrinks, so it
# needs a heavy crop); 2 = stereographic; larger = closer to fisheye (shapes natural, long
# lines curve at the edges). The user compared 1, 1.5, 2 and 3 on one frame and chose 3.
STRAIGHTEN_N = 3.0


def source_xy(x, y, ow, oh, sw, sh):
    """Where output pixel (x, y) of an ow x oh frame comes from in the sw x sh source."""
    n = STRAIGHTEN_N
    f_out = 1 / (n * math.tan(math.radians(OUT_HFOV_DEG) / 2 / n))  # output half-width = 1
    f_fish = 1 / (math.radians(SENSOR_HFOV_DEG) / 2)                # sensor half-width = 1, equidistant
    u = 2 * (x + 0.5) / ow - 1
    v = (2 * (y + 0.5) / oh - 1) * oh / ow
    r = math.hypot(u, v)
    scale = f_fish * n * math.atan(r / (n * f_out)) / r if r else f_fish / f_out
    xs = u * scale
    ys = v * scale / (7 / 8)                              # 8:7 sensor: half-height is 7/8
    xh = (1 - HYPER_K) * xs + HYPER_K * xs ** 3           # HyperView's sideways stretch
    return (xh + 1) / 2 * sw - 0.5, (ys + 1) / 2 * sh - 0.5


def write_maps(ow, oh, sw, sh, xpath, ypath):
    # ponytail: pure-Python loop, ~30 s at 3840x2160, rebuilt every render. Nearest-pixel
    # lookup (remap does not interpolate). If either hurts, cache the files / supersample.
    xs, ys = array.array("H"), array.array("H")
    for y in range(oh):
        for x in range(ow):
            sx, sy = source_xy(x, y, ow, oh, sw, sh)
            xs.append(min(max(round(sx), 0), sw - 1))
            ys.append(min(max(round(sy), 0), sh - 1))
    for path, a in ((xpath, xs), (ypath, ys)):
        if sys.byteorder == "little":
            a.byteswap()
        with open(path, "wb") as f:
            f.write(b"P5\n%d %d\n65535\n" % (ow, oh))
            a.tofile(f)
