"""Preflight: the last thing between the user and a corrupt 40 GB render.

Every check here exists because the corresponding failure is *silent* if it gets past
this point.  A mixed-codec copy produces a file that plays until it does not; an
unsnapped in-point hides its negative timeline inside an edit list and reads back
``+1.150667``; a kept span shorter than one telemetry sample produces a perfectly valid
MP4 with no telemetry at all and no error anywhere.

Tests assert on **the message the user sees**, not on internal structure: a block that
fires with an unhelpful explanation is barely better than no block.
"""

from __future__ import annotations

import os

import pytest

from o2k.keyframes import KeyframeIndex
from o2k.preflight import PreflightBlocked, free_space, preflight, required_bytes
from o2k.probe import probe_many
from o2k.render import RenderOptions, prepare
from o2k.timeline import build_plan, members_from_media

pytestmark = pytest.mark.requires_wsl

GIB = 1024**3


@pytest.fixture(scope="module")
def kf(ffprobe_bin):
    return KeyframeIndex(cache=None)


@pytest.fixture
def infos(media):
    return probe_many(media.chapters)


def blockers(report):
    return {c.code for c in report.blockers}


def detail(report, code):
    return next(c.detail for c in report.checks if c.code == code)


def clean(request, kf, **kwargs):
    """Preflight with a generous free-space answer, so only the check under test fires."""
    kwargs.setdefault("free_bytes", 500 * GIB)
    return preflight(request, index=kf, **kwargs)


# --------------------------------------------------------------------------------------
# the happy path
# --------------------------------------------------------------------------------------


def test_a_clean_three_chapter_merge_passes_everything(media, infos, kf, tmp_path):
    request = prepare(infos, str(tmp_path / "merged.MP4"), index=kf)
    report = clean(request, kf)

    assert report.ok, report.describe()
    assert report.blockers == ()
    assert "gpmd" in detail(report, "stream_map")
    assert "MP4 with telemetry" == detail(report, "container")
    report.require_ok()


def test_a_clean_trim_passes_and_reports_its_verified_inpoints(media, infos, kf, tmp_path):
    request = prepare(
        infos, str(tmp_path / "trimmed.MP4"), keeps=[(0.0, 3.0), (5.0, 10.010)], index=kf
    )
    report = clean(request, kf)

    assert report.ok, report.describe()
    assert "inpoint(s) verified against probed keyframes" in detail(
        report, "inpoints_are_keyframes"
    )


# --------------------------------------------------------------------------------------
# hard blocks
# --------------------------------------------------------------------------------------


def test_mixed_codecs_are_blocked_with_the_reason_named(media, kf, tmp_path):
    """Invariant #12: matching on geometry and codec alone would have permitted an unsafe
    stream copy.  The video extradata CRC32 is the test that catches it."""
    infos = probe_many([media.mismatch_base, media.mismatch_codec])
    request = prepare(infos, str(tmp_path / "out.MP4"), index=kf)

    report = clean(request, kf)

    assert "copy_signature" in blockers(report)
    text = detail(report, "copy_signature")
    assert "one stsd entry to describe all of them, and it cannot" in text
    assert "video codec: hevc vs h264" in text
    assert "codec.MP4" in text and "base.MP4" in text

    with pytest.raises(PreflightBlocked):
        report.require_ok()


def test_a_resolution_change_is_blocked_too(media, kf, tmp_path):
    infos = probe_many([media.mismatch_base, media.mismatch_resolution])
    report = clean(prepare(infos, str(tmp_path / "out.MP4"), index=kf), kf)

    assert "copy_signature" in blockers(report)
    assert "width: 640 vs 512" in detail(report, "copy_signature")


def test_insufficient_free_space_is_blocked_with_the_shortfall_in_gib(
    media, infos, kf, tmp_path
):
    request = prepare(infos, str(tmp_path / "merged.MP4"), index=kf)
    report = preflight(request, index=kf, free_bytes=1024)

    assert "free_space" in blockers(report)
    text = detail(report, "free_space")
    assert "GiB" in text
    assert "need" in text and "have" in text
    assert "headroom" in text


def test_the_space_requirement_carries_a_two_gib_floor():
    """A percentage alone is not enough headroom for a moov plus filesystem slack."""
    assert required_bytes(0) == 2 * GIB
    assert required_bytes(100 * GIB) == pytest.approx(102 * GIB + 2 * GIB, rel=1e-6)


def test_free_space_reads_the_volume_of_the_nearest_existing_parent(tmp_path):
    assert free_space(str(tmp_path / "does" / "not" / "exist" / "yet")) > 0


def test_an_existing_output_is_never_silently_overwritten(media, infos, kf, tmp_path):
    """``endurance.MP4`` and ``sprintcup.MP4`` in this library cannot be regenerated."""
    output = tmp_path / "endurance.MP4"
    output.write_bytes(b"irreplaceable")
    request = prepare(infos, str(output), index=kf)

    report = clean(request, kf)

    assert "output_collision" in blockers(report)
    assert "already exists: endurance.MP4" in detail(report, "output_collision")
    assert "explicit overwrite flag" in detail(report, "output_collision")


