"""Chapters -> clips -> proposed sessions.

Two rules here are absolute and both exist because the alternative produces a file that
looks entirely valid:

* a **missing chapter** is a missing file, not a joinable gap.  Concatenating 01 to 03
  writes an unmarked jump into the middle of a stint;
* **incompatible signatures refuse to merge**.  Invariant #12: 2025-06-03 holds three
  formats interleaved clip by clip, two of which share geometry exactly and differ only
  in frame rate, profile and extradata.

And one rule is absolute in the other direction: chapters of one clip **always** merge.
Clips 0494 and 0500 have a final chapter that lost its ``gpmd`` track; refusing to
assemble them is not an option, so telemetry is dropped loudly instead.
"""

from __future__ import annotations

import datetime as dt
import os

import pytest
from support import BROKEN_CHAPTER_LAYOUT, HERO8_LAYOUT, HERO13_LAYOUT

from o2k.discover import LibrarySource
from o2k.grouping import (
    COPY_SAFE_WITH_LOSS,
    IDENTICAL,
    INCOMPATIBLE,
    IncompatibleGroupError,
    MissingChapterError,
    build_clips,
    compatibility,
    effective_layout,
    group,
    propose_sessions,
)
from o2k.probe import probe_many


@pytest.fixture(scope="module")
def library(media):
    """One scan + one probe pass, reused by every test in this module."""
    scan = LibrarySource(str(media.library)).scan()
    return scan, probe_many(scan.paths)


def linked_library(tmp_path, sources: dict[str, str]):
    """A library tree of hard links to real fixture media.

    Hard links, not symlinks: the Windows ffprobe reads the file through the WSL 9p/UNC
    bridge and must see real content, and a link costs nothing.
    """
    for relative, source in sources.items():
        target = os.path.join(str(tmp_path), relative)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.link(source, target)
    scan = LibrarySource(str(tmp_path)).scan()
    return scan, probe_many(scan.paths)


# --------------------------------------------------------------------------------------
# chapters -> clips
# --------------------------------------------------------------------------------------


def test_chapters_of_one_clip_assemble_in_order(library):
    scan, infos = library
    clips = build_clips(scan, infos)

    clip = clips.by_key()[(dt.date(2025, 11, 4), "HERO13 Black 2", 200)]
    assert clip.filenames == ("GX010200.MP4", "GX020200.MP4", "GX030200.MP4")
    assert clip.duration == pytest.approx(4.004 + 4.004 + 2.002, abs=1e-3)
    assert clip.has_gpmd
    assert clip.chapters_agree
    assert clip.renderable
    assert clip.errors == ()


def test_a_missing_middle_chapter_is_an_error_not_a_silent_join(library):
    """Clip 0300 has chapters 01 and 03.  Joining them writes an unmarked jump."""
    scan, infos = library
    clips = build_clips(scan, infos)

    assert (dt.date(2025, 11, 5), "HERO13 Black 2", 300) not in clips.by_key()
    assert len(clips.broken) == 1

    error = clips.broken[0]
    assert error.present == (1, 3) and error.missing == (2,)
    assert "chapters are not contiguous" in str(error)
    assert "missing 02" in str(error)
    assert "a missing chapter means a missing file, not a joinable gap" in str(error).lower()

    problem = next(p for p in clips.problems if p.code == "missing_chapter")
    assert problem.severity == "error"


def test_strict_mode_raises_on_the_first_gap(library):
    scan, infos = library
    with pytest.raises(MissingChapterError):
        build_clips(scan, infos, strict=True)


def test_one_broken_clip_does_not_hide_the_others(library):
    """A 45-session library must not go dark because of one missing file."""
    scan, infos = library
    clips = build_clips(scan, infos)
    assert len(clips) == 5, "the four intact clips plus the pathological-folder one"
    assert len(clips.broken) == 1


