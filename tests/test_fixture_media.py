"""Structural self-checks on the synthetic media.

These do not test the engine.  They test that the *fixtures* still mirror the
real cameras -- a fixture that has drifted is worse than no fixture at all,
because every engine test built on it would then be asserting the wrong shape.

Every number here was measured against the real footage; see
``docs/ffmpeg-invariants.md`` and ``tests/README.md``.
"""

from __future__ import annotations

import subprocess

import pytest

KEYFRAME_INTERVAL = 1.001
TOLERANCE = 1e-6


# --------------------------------------------------------------------------
# The two properties in-point snapping and mid-GOP truncation depend on
# --------------------------------------------------------------------------


def test_keyframes_sit_on_the_1_001_second_grid(media, probe):
    """Measured, not assumed: the -force_key_frames flags actually landed."""
    for path in media.all_clips:
        times = probe.keyframes(path)
        assert times, f"{path.name}: no keyframes reported"
        assert times[0] == 0.0
        for t in times:
            n = round(t / KEYFRAME_INTERVAL)
            assert abs(t - n * KEYFRAME_INTERVAL) < TOLERANCE, (
                f"{path.name}: keyframe at {t} is off the n*1.001 grid"
            )


def test_no_b_frames_anywhere(media, probe):
    """Mid-GOP `outpoint` truncation is only safe because of this."""
    for path in media.all_clips:
        assert probe.video_stream(path)["has_b_frames"] == 0, path.name


def test_frame_rate_is_60000_1001(media, probe):
    for path in media.all_clips:
        if path == media.mismatch_framerate:
            continue
        v = probe.video_stream(path)
        assert v["r_frame_rate"] == "60000/1001", path.name
        assert v["time_base"] == "1/60000", path.name


# --------------------------------------------------------------------------
# Stream layout
# --------------------------------------------------------------------------


def test_hero13_shaped_clips_have_four_streams(media, probe):
    for path in [*media.chapters, media.clip_0201, media.clip_0203]:
        assert probe.streams(path) == ["hevc", "aac", "tmcd", "gpmd"], path.name
        assert probe.video_stream(path)["codec_tag_string"] == "hvc1"


def test_hero8_shaped_clips_have_five_streams(media, probe):
    for path in [*media.hero8_pair, media.mismatch_streams5]:
        assert probe.streams(path) == ["h264", "aac", "tmcd", "gpmd", "fdsc"], path.name
        assert probe.video_stream(path)["codec_tag_string"] == "avc1"


def test_gpmd_track_is_bin_data_with_the_gopro_handler(media, probe):
    """The triple the engine keys on: codec bin_data, tag gpmd, handler GoPro MET."""
    for path in media.chapters + media.hero8_pair:
        gpmd = probe.stream_by_tag(path, "gpmd")
        assert gpmd is not None, f"{path.name}: no gpmd stream"
        assert gpmd["codec_name"] == "bin_data"
        assert gpmd["codec_type"] == "data"
        assert gpmd["tags"]["handler_name"] == "GoPro MET"


def test_gpmd_index_must_be_probed_not_assumed(media, probe):
    """gpmd is index 3 here, as on the real cameras -- but tmcd sits at 2.

    A hardcoded ``-map 0:2`` picks the unmuxable tmcd track and fails; that is
    exactly the failure this fixture is here to catch.
    """
    for path in media.chapters:
        streams = probe.streams(path)
        assert streams.index("tmcd") == 2
        assert streams.index("gpmd") == 3


# --------------------------------------------------------------------------
# The documented ffmpeg failures must reproduce here, not only on real footage
# --------------------------------------------------------------------------


def test_map_0_copy_unknown_fails_on_the_tmcd_track(media, ffmpeg_bin, render_dir):
    """Invariant #1. If this ever starts passing, the fixture lost its tmcd track."""
    out = render_dir / "out.mp4"
    r = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
         "-i", _win(media.chapters[0]), "-map", "0", "-c", "copy", "-copy_unknown",
         "-f", "mp4", _win(out)],
        capture_output=True, text=True,
    )
    assert r.returncode != 0 or "Could not write header" in r.stderr
    assert "codec none" in r.stderr or "not currently supported in container" in r.stderr


def test_matroska_refuses_the_gpmd_track(media, ffmpeg_bin, render_dir):
    """Invariant #2: MP4 is the only legal container once gpmd is mapped."""
    out = render_dir / "out.mkv"
    r = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
         "-i", _win(media.chapters[0]),
         "-map", "0:0", "-map", "0:1", "-map", "0:3", "-c", "copy",
         "-f", "matroska", _win(out)],
        capture_output=True, text=True,
    )
    assert "Only audio, video, and subtitles are supported for Matroska" in r.stderr


