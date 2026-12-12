import struct

import pytest

import gps


def klv(key, typ, size, payload):
    count = len(payload) // size
    return key + bytes([typ, size]) + count.to_bytes(2, "big") + payload + b"\0" * (-len(payload) % 4)


def gps9(lat, lon, fix):
    return struct.pack(">7l2H", round(lat * 1e7), round(lon * 1e7), 0, 0, 0, 0, 0, 100, fix)


SCAL = klv(b"SCAL", ord("l"), 4, b"".join(struct.pack(">l", v) for v in (10**7, 10**7, 1000, 1000, 100, 1, 1000, 100, 1)))


def stream(*points):
    strm = klv(b"STRM", 0, 1, SCAL + klv(b"GPS9", ord("?"), 32, b"".join(gps9(*p) for p in points)))
    other = klv(b"STRM", 0, 1, klv(b"ACCL", ord("s"), 6, b"\0" * 12))
    return klv(b"DEVC", 0, 1, other + strm)


def test_parse_gps9():
    got = gps.parse_gps9(stream((38.7, -9.1, 3), (38.7001, -9.0999, 0)))
    assert got == [(pytest.approx(38.7), pytest.approx(-9.1), 3), (pytest.approx(38.7001), pytest.approx(-9.0999), 0)]


def test_parse_ignores_garbage():
    assert gps.parse_gps9(b"") == [] and gps.parse_gps9(b"\0" * 64) == []


def two_passes():
    """Eastwards along a straight twice, 30 s apart, one sample a second."""
    one = [(float(i), 38.7, -9.1 + i * 0.0001) for i in range(10)]
    return one + [(t + 30, lat, lon) for t, lat, lon in one]


def test_crossings_interpolate_and_drop_the_return_trip():
    line = ((38.6999, -9.09955), (38.7001, -9.09955))
    # the jump back to the start of the straight also crosses the line, 15 s after the
    # first crossing; min_lap drops it
    assert gps.crossings(two_passes(), line) == [pytest.approx(4.5), pytest.approx(34.5)]


def test_line_at_builds_a_line_the_track_crosses():
    s = two_passes()
    assert gps.crossings(s, gps.line_at(s, 4.5)) == [pytest.approx(4.5), pytest.approx(34.5)]


def test_no_fix_exits_3(monkeypatch):
    monkeypatch.setattr(gps, "gpmd_bytes", lambda p: stream((0.0, 0.0, 0)))
    monkeypatch.setattr(gps, "duration", lambda p: 10.0)
    with pytest.raises(SystemExit) as e:
        gps.samples(["a.mp4"])
    assert e.value.code == 3


def test_samples_time_runs_across_chapters(monkeypatch):
    monkeypatch.setattr(gps, "gpmd_bytes", lambda p: stream((38.7, -9.1, 3), (38.7, -9.1, 3)))
    monkeypatch.setattr(gps, "duration", lambda p: 10.0)
    assert [t for t, _, _ in gps.samples(["a.mp4", "b.mp4"])] == [0.0, 5.0, 10.0, 15.0]