def test_overwriting_can_be_allowed_explicitly(media, infos, kf, tmp_path):
    output = tmp_path / "endurance.MP4"
    output.write_bytes(b"old")
    request = prepare(
        infos, str(output), options=RenderOptions(overwrite=True), index=kf
    )
    report = clean(request, kf)

    assert "output_collision" not in blockers(report)
    assert "overwrite explicitly allowed" in detail(report, "output_collision")


def test_a_gopro_grammar_output_name_is_blocked(media, infos, kf, tmp_path):
    """The next scan would discover the render as a source file -- and it would sort into
    the middle of the very session it was made from."""
    request = prepare(infos, str(tmp_path / "GX010001.MP4"), index=kf)

    report = clean(request, kf)

    assert "output_name" in blockers(report)
    assert "matches the GoPro grammar" in detail(report, "output_name")
    assert "would discover the render as a source file" in detail(report, "output_name")


def test_a_missing_chapter_is_blocked_before_anything_is_written(media, kf, tmp_path):
    """Concatenating chapter 01 to chapter 03 writes an unmarked jump into the middle of
    a stint, and the result looks entirely valid."""
    day = media.missing_chapter_day
    infos = probe_many([day / "GX010300.MP4", day / "GX030300.MP4"])
    request = prepare(infos, str(tmp_path / "out.MP4"), index=kf)

    report = clean(request, kf)

    assert "chapter_contiguity" in blockers(report)
    assert "clip 0300: chapter(s) [2] missing from [1, 3]" in detail(
        report, "chapter_contiguity"
    )


def test_members_out_of_chapter_order_are_blocked(media, kf, tmp_path):
    infos = probe_many([media.chapters[1], media.chapters[0], media.chapters[2]])
    report = clean(prepare(infos, str(tmp_path / "out.MP4"), index=kf), kf)

    assert "chapter_contiguity" in blockers(report)
    assert "not in (clip, chapter) order" in detail(report, "chapter_contiguity")


def test_a_source_that_changed_since_the_probe_is_blocked(media, kf, tmp_path):
    """The offsets, the cut positions and the snapped in-points are all derived from what
    was probed; a source that moved underneath them invalidates every one."""
    linked = tmp_path / "GX010200.MP4"
    os.link(str(media.chapters[0]), str(linked))
    infos = probe_many([linked])
    request = prepare(infos, str(tmp_path / "out" / "merged.MP4"), index=kf)
    os.makedirs(str(tmp_path / "out"), exist_ok=True)

    with open(linked, "ab") as fh:
        fh.write(b"\0" * 4096)

    report = clean(request, kf)

    assert "members_unchanged" in blockers(report)
    assert "GX010200.MP4" in detail(report, "members_unchanged")
    assert "bytes" in detail(report, "members_unchanged")


def test_a_missing_source_is_blocked(media, kf, tmp_path):
    linked = tmp_path / "GX010200.MP4"
    os.link(str(media.chapters[0]), str(linked))
    infos = probe_many([linked])
    request = prepare(infos, str(tmp_path / "out" / "merged.MP4"), index=kf)
    os.makedirs(str(tmp_path / "out"), exist_ok=True)
    linked.unlink()

    report = clean(request, kf)

    assert "members_present" in blockers(report)
    assert "missing: GX010200.MP4" in detail(report, "members_present")


def test_a_missing_output_directory_is_created_or_explained(media, infos, kf, tmp_path):
    """``<library root>/edits/`` is the settled default output location, and on a fresh
    library it does not exist until something makes it.  A render straight from a scan --
    no project file saved first -- is blocked here, and the reason given does not say
    why."""
    request = prepare(infos, str(tmp_path / "edits" / "merged.MP4"), index=kf)

    report = clean(request, kf)

    if "output_writable" in blockers(report):
        assert "does not exist" in detail(report, "output_writable")
    else:
        assert report.ok, report.describe()


# --------------------------------------------------------------------------------------
# invariant #16: an unsnapped in-point cannot be caught by probing the output
# --------------------------------------------------------------------------------------


def test_an_inpoint_that_was_computed_rather_than_probed_is_blocked(
    media, infos, kf, tmp_path
):
    """The real defence against a negative-timestamp leak.

    Checking the written file's ``start_time`` is only a backstop: the mp4 muxer hides
    the negative demuxer timeline inside an edit list and reports an innocent-looking
    ``+1.150667``.  So the block has to happen here, on the *provenance* of the number.
    """
    # build_plan with no snapper frame-aligns and marks the result kind="frame".
    plan = build_plan(members_from_media(infos), [(1.0, 8.0)])
    request = prepare(infos, str(tmp_path / "out.MP4"), plan=plan, index=kf)

    assert plan.segments[0].in_snap.kind == "frame"

    report = clean(request, kf)

    assert "inpoints_are_keyframes" in blockers(report)
    text = detail(report, "inpoints_are_keyframes")
    assert "was not resolved from a keyframe probe" in text
    assert "kind=frame" in text
    assert "negative timestamp" in text


# --------------------------------------------------------------------------------------
# invariant #17: trimming can silently delete the telemetry track entirely
# --------------------------------------------------------------------------------------