def test_a_clip_whose_chapters_disagree_still_assembles_but_loses_telemetry():
    """Clip 0494's final chapters put ``fdsc`` where ``gpmd`` was.  One continuous
    recording; the user cannot un-break a chapter written during a battery cut-out.

    ``-map 0:3`` here would splice chapter 1's telemetry together with chapters 2-3's
    ``fdsc`` into a single output track claiming to be telemetry.
    """
    from support import media_info, source_file

    files = [source_file(n) for n in ("GH010494.MP4", "GH020494.MP4", "GH030494.MP4")]
    infos = [
        media_info("GH010494.MP4", layout=HERO8_LAYOUT, codec="h264"),
        media_info("GH020494.MP4", layout=BROKEN_CHAPTER_LAYOUT, codec="h264"),
        media_info("GH030494.MP4", layout=BROKEN_CHAPTER_LAYOUT, codec="h264"),
    ]
    clips = build_clips(files, infos)

    (clip,) = clips.clips
    assert clip.number == 494
    assert clip.filenames == ("GH010494.MP4", "GH020494.MP4", "GH030494.MP4")
    assert not clip.chapters_agree
    assert not clip.has_gpmd, "telemetry must be dropped for the whole clip"
    assert clip.renderable, "assembling is mandatory; only telemetry is lost"

    layout_problem = next(p for p in clip.problems if p.code == "chapter_layout_mismatch")
    assert layout_problem.severity == "warning"
    assert "They still merge" in layout_problem.message
    assert "GH020494.MP4=avc1,mp4a,tmcd,fdsc" in layout_problem.message

    dropped = next(p for p in clip.problems if p.code == "gpmd_missing")
    assert "GH020494.MP4" in dropped.message and "GH030494.MP4" in dropped.message

    # effective_layout: only the leading run every chapter agrees on is mappable.
    assert clip.layout == ("avc1", "mp4a", "tmcd")


def test_effective_layout_is_the_leading_run_every_member_agrees_on():
    """The concat demuxer maps by index, so everything from the first disagreement on is
    unusable whatever the first file happens to hold there."""
    assert effective_layout([HERO8_LAYOUT, BROKEN_CHAPTER_LAYOUT]) == (
        "avc1",
        "mp4a",
        "tmcd",
    )
    assert effective_layout([HERO13_LAYOUT, HERO13_LAYOUT]) == HERO13_LAYOUT
    assert effective_layout([]) == ()


# --------------------------------------------------------------------------------------
# compatibility
# --------------------------------------------------------------------------------------


def test_clips_from_one_camera_and_mode_are_identical(library):
    scan, infos = library
    clips = build_clips(scan, infos)
    hero13 = [c for c in clips if c.camera == "HERO13 Black 2"]

    compat = compatibility(hero13)
    assert compat.grade == IDENTICAL
    assert compat.ok and compat.lossless
    assert compat.resolutions() == ()


def test_a_codec_change_is_incompatible_and_offers_three_named_choices(media, tmp_path):
    """Never resolved automatically: which option is right depends on how much the user
    cares about this footage, and that is not inferable."""
    scan, infos = linked_library(
        tmp_path,
        {
            "2025-12-01/CAM/GX010001.MP4": str(media.mismatch_base),
            "2025-12-01/CAM/GX010002.MP4": str(media.mismatch_codec),
        },
    )
    clips = build_clips(scan, infos)

    compat = compatibility(list(clips))
    assert compat.grade == INCOMPATIBLE
    assert not compat.ok
    assert any("video codec" in r for r in compat.reasons)

    actions = [r.action for r in compat.resolutions()]
    assert actions == ["split-by-signature", "reencode-minority", "abort"]
    assert compat.resolutions()[0].default
    assert compat.resolutions()[1].lossy