def test_inpoint_off_the_grid_produces_negative_timestamps(media, ffprobe_bin, render_dir):
    """Invariant #3, reproduced on the fixtures.

    ``inpoint 2.5`` seeks *back* to the 2.002 keyframe and rebases as
    ``pts - inpoint``, so the first packet lands at -0.498.  Snapping the
    in-point *up* to a probed keyframe is what fixes it -- and then the first
    packet is exactly 0.000.  (The doc measured -0.996 from ``inpoint 5.0`` on
    a long real file; same arithmetic, shorter fixture.)
    """
    clip = media.chapters[0]  # 240 frames, keyframes at 0 / 1.001 / 2.002 / 3.003
    off_grid = _packets(ffprobe_bin, _ffconcat(render_dir, clip, inpoint=2.5))
    assert off_grid[0] == pytest.approx(2.002 - 2.5, abs=1e-6)

    on_grid = _packets(ffprobe_bin, _ffconcat(render_dir, clip, inpoint=2.002))
    assert on_grid[0] == pytest.approx(0.0, abs=1e-6)


def test_a_windows_path_in_a_filter_argument_is_silently_mangled(
    media, ffmpeg_bin, tmp_path
):
    """Invariant #19, reproduced.

    ``-af "ametadata=mode=print:file=\\\\wsl.localhost\\...\\m.txt"`` writes a file
    literally named ``wsl.localhostUbuntu-22.04...m.txt`` **in the process's working
    directory**: every backslash is eaten as a filtergraph escape, the path collapses to
    a relative filename, and ffmpeg exits 0.  Nothing anywhere reports a problem.

    Pinned here so that if a future ffmpeg starts failing loudly instead, whoever relied
    on this finds out from a test rather than from a mystery file.
    """
    from o2k.winexec import WinPath

    source = WinPath.from_linux(str(media.chapters[0]))
    target = WinPath.from_linux(str(tmp_path / "meta.txt"))

    result = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
         "-i", source.win,
         "-af", f"ametadata=mode=print:file={target.win}",
         "-f", "null", "-"],
        capture_output=True, text=True, cwd=str(tmp_path),
    )

    assert result.returncode == 0, "the failure is silent -- that is the whole problem"
    assert not (tmp_path / "meta.txt").exists(), "the file did NOT go where it was asked"

    collapsed = [
        p.name for p in tmp_path.iterdir() if "wsl.localhost" in p.name and "\\" not in p.name
    ]
    assert collapsed, sorted(p.name for p in tmp_path.iterdir())
    assert "\\" not in collapsed[0], "every backslash was consumed as an escape"


# --------------------------------------------------------------------------
# Directory shapes and the filename grammar
# --------------------------------------------------------------------------


def test_both_source_shapes_exist(media):
    assert media.hero13_day.is_dir()
    assert media.card_dir.is_dir()
    assert media.card_dir.parent.name == "100GOPRO" or media.card_dir.name == "100GOPRO"
    assert (media.card / "DCIM").is_dir()


def test_chapter_comes_before_clip_in_the_filename(media):
    """GX + 2-digit CHAPTER + 4-digit CLIP.  Chapters 01/02/03 of clip 0200."""
    names = [p.name for p in media.chapters]
    assert names == ["GX010200.MP4", "GX020200.MP4", "GX030200.MP4"]


def test_decoy_outputs_sit_beside_the_sources_and_are_readable(media, probe):
    """They must be excluded by the NAME, not by being unreadable."""
    for path in media.decoys:
        assert path.is_file()
        assert probe.video_frames(path) > 0


def test_missing_middle_chapter(media):
    day = media.missing_chapter_day
    assert (day / "GX010300.MP4").is_file()
    assert not (day / "GX020300.MP4").exists()
    assert (day / "GX030300.MP4").is_file()


def test_card_proxies_are_present(media):
    assert media.card_proxy.is_file()
    assert media.card_thumb.is_file()


def test_pathological_names_exist(media):
    for path in (media.name_full_house, media.name_spaces, media.name_quote,
                 media.name_emoji, media.name_nested_dirs,
                 media.pathological_camera_dir / "GX010500.MP4"):
        assert path.is_file(), path


def test_hero8_clips_share_a_broken_creation_time(media, probe):
    """CLAUDE.md: never order by creation_time.  This is the trap, fixtured."""
    times = {probe.json(p)["format"]["tags"]["creation_time"] for p in media.hero8_pair}
    assert len(times) == 1


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _win(path) -> str:
    from generate import win

    return win(path)


def _ffconcat(dirpath, clip, inpoint: float):
    from generate import win

    script = dirpath / f"in{inpoint}.ffconcat"
    fwd = win(clip).replace("\\", "/")
    script.write_text(f"ffconcat version 1.0\nfile '{fwd}'\ninpoint {inpoint}\n")
    return script


def _packets(ffprobe_bin, script) -> list[float]:
    from generate import win

    out = subprocess.run(
        [ffprobe_bin, "-v", "error", "-f", "concat", "-safe", "0",
         "-select_streams", "v:0", "-show_entries", "packet=pts_time",
         "-of", "csv=p=0", "-i", win(script)],
        capture_output=True, text=True, check=True,
    ).stdout
    return [float(line.split(",")[0]) for line in out.splitlines() if line.strip()]