def test_an_output_shorter_than_one_telemetry_sample_is_blocked(media, infos, kf, tmp_path):
    """A kept span shorter than ~1.001 s contributes no gpmd packets at all, and the mp4
    muxer then omits the track entirely: a valid-looking file with no telemetry and no
    error anywhere.  Reproduced on a 0.6 s render."""
    request = prepare(infos, str(tmp_path / "out.MP4"), keeps=[(0.0, 0.9)], index=kf)
    assert request.planned_duration < 1.001

    report = clean(request, kf)

    assert "telemetry_span" in blockers(report)
    text = detail(report, "telemetry_span")
    assert "shorter than one telemetry sample" in text
    assert "gpmd track would come out empty" in text
    assert "muxer would drop it entirely" in text


def test_split_output_blocks_when_any_single_unit_is_telemetry_starved(
    media, infos, kf, tmp_path
):
    """The whole render is long enough; one of its pieces is not.  Checking only the
    total would ship a file with no telemetry."""
    request = prepare(
        infos,
        str(tmp_path / "out.MP4"),
        keeps=[(0.0, 5.0), (6.0, 6.5)],
        options=RenderOptions(split_output=True),
        index=kf,
    )
    assert request.planned_duration > 1.001

    report = clean(request, kf)

    assert "telemetry_span" in blockers(report)
    assert "out-02.MP4" in detail(report, "telemetry_span")


def test_a_short_trimmed_segment_warns_without_blocking(media, infos, kf, tmp_path):
    """Every trimmed tail loses up to a second of telemetry.  Usually irrelevant, always
    worth saying."""
    request = prepare(infos, str(tmp_path / "out.MP4"), keeps=[(0.0, 2.0)], index=kf)
    report = clean(request, kf)

    assert report.ok, report.describe()
    warnings = {c.code for c in report.warnings}
    assert "telemetry_granularity" in warnings
    assert "an outpoint that cuts through a sample drops it" in detail(
        report, "telemetry_granularity"
    )


def test_the_telemetry_checks_are_skipped_when_no_telemetry_is_mapped(media, kf, tmp_path):
    # A bare video+audio clip: nothing to lose, so a 0.5 s output is not a block.
    infos = probe_many([media.name_spaces])
    request = prepare(infos, str(tmp_path / "out.MP4"), keeps=[(0.0, 0.5)], index=kf)
    report = clean(request, kf)

    assert "telemetry_span" not in {c.code for c in report.checks}
    assert "(no telemetry)" in detail(report, "container")


# --------------------------------------------------------------------------------------
# surfaced, never re-derived
# --------------------------------------------------------------------------------------


def test_map_issues_are_surfaced_verbatim(media, kf, tmp_path):
    """``plan_stream_map``'s findings are already worded for a human; re-deriving them
    here is how the two would drift apart."""
    infos = probe_many([media.name_nested_dirs])
    report = clean(prepare(infos, str(tmp_path / "out.MP4"), index=kf), kf)

    codes = {c.code for c in report.checks}
    assert "stream_map" in codes


def test_clip_problems_from_grouping_become_blocks_and_warnings(media, infos, kf, tmp_path):
    from o2k.grouping import Problem

    request = prepare(infos, str(tmp_path / "out.MP4"), index=kf)
    problems = [
        Problem(code="missing_chapter", severity="error", message="clip 0300: chapter 02 gone"),
        Problem(code="gpmd_missing", severity="warning", message="telemetry dropped"),
    ]
    report = clean(request, kf, clip_problems=problems)

    assert "clip_missing_chapter" in blockers(report)
    assert detail(report, "clip_missing_chapter") == "clip 0300: chapter 02 gone"
    assert "clip_gpmd_missing" in {c.code for c in report.warnings}


def test_plan_warnings_become_preflight_warnings(media, infos, kf, tmp_path):
    """A dropped member or an elided region must reach the user through preflight too --
    an output two-thirds the expected length with no explanation is indistinguishable
    from a bug."""
    request = prepare(
        infos, str(tmp_path / "out.MP4"), keeps=[(0.0, 3.0), (3.001, 3.002), (5.0, 10.010)],
        index=kf,
    )
    report = clean(request, kf)

    warnings = {c.code for c in report.warnings}
    assert any(w.startswith("plan_") for w in warnings), warnings


# --------------------------------------------------------------------------------------
# the report itself
# --------------------------------------------------------------------------------------


def test_the_summary_counts_blockers_and_warnings(media, infos, kf, tmp_path):
    request = prepare(infos, str(tmp_path / "GX010001.MP4"), index=kf)
    report = preflight(request, index=kf, free_bytes=0)

    summary = report.summary()
    assert "blocker" in summary.lower() or "block" in summary.lower()
    assert not report.ok
    assert len(report.blockers) >= 2


def test_require_ok_raises_carrying_the_whole_report(media, infos, kf, tmp_path):
    request = prepare(infos, str(tmp_path / "GX010001.MP4"), index=kf)
    report = clean(request, kf)

    with pytest.raises(PreflightBlocked) as exc:
        report.require_ok()
    assert exc.value.report is report
