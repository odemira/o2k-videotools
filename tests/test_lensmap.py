import lensmap

OW, OH, SW, SH = 64, 36, 640, 360


def test_centre_maps_to_centre():
    x, y = lensmap.source_xy(31.5, 17.5, OW, OH, SW, SH)
    assert abs(x - 319.5) < 1e-6 and abs(y - 179.5) < 1e-6


def test_left_right_mirror():
    left = lensmap.source_xy(0, 10, OW, OH, SW, SH)
    right = lensmap.source_xy(63, 10, OW, OH, SW, SH)
    assert abs(left[0] + right[0] - (SW - 1)) < 1e-6
    assert abs(left[1] - right[1]) < 1e-6


def test_monotonic_and_inside_the_source():
    for y in range(OH):
        xs = [lensmap.source_xy(x, y, OW, OH, SW, SH) for x in range(OW)]
        assert [p[0] for p in xs] == sorted(p[0] for p in xs)
        assert all(0 <= px <= SW - 1 and 0 <= py <= SH - 1 for px, py in xs)


def test_write_maps(tmp_path):
    lensmap.write_maps(OW, OH, SW, SH, tmp_path / "x.pgm", tmp_path / "y.pgm")
    header = b"P5\n64 36\n65535\n"
    for name in ("x.pgm", "y.pgm"):
        data = (tmp_path / name).read_bytes()
        assert data.startswith(header) and len(data) == len(header) + OW * OH * 2
    x = (tmp_path / "x.pgm").read_bytes()[len(header):]
    assert int.from_bytes(x[:2], "big") < int.from_bytes(x[-2:], "big")


def test_default_keeps_nearly_the_whole_width():
    """The user rejected the fully straight view as too cropped (it used 65% of the width)."""
    left, _ = lensmap.source_xy(0, 17.5, OW, OH, SW, SH)
    assert left < 0.03 * SW
