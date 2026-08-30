"""Discover -> group -> plan -> preflight -> render, with the real Windows ffmpeg.

Everything else in the suite tests one seam.  This runs the whole pipeline over the
synthetic library and asserts on the file that comes out the other end -- because a
plan that is right and a render that is wrong look identical from inside the plan.

Two rules the assertions here obey:

* **stream identities, never counts** (invariant #18).  The mov muxer regenerates its
  own ``tmcd``, so a 3-stream map legitimately writes a 4-stream file.
* **duration to within one frame**, from the *video* stream.  The container duration is
  skewed by AAC priming and by ``-avoid_negative_ts``.

Invariant #16 is why there is no assertion here that a bad in-point would be caught by
probing the output: the mp4 muxer hides a negative demuxer timeline inside an edit list
and ``format.start_time`` reads back positive.  That check lives in ``preflight.py`` and
is tested in ``test_preflight.py``; probing the output is only ever a backstop.
"""

from __future__ import annotations

import os

import pytest

from o2k.concat import work_dir_for
from o2k.discover import LibrarySource
from o2k.grouping import group
from o2k.jobs import JobState, RenderJob
from o2k.keyframes import KeyframeIndex
from o2k.preflight import preflight
from o2k.probe import probe, probe_many
from o2k.project import Project
from o2k.render import RenderOptions, prepare
from o2k.winexec import WinPath

FRAME = 1001 / 60000
GIB = 1024**3


@pytest.fixture(scope="module")
def kf(ffprobe_bin):
    return KeyframeIndex(cache=None)


@pytest.fixture
def session(media):
    """The three chapters of clip 0200 plus clip 0201, as the app would propose them."""
    scan = LibrarySource(str(media.library)).scan()
    sessions = group(scan, probe_many(scan.paths))
    return sessions["2025-11-04_HERO13-Black-2_0200"]


def run(request, kf, **kwargs):
    report = preflight(request, index=kf, free_bytes=500 * GIB)
    assert report.ok, report.describe()
    job = RenderJob(request, index=kf, **kwargs)
    result = job.run()
    assert result.status == JobState.COMPLETED, result.describe()
    return result


def layout_of(path) -> tuple[str, ...]:
    return probe(path).stream_layout


def video_duration(path) -> float:
    info = probe(path)
    assert info.video is not None
    return float(info.video.duration)


# --------------------------------------------------------------------------------------
# merge
# --------------------------------------------------------------------------------------


def test_a_three_chapter_merge_keeps_its_telemetry_and_its_length(media, kf, tmp_path):
    infos = probe_many(media.chapters)
    expected = sum(i.video.duration for i in infos)

    request = prepare(infos, str(tmp_path / "merged.MP4"), index=kf)
    assert request.planned_duration == pytest.approx(expected, abs=1e-6)

    result = run(request, kf)
    output = result.outputs[0]

    assert video_duration(output) == pytest.approx(request.planned_duration, abs=FRAME)

    # Identities, not counts: `tmcd` here is the muxer's own, regenerated (#18).
    layout = layout_of(output)
    assert "hvc1" in layout and "mp4a" in layout and "gpmd" in layout
    assert "fdsc" not in layout, "fdsc is deliberately dropped"

    written = probe(output)
    gpmd = next(s for s in written.streams if s.codec_tag == "gpmd")
    assert gpmd.handler_name == "GoPro MET", "the wrong track may have been mapped"
    assert written.video.index == 0 and written.audio.index == 1


def test_the_merged_output_carries_the_first_members_creation_time(media, kf, tmp_path):
    """The concat demuxer exposes no container metadata, so ``-map_metadata 0`` is a
    no-op; without an explicit injection the output is stamped with the render time."""
    infos = probe_many(media.chapters)
    result = run(prepare(infos, str(tmp_path / "merged.MP4"), index=kf), kf)

    written = probe(result.outputs[0])
    assert written.creation_time is not None
    assert written.creation_time.startswith("2025-11-04")