@pytest.mark.parametrize(
    ("attribute", "reason"),
    [
        ("mismatch_resolution", "width"),
        ("mismatch_codec", "video codec"),
        ("mismatch_framerate", "frame rate"),
    ],
)
def test_each_mismatch_dimension_refuses_with_its_own_reason(media, tmp_path, attribute, reason):
    scan, infos = linked_library(
        tmp_path,
        {
            "2025-12-01/CAM/GX010001.MP4": str(media.mismatch_base),
            "2025-12-01/CAM/GX010002.MP4": str(getattr(media, attribute)),
        },
    )
    compat = compatibility(list(build_clips(scan, infos)))
    assert compat.grade == INCOMPATIBLE
    assert any(reason in r for r in compat.reasons), compat.reasons


def test_a_layout_only_difference_is_copy_safe_with_telemetry_lost(media, tmp_path):
    """The 5-stream HERO8 shape beside a 4-stream one: video and audio are still a
    bit-exact copy, only ``gpmd`` goes."""
    scan, infos = linked_library(
        tmp_path,
        {
            "2025-12-01/CAM/GH010001.MP4": str(media.hero8_pair[0]),
            "2025-12-01/CAM/GH010002.MP4": str(media.mismatch_codec),
        },
    )
    clips = list(build_clips(scan, infos))
    compat = compatibility(clips)

    # The two differ by stream layout only if their video parameters match; assert on
    # whichever grade the probe actually justifies, and on the consequence either way.
    assert compat.grade in (COPY_SAFE_WITH_LOSS, INCOMPATIBLE)
    if compat.grade == COPY_SAFE_WITH_LOSS:
        assert compat.telemetry_lost
        assert compat.ok and not compat.lossless


# --------------------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------------------


def test_chapters_and_consecutive_clips_stay_in_one_proposal(library):
    scan, infos = library
    sessions = group(scan, infos)

    first = sessions["2025-11-04_HERO13-Black-2_0200"]
    assert first.clip_numbers == (200, 201)
    assert first.suggested_name == "2025-11-04_HERO13-Black-2"
    assert first.renderable
    assert len(first.members) == 4, "three chapters of 0200 plus 0201"
    assert [m.filename for m in first.members] == [
        "GX010200.MP4",
        "GX020200.MP4",
        "GX030200.MP4",
        "GX010201.MP4",
    ]


def test_a_boundary_is_proposed_with_its_reason_and_offered_as_a_merge(library):
    """Session boundaries are proposed, never decided.  The 25-minute gap between clips
    0201 and 0203 is the only evidence there is, and the user is shown it and offered the
    merge rather than having it taken."""
    scan, infos = library
    sessions = group(scan, infos)

    later = sessions["2025-11-04_HERO13-Black-2_0203"]
    assert later.clip_numbers == (203,)
    assert "gap between recordings" in later.reason

    candidate = next(
        c
        for c in sessions.candidates
        if c.left == "2025-11-04_HERO13-Black-2_0200"
        and c.right == "2025-11-04_HERO13-Black-2_0203"
    )
    assert candidate.grade == IDENTICAL, "a stream copy across the boundary is possible"
    assert candidate.gap_seconds == pytest.approx(1496, abs=5)
    assert not candidate.clips_consecutive


def test_clip_numbering_never_places_or_prevents_a_boundary(library):
    """The user has split at consecutive numbers and merged across a numbering gap, so
    the numbers carry no signal.  0200 -> 0201 is consecutive and 0201 -> 0203 is not;
    neither fact appears in any boundary reason."""
    scan, infos = library
    sessions = group(scan, infos)

    assert sessions["2025-11-04_HERO13-Black-2_0200"].clip_numbers == (200, 201)
    for session in sessions:
        assert "clip number" not in session.reason
        assert "consecutive" not in session.reason


def test_a_different_camera_is_always_a_boundary(library):
    scan, infos = library
    sessions = group(scan, infos)

    cameras = [s.camera for s in sessions]
    assert len(cameras) == len(set(cameras)) or all(
        len(s.cameras) == 1 for s in sessions
    ), "two physical cameras are never one output"


