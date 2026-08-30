"""Assembling the render request and the ffmpeg command line.

Every flag in the canonical command is there because something measurably broke without
it, or measurably broke with it.  The two that are load-bearing *together*:

* ``-map 0:0 -map 0:1 -map 0:<gpmd>`` and **never** ``-map 0 -copy_unknown`` -- the
  ``tmcd`` track cannot be muxed at all (``codec none``);
* ``-avoid_negative_ts make_zero``, which is safe **only** because ``tmcd`` is unmapped:
  the input ``tmcd`` carries a packet at -3.34 s and ``make_zero`` would shift the whole
  output to accommodate it.
"""

from __future__ import annotations

import pytest
from support import winpath

from o2k.keyframes import KeyframeIndex
from o2k.render import (
    PARTIAL_RE,
    RenderError,
    RenderOptions,
    build_argv,
    keyframe_snapper,
    new_job_id,
    partial_name,
    prepare,
    write_unit_script,
)
from o2k.timeline import build_plan, members_from_media
from o2k.winexec import WinPath

pytestmark = pytest.mark.requires_wsl


@pytest.fixture(scope="module")
def kf(ffprobe_bin):
    """A real keyframe index with the on-disk cache disabled: cold, but tiny files."""
    return KeyframeIndex(cache=None)


@pytest.fixture
def infos(media):
    from o2k.probe import probe_many

    return probe_many(media.chapters)


def argv_of(request, unit_index: int = 0):
    from o2k.render import argv_for_unit

    unit = request.units[unit_index]
    return argv_for_unit(request, unit, winpath("job.ffconcat"), unit.output)


# --------------------------------------------------------------------------------------
# the command line
# --------------------------------------------------------------------------------------


def test_the_canonical_command_maps_explicitly_and_copies():
    argv = build_argv(
        winpath("job.ffconcat"),
        ("-map", "0:0", "-map", "0:1", "-map", "0:3"),
        winpath("out.mp4"),
        tag_hvc1=True,
        creation_time="2025-11-04T10:34:57.000000Z",
    )
    joined = " ".join(argv)

    assert "-f concat -safe 0 -i D:\\media\\job.ffconcat" in joined
    assert "-map 0:0 -map 0:1 -map 0:3 -c copy" in joined
    assert "-tag:v hvc1" in joined
    assert "-avoid_negative_ts make_zero" in joined
    assert "-movflags +use_metadata_tags" in joined
    assert "-metadata creation_time=2025-11-04T10:34:57.000000Z" in joined
    assert joined.endswith("-f mp4 D:\\media\\out.mp4")


def test_copy_unknown_is_never_emitted():
    """Invariant #1: ``-map 0 -c copy -copy_unknown`` fails outright on this footage, and
    keeping ``-copy_unknown`` around invites a later simplification back to ``-map 0``."""
    argv = build_argv(
        winpath("job.ffconcat"), ("-map", "0:0"), winpath("out.mp4"), tag_hvc1=False
    )
    assert "-copy_unknown" not in argv
    maps = [argv[i + 1] for i, a in enumerate(argv) if a == "-map"]
    assert maps and all(":" in m for m in maps), f"a bare `-map 0` would fail outright: {maps}"


def test_genpts_is_never_emitted():
    """Invariant #6: timestamps across a chapter seam are already bit-exactly continuous;
    ``+genpts`` would synthesise timestamps over correct ones."""
    argv = build_argv(winpath("j.ffconcat"), ("-map", "0:0"), winpath("o.mp4"), tag_hvc1=False)
    assert "genpts" not in " ".join(argv)


def test_faststart_is_off_by_default_and_opt_in():
    """A real second pass: roughly +12 minutes on a 43 GB output, for progressive HTTP
    streaming that nothing in this workflow needs."""
    off = build_argv(winpath("j.ffconcat"), ("-map", "0:0"), winpath("o.mp4"), tag_hvc1=False)
    on = build_argv(
        winpath("j.ffconcat"), ("-map", "0:0"), winpath("o.mp4"), tag_hvc1=False, faststart=True
    )
    assert "+faststart" not in " ".join(off)
    assert "-movflags +use_metadata_tags+faststart" in " ".join(on)
    assert "frag_keyframe" not in " ".join(on), "fragmented MP4 breaks GPMF parsers"


def test_hvc1_tagging_follows_the_actual_codec():
    """Tagging an H.264 stream ``hvc1`` is a lie the demuxer at the other end has to
    unpick."""
    h264 = build_argv(winpath("j.ffconcat"), ("-map", "0:0"), winpath("o.mp4"), tag_hvc1=False)
    assert "-tag:v" not in h264


def test_rendering_without_an_explicit_map_is_refused():
    with pytest.raises(RenderError) as exc:
        build_argv(winpath("j.ffconcat"), (), winpath("o.mp4"), tag_hvc1=False)
    assert "Could not find tag for codec none" in str(exc.value)
    assert "tmcd track cannot be muxed" in str(exc.value)


def test_progress_goes_to_stdout_and_the_human_stats_are_silenced():
    """``-nostats`` keeps stderr carrying only real diagnostics, which is what the stderr
    drain reports back on a failure."""
    argv = build_argv(winpath("j.ffconcat"), ("-map", "0:0"), winpath("o.mp4"), tag_hvc1=False)
    assert "-progress" in argv and argv[argv.index("-progress") + 1] == "pipe:1"
    assert "-nostats" in argv