def test_a_merge_across_a_seam_is_frame_exact(media, kf, tmp_path):
    """Invariant #6: video is bit-exactly continuous at a chapter boundary, so the merged
    frame count is the sum of the parts with nothing lost or invented at the join."""
    infos = probe_many(media.chapters)
    expected_frames = sum(i.video.nb_frames for i in infos)

    result = run(prepare(infos, str(tmp_path / "merged.MP4"), index=kf), kf)

    written = probe(result.outputs[0])
    assert written.video.nb_frames == expected_frames


# --------------------------------------------------------------------------------------
# merge + trim in one pass
# --------------------------------------------------------------------------------------


def test_merge_and_trim_in_one_pass(media, kf, tmp_path):
    """Two cuts: one interior to a chapter (the same file listed twice) and one across a
    seam.  Exactly the shape a real session produces."""
    infos = probe_many(media.chapters)  # 4.004 + 4.004 + 2.002 = 10.010
    # 1.5 -> 2.5 is interior to chapter 01 (there is a keyframe at 3.003 to resume from);
    # 7.0 -> 8.5 spans the 02/03 seam.
    keeps = [(0.0, 1.5), (2.5, 7.0), (8.5, 10.010)]

    request = prepare(infos, str(tmp_path / "trimmed.MP4"), keeps=keeps, index=kf)

    # The interior cut must produce two entries for chapter 01.
    names = [s.name for s in request.plan.segments]
    assert names.count("GX010200.MP4") == 2
    first, second = [s for s in request.plan.segments if s.name == "GX010200.MP4"]
    assert first.outpoint is not None and second.inpoint is not None
    assert first.end <= second.start

    script = work_dir_for(WinPath.of(str(tmp_path / "trimmed.MP4")))
    result = run(request, kf)
    output = result.outputs[0]

    assert video_duration(output) == pytest.approx(request.planned_duration, abs=FRAME)
    assert "gpmd" in layout_of(output)
    assert probe(output).streams[0].codec_tag == "hvc1"
    assert os.path.isdir(script.linux)


def test_a_trimmed_output_still_starts_at_zero(media, kf, tmp_path):
    """A backstop only -- invariant #16 says the muxer can hide a negative timeline in an
    edit list, so a positive ``start_time`` proves nothing on its own.  It is still worth
    failing loudly if even the backstop trips."""
    infos = probe_many(media.chapters)
    result = run(
        prepare(infos, str(tmp_path / "trimmed.MP4"), keeps=[(1.5, 8.0)], index=kf), kf
    )

    raw = probe(result.outputs[0]).raw
    start = float(raw["format"]["start_time"])
    assert start >= -0.001, f"negative timestamps leaked through: {start}"


def test_a_short_but_legal_trim_still_carries_telemetry(media, kf, tmp_path):
    """The other side of invariant #17's hard block.

    Preflight refuses anything under one ~1.001 s telemetry sample.  Just over that
    threshold the track must genuinely survive -- otherwise the block is set in the wrong
    place and the user loses telemetry with no warning at all.
    """
    infos = probe_many([media.chapters[0]])
    request = prepare(infos, str(tmp_path / "short.MP4"), keeps=[(0.0, 1.5)], index=kf)
    assert request.planned_duration > 1.001

    result = run(request, kf)
    written = probe(result.outputs[0])

    gpmd = next((s for s in written.streams if s.codec_tag == "gpmd"), None)
    assert gpmd is not None, "the telemetry track vanished from a legal short trim"
    assert gpmd.handler_name == "GoPro MET"


def test_a_cut_swallowing_a_whole_chapter_drops_it_from_the_output(media, kf, tmp_path):
    infos = probe_many(media.chapters)
    keeps = [(0.0, 4.004), (8.008, 10.010)]  # chapter 02 removed entirely

    request = prepare(infos, str(tmp_path / "trimmed.MP4"), keeps=keeps, index=kf)
    assert [m.name for m in request.plan.dropped_members] == ["GX020200.MP4"]

    result = run(request, kf)
    assert video_duration(result.outputs[0]) == pytest.approx(
        request.planned_duration, abs=FRAME
    )


