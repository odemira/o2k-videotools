"""Timeline algebra: kept regions -> concat segments.

This is the part of the codebase where a sign error silently truncates a stint and the
output still plays.  Every test here is about a *shape* the user can produce with two
drags of a mouse, and the assertions are on what ends up in the concat script and in the
notes the UI shows -- not on internal bookkeeping.

Members are three chapters of 4.004 s each (240 frames at 60000/1001), laid end to end:

    m0 [ 0.000 -  4.004 )   m1 [ 4.004 -  8.008 )   m2 [ 8.008 - 12.012 )

Keyframes sit on the measured ``n * 1.001 s`` grid.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from support import FRAME, GRID, grid_snapper, media_info, members

from o2k.timeline import TimelineError, build_plan, members_from_media

CHAPTER = 4.004
TOTAL = 3 * CHAPTER


@pytest.fixture
def three():
    return members(CHAPTER, CHAPTER, CHAPTER)


@pytest.fixture
def snap():
    return grid_snapper()


def spans(plan):
    """``[(name, inpoint, outpoint), ...]`` -- exactly what the concat script will say.

    Rounded to the microsecond, which is the precision ``concat.py`` actually writes.
    """
    return [
        (
            s.name,
            None if s.inpoint is None else round(s.inpoint, 6),
            None if s.outpoint is None else round(s.outpoint, 6),
        )
        for s in plan.segments
    ]


def codes(plan):
    return [n.code for n in plan.notes]


# --------------------------------------------------------------------------------------
# no cuts at all
# --------------------------------------------------------------------------------------


def test_whole_timeline_emits_bare_file_entries(three, snap):
    """A pure merge must not carry a single directive.

    ``inpoint 0`` is a pointless seek and an ``outpoint`` at exactly the file duration
    risks dropping the last frame to a container/video-track rounding difference.
    """
    plan = build_plan(three, None, snap_up=snap)

    assert spans(plan) == [
        ("GX010200.MP4", None, None),
        ("GX020200.MP4", None, None),
        ("GX030200.MP4", None, None),
    ]
    assert all(s.whole_file for s in plan.segments)
    assert plan.planned_duration == pytest.approx(TOTAL)
    assert plan.timeline_duration == pytest.approx(TOTAL)
    assert plan.notes == ()


# --------------------------------------------------------------------------------------
# the four shapes
# --------------------------------------------------------------------------------------


def test_cut_interior_to_one_member_emits_that_file_twice(three, snap):
    """The signature case: one file, listed twice, outpoint first then inpoint.

    Anything else here means the middle of a stint is silently kept or silently lost.
    """
    plan = build_plan(three, [(0.0, 5.0), (6.0, TOTAL)], snap_up=snap)

    assert spans(plan) == [
        ("GX010200.MP4", None, None),
        ("GX020200.MP4", None, 1.001),  # tail of the first kept region
        ("GX020200.MP4", 2.002, None),  # head of the second
        ("GX030200.MP4", None, None),
    ]

    listed = [s.name for s in plan.segments]
    assert listed.count("GX020200.MP4") == 2
    assert len(plan.files_used) == 3, "three distinct files, one of them listed twice"

    # The two entries for the same file must not overlap, or a second of footage is
    # duplicated in the output.
    first, second = [s for s in plan.segments if s.name == "GX020200.MP4"]
    assert first.end <= second.start

    # 12.012 total minus the realised 1.001 s cut.
    assert plan.planned_duration == pytest.approx(TOTAL - GRID, abs=FRAME)


def test_cut_spanning_a_member_boundary_trims_both_sides(three, snap):
    """A cut across a seam leaves a partial tail on one file and a partial head on the
    next; neither file is dropped and neither is kept whole."""
    plan = build_plan(three, [(0.0, 3.0), (5.0, TOTAL)], snap_up=snap)

    assert spans(plan) == [
        ("GX010200.MP4", None, 3.003),
        ("GX020200.MP4", 1.001, None),
        ("GX030200.MP4", None, None),
    ]
    assert plan.dropped_members == ()


def test_cut_swallowing_a_member_drops_it_with_a_note(three, snap):
    """The user must be told a whole file left the render -- an output two thirds the
    expected length with no explanation is indistinguishable from a bug."""
    plan = build_plan(three, [(0.0, CHAPTER), (2 * CHAPTER, TOTAL)], snap_up=snap)

    assert spans(plan) == [
        ("GX010200.MP4", None, None),
        ("GX030200.MP4", None, None),
    ]
    assert [m.name for m in plan.dropped_members] == ["GX020200.MP4"]

    dropped = [n for n in plan.notes if n.code == "member_dropped"]
    assert len(dropped) == 1
    assert "GX020200.MP4" in dropped[0].message
    assert "will not appear in the output" in dropped[0].message


def test_kept_region_shorter_than_a_frame_is_elided_and_reported(three, snap):
    """A keep that survives snapping as less than one frame produces nothing.

    Local 1.000 -> 1.005 in m1: the in-point snaps up to 1.001 and the out-point
    frame-aligns back onto 1.001, so the span collapses.  It must vanish loudly.
    """
    keeps = [(0.0, CHAPTER), (CHAPTER + 1.000, CHAPTER + 1.005), (2 * CHAPTER, TOTAL)]
    plan = build_plan(three, keeps, snap_up=snap)

    assert spans(plan) == [
        ("GX010200.MP4", None, None),
        ("GX030200.MP4", None, None),
    ]
    assert "segment_elided" in codes(plan)
    assert "region_elided" in codes(plan)

    elided = next(n for n in plan.notes if n.code == "region_elided")
    assert elided.severity == "warning"
    assert "dropped" in elided.message

    # The elided region is still listed, so the UI can show which drag produced nothing.
    assert len(plan.regions) == 3
    assert [r.elided for r in plan.regions] == [False, True, False]
    assert plan.kept_regions == tuple(r for r in plan.regions if not r.elided)


# --------------------------------------------------------------------------------------
# overlapping keeps
# --------------------------------------------------------------------------------------


def test_overlapping_keeps_are_coalesced_so_footage_never_appears_twice(three, snap):
    """Two overlapping keeps are one region, not two.

    Emitting both would put the overlap in the output twice -- a stutter in the middle of
    a stint that no duration check would catch, because the file *is* longer.
    """
    plan = build_plan(three, [(0.0, 6.0), (5.0, 9.0)], snap_up=snap)

    assert len(plan.regions) == 1
    assert plan.regions[0].requested_start == pytest.approx(0.0)
    assert plan.regions[0].requested_end == pytest.approx(9.0)
    assert plan.planned_duration == pytest.approx(9.0, abs=FRAME)

    # No file is listed twice, and no two segments of one file overlap.
    listed = [s.name for s in plan.segments]
    assert len(listed) == len(set(listed))


def test_adjacent_keeps_touching_at_a_point_are_coalesced(three, snap):
    plan = build_plan(three, [(0.0, 5.0), (5.0, 9.0)], snap_up=snap)
    assert len(plan.regions) == 1
    assert plan.segments[1].inpoint is None, "no cut survives between touching keeps"


def test_unordered_keeps_are_sorted_before_planning(three, snap):
    forwards = build_plan(three, [(0.0, 3.0), (6.0, 9.0)], snap_up=snap)
    backwards = build_plan(three, [(6.0, 9.0), (0.0, 3.0)], snap_up=snap)
    assert spans(forwards) == spans(backwards)


def test_a_reversed_keep_is_normalised_rather_than_dropped(three, snap):
    """``(6.0, 3.0)`` is a backwards drag, not an empty region."""
    plan = build_plan(three, [(6.0, 3.0)], snap_up=snap)
    assert plan.planned_duration == pytest.approx(3.0, abs=FRAME)


# --------------------------------------------------------------------------------------
# snapping
# --------------------------------------------------------------------------------------


def test_inpoints_snap_up_never_down(three, snap):
    """Invariant #3: an in-point below a keyframe seeks backward and the output starts at
    a negative pts.  Snapping *up* also overshoots into the action rather than back into
    the dead time the user is deleting."""
    keeps = [(0.0, 1.0), (CHAPTER + 0.100, TOTAL)]
    plan = build_plan(three, keeps, snap_up=snap)

    inpoints = [s for s in plan.segments if s.inpoint is not None]
    assert inpoints, "the fixture must actually produce an in-point"
    for segment in inpoints:
        assert segment.in_snap is not None
        assert segment.in_snap.kind == "keyframe"
        assert segment.in_snap.delta >= 0, "snapped backwards -- negative timestamps"
        assert segment.inpoint == pytest.approx(segment.in_snap.resolved)
        n = segment.inpoint / GRID
        assert n == pytest.approx(round(n), abs=1e-6), "in-point is off the probed grid"


def test_outpoints_are_frame_aligned_from_the_inpoint(three, snap):
    """``outpoint - inpoint`` must be a whole number of frames, or segment lengths stop
    summing to the planned duration.  No keyframe snapping: ``has_b_frames == 0``."""
    keeps = [(CHAPTER + 0.500, CHAPTER + 2.345)]
    plan = build_plan(three, keeps, snap_up=snap)

    segment = plan.segments[0]
    assert segment.inpoint is not None and segment.outpoint is not None
    assert segment.out_snap is not None and segment.out_snap.kind == "frame"
    frames = (segment.outpoint - segment.inpoint) / FRAME
    assert frames == pytest.approx(round(frames), abs=1e-6)
    assert segment.frames == round(frames)


def test_every_applied_snap_is_reported_with_its_delta(three, snap):
    """Nothing is adjusted silently.  Each moved boundary becomes a line the UI shows."""
    keeps = [(0.0, 2.5), (CHAPTER + 0.400, TOTAL)]
    plan = build_plan(three, keeps, snap_up=snap)

    assert plan.snaps, "the fixture must produce at least one moved snap"
    snap_notes = [n for n in plan.notes if n.code == "snap"]
    assert len(snap_notes) == len(plan.snaps)

    for moved, note in zip(plan.snaps, snap_notes, strict=True):
        assert note.message == moved.describe()
        assert f"{moved.delta:+.3f}s" in note.message
        assert moved.file in note.message
        assert f"{moved.requested:.3f}" in note.message
        assert f"{moved.resolved:.3f}" in note.message


def test_a_boundary_already_on_a_keyframe_is_not_reported_as_moved(three, snap):
    plan = build_plan(three, [(CHAPTER + GRID, TOTAL)], snap_up=snap)
    assert plan.segments[0].inpoint == pytest.approx(GRID)
    assert plan.snaps == (), "an exact keyframe is not an adjustment"
    assert [n.code for n in plan.notes] == ["member_dropped"]


def test_no_keyframe_left_in_the_file_elides_rather_than_guessing(three):
    """``snap_up`` returning ``None`` means "there is genuinely none".

    Inventing a position here is what writes negative timestamps into a 40 GB render, so
    the segment is dropped and the user is told which footage was lost.
    """
    only_early = grid_snapper(keyframes={"GX020200.MP4": [0.0, 1.001]})
    plan = build_plan(three, [(CHAPTER + 3.000, TOTAL)], snap_up=only_early)

    assert [s.name for s in plan.segments] == ["GX030200.MP4"]
    warned = [n for n in plan.notes if n.code == "no_keyframe"]
    assert len(warned) == 1
    assert warned[0].severity == "warning"
    assert "no keyframe at or after 3.000s" in warned[0].message
    assert "GX020200.MP4" in warned[0].message


# --------------------------------------------------------------------------------------
# planned duration
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "keeps",
    [
        None,
        [(0.0, 5.0), (6.0, TOTAL)],
        [(0.0, 3.0), (5.0, TOTAL)],
        [(0.0, CHAPTER), (2 * CHAPTER, TOTAL)],
        [(1.5, 10.5)],
        [(0.0, 6.0), (5.0, 9.0)],
        [(0.5, 3.5), (5.5, 11.5)],
    ],
)
def test_planned_duration_is_the_request_minus_exactly_the_reported_snaps(three, snap, keeps):
    """The number the UI promises before a 40-minute render starts.

    The whole difference between what the user asked for and what will be written must be
    accounted for by adjustments the user was *told* about: the in-point snap deltas,
    plus at most one frame of out-point alignment per trimmed segment.  Any residue
    beyond that is footage silently appearing or disappearing.
    """
    plan = build_plan(three, keeps, snap_up=snap)

    requested = sum(r.requested_duration for r in plan.regions)
    reported = sum(s.in_snap.delta for s in plan.segments if s.in_snap is not None)
    trimmed = sum(1 for s in plan.segments if s.outpoint is not None)

    assert plan.planned_duration == pytest.approx(
        requested - reported, abs=FRAME * max(1, trimmed)
    )
    assert plan.planned_duration == pytest.approx(
        sum(s.duration for s in plan.segments), abs=1e-9
    )


@pytest.mark.parametrize(
    ("keeps", "expected"),
    [
        (None, TOTAL),
        ([(0.0, 5.0), (6.0, TOTAL)], TOTAL - GRID),
        ([(0.0, 3.0), (5.0, TOTAL)], TOTAL - 2 * GRID),
        ([(0.0, CHAPTER), (2 * CHAPTER, TOTAL)], TOTAL - CHAPTER),
    ],
)
def test_planned_duration_is_exact_when_every_boundary_lands_on_the_grid(
    three, snap, keeps, expected
):
    """With cuts that snap onto the 1.001 s grid the arithmetic is exact, not approximate."""
    plan = build_plan(three, keeps, snap_up=snap)
    assert plan.planned_duration == pytest.approx(expected, abs=1e-9)


def test_segment_durations_sum_to_the_plan_and_stay_inside_their_files(three, snap):
    plan = build_plan(three, [(0.5, 3.5), (5.5, 11.5)], snap_up=snap)
    for segment in plan.segments:
        assert 0.0 <= segment.start < segment.end <= segment.member.duration + 1e-9
        assert segment.duration >= segment.member.frame_duration
    assert plan.planned_duration == pytest.approx(sum(s.duration for s in plan.segments))


def test_planned_bytes_is_proportional_and_labelled_an_estimate(three, snap):
    plan = build_plan(three, [(0.0, 6.006)], snap_up=snap)
    # Half the timeline of three equal 1 MB files.
    assert plan.planned_bytes == pytest.approx(1_500_000, rel=0.01)


# --------------------------------------------------------------------------------------
# clamping and refusals
# --------------------------------------------------------------------------------------


def test_keeps_past_the_end_of_the_timeline_are_clamped_with_a_note(three, snap):
    plan = build_plan(three, [(-5.0, 100.0)], snap_up=snap)
    assert plan.planned_duration == pytest.approx(TOTAL)
    clamped = [n for n in plan.notes if n.code == "region_clamped"]
    assert len(clamped) == 1
    assert "clamped to the timeline" in clamped[0].message


def test_a_keep_ending_exactly_at_the_timeline_end_is_not_called_a_clamp(three, snap):
    """A float ulp is not something to put a warning on every full-length render for."""
    plan = build_plan(three, [(0.0, TOTAL)], snap_up=snap)
    assert [n.code for n in plan.notes if n.code == "region_clamped"] == []


def test_cutting_everything_refuses_rather_than_writing_an_empty_file(three, snap):
    with pytest.raises(TimelineError) as exc:
        build_plan(three, [(5.0, 5.0)], snap_up=snap)
    assert "cuts remove the entire session" in str(exc.value)
    assert "Nothing would be rendered" in str(exc.value)


def test_an_empty_session_refuses():
    with pytest.raises(TimelineError, match="empty session"):
        build_plan([], None)


# --------------------------------------------------------------------------------------
# members_from_media
# --------------------------------------------------------------------------------------


def test_members_from_media_lays_files_end_to_end_in_the_order_given():
    infos = [
        media_info("GX030200.MP4", duration=2.002),
        media_info("GX010200.MP4", duration=4.004),
    ]
    laid = members_from_media(infos)

    # Order is the caller's -- grouping.py orders by (date, camera, clip, chapter) and
    # never by creation_time, which is identical across distinct HERO8 clips.
    assert [m.name for m in laid] == ["GX030200.MP4", "GX010200.MP4"]
    assert [m.offset for m in laid] == pytest.approx([0.0, 2.002])
    assert laid[-1].end == pytest.approx(6.006)
    assert laid[0].frame_duration == pytest.approx(FRAME)
    assert laid[0].frames == 120


def test_members_from_media_prefers_the_video_stream_duration():
    """The container duration is skewed by AAC priming; the video track is exact and is
    what the concat demuxer advances its timeline by."""
    info = media_info("GX010200.MP4", duration=4.004)
    skewed = replace(info, duration=4.062)  # container says longer than the video track
    assert skewed.video is not None and skewed.video.duration == pytest.approx(4.004)

    laid = members_from_media([skewed])
    assert laid[0].duration == pytest.approx(4.004)


def test_members_from_media_refuses_a_file_with_no_usable_duration():
    info = media_info("GX010200.MP4", duration=0.0)
    with pytest.raises(TimelineError, match="no usable duration"):
        members_from_media([info])