def test_argv_is_a_list_and_paths_are_the_windows_representation():
    """Never ``shell=True``: real filenames contain spaces, U+FF5C and emoji."""
    script = winpath("SWS Sprints ｜ 🚜.ffconcat")
    argv = build_argv(script, ("-map", "0:0"), winpath("o.mp4"), tag_hvc1=False)
    assert isinstance(argv, list)
    assert script.win in argv
    assert all("/" not in a or not a.startswith("D:") for a in argv)


# --------------------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------------------


def test_prepare_resolves_a_merge_into_one_unit(media, infos, kf, tmp_path):
    output = WinPath.of(str(tmp_path / "merged.MP4"))
    request = prepare(infos, output, index=kf)

    assert len(request.units) == 1
    assert request.units[0].output == output
    assert request.has_gpmd
    assert request.map_plan.map_args == ("-map", "0:0", "-map", "0:1", "-map", "0:3")
    assert request.tag_hvc1, "the fixtures are hevc"
    assert request.creation_time == infos[0].creation_time
    assert request.planned_duration == pytest.approx(sum(i.video.duration for i in infos), abs=1e-6)
    assert [s.whole_file for s in request.plan.segments] == [True, True, True]


def test_prepare_snaps_in_points_onto_probed_keyframes(media, infos, kf, tmp_path):
    output = WinPath.of(str(tmp_path / "trimmed.MP4"))
    request = prepare(infos, output, keeps=[(0.0, 2.5), (5.5, 10.010)], index=kf)

    inpoints = [s for s in request.plan.segments if s.inpoint is not None]
    assert inpoints
    for segment in inpoints:
        assert segment.in_snap.kind == "keyframe"
        assert segment.in_snap.delta >= 0


def test_split_output_produces_one_numbered_file_per_kept_region(media, infos, kf, tmp_path):
    """Also the coarse checkpointing: the finished units survive a cancel."""
    output = WinPath.of(str(tmp_path / "session.MP4"))
    request = prepare(
        infos,
        output,
        keeps=[(0.0, 3.0), (5.0, 10.010)],
        options=RenderOptions(split_output=True),
        index=kf,
    )

    assert [u.output.name for u in request.units] == ["session-01.MP4", "session-02.MP4"]
    assert sum(u.planned_duration for u in request.units) == pytest.approx(
        request.planned_duration
    )
    assert request.outputs == tuple(u.output for u in request.units)


def test_an_mkv_output_is_refused_when_telemetry_is_mapped(media, infos, kf, tmp_path):
    """Invariant #2: ``Only audio, video, and subtitles are supported for Matroska``."""
    with pytest.raises(RenderError) as exc:
        prepare(infos, str(tmp_path / "out.mkv"), index=kf)
    assert "container must be MP4" in str(exc.value)
    assert "Matroska cannot carry a data stream" in str(exc.value)


def test_a_render_with_nothing_left_is_refused(media, infos, kf, tmp_path):
    tiny = [(0.0, 0.0005)]
    with pytest.raises(Exception) as exc:
        prepare(infos, str(tmp_path / "out.MP4"), keeps=tiny, index=kf)
    assert "nothing" in str(exc.value).lower()


def test_prepare_with_no_members_is_refused(tmp_path):
    with pytest.raises(RenderError, match="no members"):
        prepare([], str(tmp_path / "out.MP4"))


def test_a_prebuilt_plan_is_reused_rather_than_resnapped(media, infos, kf, tmp_path):
    """A re-render with unchanged cuts must not re-probe."""
    plan = build_plan(
        members_from_media(infos), [(0.0, 3.0)], snap_up=keyframe_snapper(kf)
    )
    before = kf.probe_count
    request = prepare(infos, str(tmp_path / "out.MP4"), plan=plan, index=kf)
    assert request.plan is plan
    assert kf.probe_count == before


# --------------------------------------------------------------------------------------
# the partial file
# --------------------------------------------------------------------------------------


def test_the_partial_name_is_a_dotfile_carrying_the_job_id():
    """Leading dot so a half-written 40 GB file does not look like a finished render, and
    so discovery -- which ignores dotfiles -- can never pick one up."""
    name = partial_name("2025-11-04_HERO13-Black-2.MP4", "abc123def456")

    assert name == ".2025-11-04_HERO13-Black-2.o2k-abc123def456.partial.mp4"
    assert name.startswith(".")
    assert PARTIAL_RE.match(name)
    assert PARTIAL_RE.match(name).group("job") == "abc123def456"


@pytest.mark.parametrize(
    "name",
    [
        "2025-11-04.MP4",
        ".2025-11-04.partial.mp4",
        "o2k-abc123.partial.mp4",
        ".foo.o2k-.partial.mp4",
    ],
)
def test_unrelated_files_are_not_mistaken_for_partials(name):
    assert PARTIAL_RE.match(name) is None


def test_job_ids_are_unique():
    assert len({new_job_id() for _ in range(200)}) == 200


def test_the_unit_script_lands_in_a_work_dir_beside_the_output(media, infos, kf, tmp_path):
    """Same volume as the output on purpose: ``/tmp`` is inside the WSL VHD and the
    Windows ffmpeg reaches it only over a slow UNC path."""
    output = WinPath.of(str(tmp_path / "merged.MP4"))
    request = prepare(infos, output, index=kf)

    script = write_unit_script(request, request.units[0], "abc123")

    assert script.parent.name == ".o2k-work"
    assert script.parent.parent.linux == str(tmp_path)
    text = open(script.linux, encoding="utf-8").read()
    assert text.startswith("ffconcat version 1.0")
    assert "o2k render job abc123" in text
    assert "unit 1 of 1" in text
    assert "\\" not in text.split("\n", 1)[1]