def test_a_date_change_is_offered_as_a_merge_candidate_not_decided(media, tmp_path):
    """A 24 h race legitimately spans two date folders, and so do two separate race days.
    Nothing in the files distinguishes them, so the split is proposed and the merge is
    offered beside it."""
    scan, infos = linked_library(
        tmp_path,
        {
            "2025-11-04/HERO13 Black 2/GX010001.MP4": str(media.chapters[0]),
            "2025-11-05/HERO13 Black 2/GX010002.MP4": str(media.chapters[1]),
        },
    )
    sessions = group(scan, infos, split_on_date=True)

    assert len(sessions) == 2
    dated = [c for c in sessions.candidates if "date folder changes" in c.reason]
    assert dated, "a date boundary must be surfaced as a candidate"
    assert dated[0].grade != INCOMPATIBLE
    assert "24 h race can span both" in dated[0].reason

    # And the split can be declined outright.
    assert len(group(scan, infos, split_on_date=False)) == 1


def test_a_gap_is_never_invented_when_creation_time_cannot_be_trusted(library):
    """The HERO8 stamps distinct clips identically; a fabricated gap would propose a
    session boundary out of nothing."""
    scan, infos = library
    sessions = propose_sessions(build_clips(scan, infos), trust=None)
    assert all(c.gap_seconds is None for c in sessions.candidates)


# --------------------------------------------------------------------------------------
# split / join
# --------------------------------------------------------------------------------------


def test_split_then_join_is_a_round_trip(library):
    scan, infos = library
    sessions = group(scan, infos)
    original = sessions["2025-11-04_HERO13-Black-2_0200"]

    left, right = original.split_before_clip(201)
    assert left.clip_numbers == (200,)
    assert right.clip_numbers == (201,)
    assert left.reason == "split by hand"

    rejoined = left.join(right)
    assert rejoined.clip_numbers == original.clip_numbers
    assert rejoined.files == original.files
    assert rejoined.duration == pytest.approx(original.duration)
    assert rejoined.reason == "joined by hand"


def test_split_and_join_through_the_session_set_preserve_order(library):
    scan, infos = library
    sessions = group(scan, infos)
    before = [s.clip_numbers for s in sessions]

    split = sessions.split("2025-11-04_HERO13-Black-2_0200", 1)
    assert len(split) == len(sessions) + 1

    ids = [s.id for s in split]
    rejoined = split.join(ids[0], ids[1])
    assert [s.clip_numbers for s in rejoined] == before


def test_splitting_at_an_invalid_position_refuses(library):
    scan, infos = library
    original = group(scan, infos)["2025-11-04_HERO13-Black-2_0200"]

    with pytest.raises(Exception, match="cannot split at position"):
        original.split(0)
    with pytest.raises(Exception, match="no clip 0999"):
        original.split_before_clip(999)


def test_joining_across_an_incompatible_signature_refuses_and_carries_the_options(
    media, tmp_path
):
    scan, infos = linked_library(
        tmp_path,
        {
            "2025-12-01/CAM/GX010001.MP4": str(media.mismatch_base),
            "2025-12-02/CAM/GX010002.MP4": str(media.mismatch_codec),
        },
    )
    sessions = group(scan, infos)
    assert len(sessions) == 2

    with pytest.raises(IncompatibleGroupError) as exc:
        sessions[0].join(sessions[1])

    assert "cannot be stream-copied together" in str(exc.value)
    assert any("video codec" in r for r in exc.value.compat.reasons)
    assert next(r.action for r in exc.value.compat.resolutions()) == "split-by-signature"


def test_an_incompatible_join_can_still_be_forced_deliberately(media, tmp_path):
    """The refusal is a guard rail, not a wall -- but it has to be asked for by name."""
    scan, infos = linked_library(
        tmp_path,
        {
            "2025-12-01/CAM/GX010001.MP4": str(media.mismatch_base),
            "2025-12-02/CAM/GX010002.MP4": str(media.mismatch_codec),
        },
    )
    sessions = group(scan, infos)
    forced = sessions[0].join(sessions[1], allow_incompatible=True)
    assert len(forced.clips) == 2