def test_split_output_writes_one_file_per_stint(media, kf, tmp_path):
    """Also the checkpointing story: each finished file survives a later cancel."""
    infos = probe_many(media.chapters)
    request = prepare(
        infos,
        str(tmp_path / "session.MP4"),
        keeps=[(0.0, 3.0), (5.0, 10.010)],
        options=RenderOptions(split_output=True),
        index=kf,
    )

    seen = []
    result = run(request, kf, on_progress=seen.append)

    assert [p.name for p in result.outputs] == ["session-01.MP4", "session-02.MP4"]
    for unit, output in zip(request.units, result.outputs, strict=True):
        assert video_duration(output) == pytest.approx(unit.planned_duration, abs=FRAME)
        assert "gpmd" in layout_of(output)

    # One progress bar across both units, never restarting at zero.
    percents = [p.percent for p in seen]
    assert percents == sorted(percents), percents
    assert percents[-1] <= 100.0


# --------------------------------------------------------------------------------------
# pathological paths, all the way through
# --------------------------------------------------------------------------------------


def test_a_render_survives_spaces_a_fullwidth_bar_and_an_emoji_in_every_path(
    media, kf, tmp_path
):
    """Source directory, output directory and output filename all pathological at once."""
    infos = probe_many([media.name_nested_dirs])
    out_dir = tmp_path / "SWS Sprints @ KIP ｜ 🚜"
    out_dir.mkdir()
    output = out_dir / "Final B ｜ 🥇 it's a lap.MP4"

    request = prepare(infos, str(output), index=kf)
    result = run(request, kf)

    assert result.outputs[0].linux == str(output)
    assert video_duration(result.outputs[0]) == pytest.approx(
        request.planned_duration, abs=FRAME
    )


# --------------------------------------------------------------------------------------
# the whole app path: scan -> propose -> project -> render
# --------------------------------------------------------------------------------------


def test_a_session_becomes_a_project_and_the_project_renders(media, session, kf, tmp_path):
    """The path the user actually walks: scan the library, take the proposal, draw a cut,
    save it, reopen it, render it."""
    project = Project.for_session(session, str(tmp_path))
    project.add_cut("00:00:02.500", "00:00:05.000", label="pit lane")
    project.save()

    reopened = Project.load(project.path)
    reopened.require_intact()
    assert reopened.check().ok

    infos = probe_many([m.path for m in reopened])
    request = prepare(
        infos, reopened.output, keeps=reopened.kept_segments(), index=kf
    )

    # The cut the user drew was stored unsnapped; the render snapped it and said so.
    assert request.plan.snaps, "a 2.5 s cut boundary is not on the 1.001 s grid"
    for snap in request.plan.snaps:
        assert snap.kind in ("keyframe", "frame")
    assert any(n.code == "snap" for n in request.plan.notes)

    result = run(request, kf)
    output = result.outputs[0]

    assert output.linux == reopened.output.linux
    assert video_duration(output) == pytest.approx(request.planned_duration, abs=FRAME)
    assert "gpmd" in layout_of(output)

    # And the output is not something the next scan would pick up as a source.
    from o2k.discover import ClipName

    assert ClipName.parse(output.name) is None

    # The project file is unchanged by the render, and still reads back the same cut.
    again = Project.load(project.path)
    assert [(c.start, c.end, c.label) for c in again.cuts] == [(2.5, 5.0, "pit lane")]


def test_an_output_in_the_edits_folder_is_invisible_to_the_next_scan(media, kf, tmp_path):
    """The settled product decision, verified end to end: renders live under
    ``<library root>/edits/`` so discovery can never mistake one for an input."""
    library = tmp_path / "library"
    for chapter in media.chapters:
        target = library / "2025-11-04" / "HERO13 Black 2" / chapter.name
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(str(chapter), str(target))

    scan = LibrarySource(str(library)).scan()
    sessions = group(scan, probe_many(scan.paths))
    session = sessions[0]

    project = Project.for_session(session, str(library))
    project.save()  # creates <library>/edits/ -- see the xfail below
    infos = probe_many([m.path for m in project])
    result = run(prepare(infos, project.output, index=kf), kf)

    assert "/edits/" in result.outputs[0].linux

    rescan = LibrarySource(str(library)).scan()
    assert [f.filename for f in rescan] == [c.name for c in media.chapters]
    assert not any("edits" in f.path.linux.split("/") for f in rescan)
