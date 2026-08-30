"""Real-footage verification gates.

Marked ``real_footage`` and therefore **deselected by default** (see
``addopts`` in pyproject.toml).  Run them deliberately:

    pytest -m real_footage tests/test_real_footage_gates.py

These read ``/mnt/d/VideoMaking/GoPro/`` and write **only** into a pytest
tmp directory.  Nothing in this repo may write inside the library.

The gates run in order (see ``.claude/agents/media-fixtures.md``):

1. merge ``2025-11-04/HERO13 Black 2/GX01020{0,1,2}`` (~5.4 GB) and assert
   duration, stream list, and that the ``gpmd`` handler is ``GoPro MET``;
2. **hand a 60-second merged sample to the user for RaceRender** -- container
   evidence is not proof that RaceRender's GPMF parser accepts the output, and
   that cannot be verified from here;
3. only then, a full session.

Gate 1 is scaffolded below as a placeholder: it asserts on the *inputs* today,
and gets its merge assertions once ``src/o2k/render.py`` exists.  Gates 2 and 3
are declared and skipped so they stay visible in the run.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.real_footage


def test_gate1_inputs_have_the_expected_shape(gate1_clips, probe):
    """Pre-flight for gate 1: confirm the real clips still look as measured.

    HERO13 Black: hevc/hvc1 5312x2988 @ 60000/1001, has_b_frames == 0,
    streams ``hvc1, mp4a, tmcd, gpmd``, gpmd handler ``GoPro MET``.
    """
    for path in gate1_clips:
        assert probe.streams(path) == ["hevc", "aac", "tmcd", "gpmd"], path.name
        v = probe.video_stream(path)
        assert v["codec_tag_string"] == "hvc1"
        assert (v["width"], v["height"]) == (5312, 2988)
        assert v["r_frame_rate"] == "60000/1001"
        assert v["has_b_frames"] == 0
        gpmd = probe.stream_by_tag(path, "gpmd")
        assert gpmd["codec_name"] == "bin_data"
        assert gpmd["tags"]["handler_name"] == "GoPro MET"


def test_gate1_real_keyframes_are_on_the_1_001_grid(gate1_clips, probe):
    """The grid must hold deep into the file, not only at the start."""
    times = probe.keyframes(gate1_clips[0])
    assert times, "no keyframes reported"
    for t in times:
        assert abs(t - round(t / 1.001) * 1.001) < 1e-3, t


@pytest.mark.skip(reason="gate 1 merge: needs src/o2k/render.py")
def test_gate1_merge_three_chapters(gate1_clips, real_scratch, probe):
    """Merge ~5.4 GB losslessly into `real_scratch` and assert the result.

    Assert: output video duration == sum of input video durations to within
    one frame; streams == ``hevc, aac, gpmd`` (tmcd is deliberately unmapped,
    invariant #1); gpmd handler == ``GoPro MET``.
    Never assert on how long the render took -- the drive is the bottleneck.
    """
    raise NotImplementedError


@pytest.mark.skip(reason="gate 2 requires the user to open the sample in RaceRender")
def test_gate2_sixty_second_racerender_sample(gate1_clips, real_scratch):
    """Produce a 60 s merged sample and stop.

    This gate is not automatable: the user must open the sample in RaceRender
    and confirm the telemetry loads.  Container-level evidence that ``gpmd``
    survived is necessary but not sufficient.
    """
    raise NotImplementedError


@pytest.mark.skip(reason="gate 3 runs only after gates 1 and 2 pass")
def test_gate3_full_session():
    """A full session merge, once gates 1 and 2 have passed."""
    raise NotImplementedError
