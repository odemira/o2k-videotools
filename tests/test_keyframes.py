"""Windowed keyframe probing, and the ``-read_intervals`` trap that makes it hard.

Invariant #15, measured on real footage:

    -read_intervals "200%+6"        ->  keyframes 199.199 ... 204.204   (NOT 206)
    -read_intervals "2.903%+0.150"  ->  keyframe  2.002 only

ffprobe seeks **backward** to the keyframe at or before START and reads DURATION from
*there*.  So a window requested "just after t" can contain no keyframe after t at all,
and a lookup that records coverage as ``[START, START+DURATION]`` concludes "there is no
keyframe after t" when it simply never read that far.  The cut then lands somewhere else
and nothing anywhere reports an error.

Most of this file runs against a fake ffprobe that reproduces exactly that seek-back
behaviour, so the trap is exercised deterministically rather than hoped for.  The last
section runs the real thing against the fixtures.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from support import FRAME, winpath

from o2k.keyframes import (
    EXACT_TOLERANCE,
    GRID_SECONDS,
    KeyframeIndex,
    frame_align,
)

# --------------------------------------------------------------------------------------
# a fake ffprobe that seeks backward, exactly as the real one does
# --------------------------------------------------------------------------------------


class FakeFFprobe:
    """Answers ``-read_intervals START%+DURATION`` the way ffprobe 9.0.1 measurably does.

    Seeks to the last keyframe at or before START, then emits every packet from there
    until ``seek_point + DURATION`` or end of stream -- whichever comes first.  That is
    the whole of invariant #15 in six lines, and it is the only honest way to test the
    widening logic without a 3.3 GiB file.
    """

    def __init__(self, keyframes: list[float], duration: float, fps: float = 60000 / 1001):
        self.keyframes = sorted(keyframes)
        self.duration = duration
        self.frame = 1.0 / fps
        self.calls: list[tuple[float, float]] = []

    def __call__(self, argv, **kwargs):
        interval = argv[argv.index("-read_intervals") + 1]
        start_text, span_text = interval.split("%+")
        start, span = float(start_text), float(span_text)
        self.calls.append((start, span))

        seek = max((k for k in self.keyframes if k <= start + 1e-9), default=0.0)
        end = min(seek + span, self.duration)

        packets = []
        n = 0
        while True:
            pts = round(n * self.frame, 9)
            if pts > self.duration - 1e-9:
                break
            if pts >= seek - 1e-9 and pts <= end + 1e-9:
                is_key = any(abs(pts - k) < 1e-6 for k in self.keyframes)
                packets.append({"pts_time": f"{pts:.6f}", "flags": "K_" if is_key else "__"})
            n += 1

        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"packets": packets}), stderr=""
        )


class FakeBinary:
    def argv(self, *args):
        return ["ffprobe.exe", *args]


class FakeRegistry:
    ffprobe = FakeBinary()


@pytest.fixture
def fake(monkeypatch):
    """Install a fake ffprobe; return a factory for indexes over synthetic files."""
    monkeypatch.setattr("o2k.keyframes.binaries", lambda: FakeRegistry())

    holder: dict[str, FakeFFprobe] = {}

    def make(keyframes, duration, **kwargs):
        probe = FakeFFprobe(keyframes, duration)
        holder["probe"] = probe
        monkeypatch.setattr("o2k.keyframes.run", probe)
        return KeyframeIndex(cache=None, **kwargs), probe

    return make


def grid(count: int) -> list[float]:
    return [round(n * GRID_SECONDS, 6) for n in range(count)]


PATH = winpath("GX010200.MP4")


# --------------------------------------------------------------------------------------
# frame_align
# --------------------------------------------------------------------------------------


def test_frame_align_rounds_to_a_whole_frame_from_the_origin():
    assert frame_align(0.0, FRAME) == pytest.approx(0.0)
    assert frame_align(1.0, FRAME) == pytest.approx(60 * FRAME)
    # Measured from an origin, so outpoint - inpoint is a whole number of frames.
    aligned = frame_align(2.345, FRAME, origin=1.001)
    assert (aligned - 1.001) / FRAME == pytest.approx(round((aligned - 1.001) / FRAME))


def test_frame_align_is_a_no_op_for_a_nonsense_frame_duration():
    assert frame_align(1.234, 0.0) == 1.234


# --------------------------------------------------------------------------------------
# the argv
# --------------------------------------------------------------------------------------


def test_the_probe_command_is_json_only_and_windowed(fake):
    """Invariant #7: ffprobe 9.x emits every stream twice with ``-of csv``, because of
    the new ``[STREAM_GROUP]`` section.  Always ``-of json``."""
    index, _ = fake(grid(6), 5.005)
    argv = index.argv("D:\\media\\GX010200.MP4", 2.903, 0.150)

    assert "-of" in argv and argv[argv.index("-of") + 1] == "json"
    assert "csv" not in " ".join(argv)
    assert argv[argv.index("-select_streams") + 1] == "v:0"
    assert argv[argv.index("-show_entries") + 1] == "packet=pts_time,flags"
    assert argv[argv.index("-read_intervals") + 1] == "2.903000%+0.150000"


# --------------------------------------------------------------------------------------
# snap_up
# --------------------------------------------------------------------------------------


def test_snap_up_moves_forward_onto_a_probed_keyframe(fake):
    """Invariant #3: snapping *down* seeks backward and rebases the first packet to a
    negative pts.  Up is the only safe direction, and it is also the right one -- the user
    is deleting dead time."""
    index, _ = fake(grid(12), 11.011)

    snap = index.snap_up(PATH, 2.500)

    assert snap is not None
    assert snap.resolved == pytest.approx(3.003)
    assert snap.kind == "keyframe"
    assert snap.delta > 0
    assert "asked 2.500 -> cutting at 3.003 (+0.503s, snapped to keyframe)" in snap.describe()


def test_a_request_already_on_a_keyframe_is_not_moved(fake):
    index, _ = fake(grid(12), 11.011)
    snap = index.snap_up(PATH, 3.003)
    assert snap.resolved == pytest.approx(3.003)
    assert not snap.moved


def test_a_request_within_a_millisecond_of_a_keyframe_counts_as_on_it(fake):
    """Offsets recomputed from the project file's ms-rounded durations must not read as
    "off the grid" and drag the cut forward by a whole GOP."""
    index, _ = fake(grid(12), 11.011)
    snap = index.snap_up(PATH, 3.003 + EXACT_TOLERANCE / 2)
    assert snap.resolved == pytest.approx(3.003)
    assert not snap.moved


def test_snap_up_at_zero_never_probes(fake):
    """pts 0 is always a keyframe, and a whole-file concat entry needs no inpoint."""
    index, probe = fake(grid(12), 11.011)
    snap = index.snap_up(PATH, 0.0)
    assert snap.resolved == 0.0
    assert snap.kind == "start"
    assert probe.calls == []


def test_snap_up_past_the_last_keyframe_returns_none(fake):
    """A genuine "there is none" -- which elides the segment rather than guessing."""
    index, _ = fake(grid(5), 4.004)  # keyframes 0 .. 4.004
    assert index.snap_up(PATH, 4.100, duration=4.004) is None


# --------------------------------------------------------------------------------------
# invariant #15 -- the window that stops short
# --------------------------------------------------------------------------------------


def test_a_window_really_does_stop_short_of_start_plus_duration(fake):
    """The premise, reproduced: ``2.903%+0.150`` yields keyframe 2.002 only."""
    index, probe = fake(grid(12), 11.011)
    keys = index.keyframes_in(PATH, 2.903, 0.150)

    first_start, first_span = probe.calls[0]
    assert (first_start, first_span) == pytest.approx((2.853, 12.0))
    assert 2.002 in [round(k, 3) for k in index.keyframes_in(PATH, 0.0, 3.0)]
    assert keys, "the widened lookup must still cover the requested window"


def test_snap_up_widens_and_retries_across_a_gap_far_larger_than_one_gop(fake):
    """A GoPro chapter break, a dropped frame or a mode change can leave a gap far bigger
    than one GOP.  The first window then holds no keyframe after the request, and the
    lookup must scan forward rather than concluding "none" and silently moving the cut.
    """
    keyframes = [0.0, 1.001, 2.002] + [round(20.020 + n * GRID_SECONDS, 6) for n in range(10)]
    index, probe = fake(keyframes, 30.030)

    snap = index.snap_up(PATH, 3.000, duration=30.030)

    assert snap is not None, "concluded 'no keyframe' without reading far enough"
    assert snap.resolved == pytest.approx(20.020)
    assert snap.kind == "keyframe"
    assert len(probe.calls) > 1, "the lookup must widen and retry, not give up"
    # Widening, not a linear crawl: the second window is wider than the first.
    assert probe.calls[1][1] > probe.calls[0][1]


def test_coverage_is_recorded_from_the_packets_seen_not_the_window_requested(fake):
    """"No keyframe after t" and "have not looked after t" are different answers.

    A second lookup inside the span already covered must not re-probe; a lookup beyond it
    must.
    """
    index, probe = fake(grid(40), 39.039)

    index.snap_up(PATH, 2.500)
    after_first = len(probe.calls)
    index.snap_up(PATH, 3.500)
    assert len(probe.calls) == after_first, "re-probed ground it had already read"

    index.snap_up(PATH, 30.000)
    assert len(probe.calls) > after_first, "answered from an unprobed gap"


def test_a_file_with_no_keyframe_anywhere_never_invents_one(fake):
    """A 600 s file whose only keyframe is at 0 must not yield a cut position.

    ``snap_up`` returns ``None``, which ``timeline.py`` turns into a loud
    ``no_keyframe`` warning and an elided segment.  Note that the ``KeyframeError`` the
    module raises for exactly this case is unreachable -- see
    ``test_a_narrow_window_must_not_conclude_no_keyframe`` for why.
    """
    index, probe = fake([0.0], 600.0)

    assert index.snap_up(PATH, 10.0, duration=600.0) is None
    assert len(probe.calls) > 3, "must at least have widened before giving up"


def test_a_narrow_window_must_not_conclude_no_keyframe(fake):
    """Invariant #15, literally: ``2.903%+0.150`` reads keyframe 2.002 and nothing else.

    The keyframe at 3.003 exists and is one GOP away.  A lookup that answers "there is
    none" here silently moves the cut, which is the failure the whole windowing design
    exists to prevent -- and the widening machinery below it never gets a chance to run.
    """
    index, probe = fake(grid(12), 11.011, window=0.150)

    snap = index.snap_up(PATH, 2.903, duration=11.011)

    assert snap is not None, "concluded 'no keyframe after 2.903' having read only to 2.15"
    assert snap.resolved == pytest.approx(3.003)
    assert len(probe.calls) > 1


# --------------------------------------------------------------------------------------
# snap_down
# --------------------------------------------------------------------------------------


def test_snap_down_moves_backward_onto_a_probed_keyframe(fake):
    index, _ = fake(grid(12), 11.011)
    snap = index.snap_down(PATH, 2.500)
    assert snap.resolved == pytest.approx(2.002)
    assert snap.kind == "keyframe"
    assert snap.delta < 0


def test_snap_down_before_the_first_keyframe_lands_on_the_file_start(fake):
    index, _ = fake(grid(12), 11.011)
    snap = index.snap_down(PATH, 0.0)
    assert snap.resolved == 0.0
    assert snap.kind == "start"


# --------------------------------------------------------------------------------------
# known_keyframe -- preflight's hard block depends on this never probing
# --------------------------------------------------------------------------------------


def test_known_keyframe_never_probes(fake):
    """``preflight.py`` uses it to distinguish "measured" from "computed".  If it probed,
    a computed in-point would validate itself."""
    index, probe = fake(grid(12), 11.011)

    assert index.known_keyframe(PATH, 3.003) is False
    assert probe.calls == []

    index.snap_up(PATH, 2.500)
    assert index.known_keyframe(PATH, 3.003) is True
    assert index.known_keyframe(PATH, 3.100) is False


# --------------------------------------------------------------------------------------
# grid sanity -- checked, never assumed
# --------------------------------------------------------------------------------------


def test_a_file_on_the_grid_reports_no_grid_problem(fake):
    index, _ = fake(grid(12), 11.011)
    index.keyframes_in(PATH, 0.0, 11.011)
    assert index.grid_problems() == ()
    assert index.grid_reports()[0].ok


def test_a_file_off_the_grid_is_reported_loudly_but_still_snapped_correctly(fake):
    """A firmware change must not make the tool snap to imaginary keyframes -- positions
    always come from the probe; the grid check only decides whether to shout."""
    # Every 30 frames instead of every 60: still on real frame boundaries, so ffprobe
    # would actually report them, but half the expected grid interval.
    off = [round(n * GRID_SECONDS / 2, 6) for n in range(7)]
    index, _ = fake(off, 3.003)

    snap = index.snap_up(PATH, 1.200)
    assert snap.resolved == pytest.approx(1.5015), "still a probed position, not a grid guess"

    problems = index.grid_problems()
    assert len(problems) == 1
    assert "NOT on the expected 1.001s grid" in problems[0].message
    assert "check the camera firmware or capture mode" in problems[0].message


# --------------------------------------------------------------------------------------
# caching
# --------------------------------------------------------------------------------------


def test_a_second_lookup_of_the_same_boundary_costs_no_probe(fake):
    index, probe = fake(grid(12), 11.011)
    index.snap_up(PATH, 2.500)
    calls = len(probe.calls)
    for _ in range(5):
        assert index.snap_up(PATH, 2.500).resolved == pytest.approx(3.003)
    assert len(probe.calls) == calls


# --------------------------------------------------------------------------------------
# the real thing, against the fixtures
# --------------------------------------------------------------------------------------


@pytest.fixture
def real_index(ffprobe_bin):
    return KeyframeIndex(cache=None)


def test_real_probe_snaps_up_onto_the_fixture_grid(media, real_index):
    from o2k.winexec import WinPath

    clip = WinPath.from_linux(str(media.chapters[0]))  # 240 frames, keyframes 0/1.001/...

    assert real_index.snap_up(clip, 2.500).resolved == pytest.approx(3.003, abs=1e-4)
    assert real_index.snap_up(clip, 0.0).resolved == 0.0
    assert real_index.snap_down(clip, 2.500).resolved == pytest.approx(2.002, abs=1e-4)
    assert real_index.grid_problems() == ()


def test_real_probe_reports_no_keyframe_past_the_end_of_the_file(media, real_index):
    from o2k.winexec import WinPath

    clip = WinPath.from_linux(str(media.chapters[2]))  # 120 frames = 2.002 s
    assert real_index.snap_up(clip, 2.500, duration=2.002) is None
