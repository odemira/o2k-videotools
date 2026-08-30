"""Probing, copy signatures, and the group-aware stream map.

The map is where a silent corruption lives.  The concat demuxer builds its stream list
from the **first** file and maps every later file **by index**, so a ``-map 0:3`` taken
from chapter 1 of clip 0494 splices chapter 1's ``gpmd`` together with chapters 2-3's
``fdsc`` into a single output track that claims to be telemetry.  Invariant #11.

The policy tests run on synthetic :class:`~o2k.probe.MediaInfo` values shaped like the
real files that broke -- clips 0494/0500 (final chapter lost ``gpmd``) and GX010373/374
(no audio at all).  The last section probes the fixtures for real.
"""

from __future__ import annotations

from fractions import Fraction

import pytest
from support import (
    BROKEN_CHAPTER_LAYOUT,
    HERO8_LAYOUT,
    HERO13_LAYOUT,
    NO_AUDIO_LAYOUT,
    media_info,
)

from o2k.probe import (
    CopySignature,
    StreamMapError,
    parse_probe_json,
    plan_stream_map,
    probe,
    probe_many,
)

# --------------------------------------------------------------------------------------
# the happy path
# --------------------------------------------------------------------------------------


def test_gpmd_is_mapped_when_every_member_agrees_on_its_index():
    members = [media_info(f"GX0{n}0200.MP4") for n in (1, 2, 3)]
    plan = plan_stream_map(members)

    assert plan.map_args == ("-map", "0:0", "-map", "0:1", "-map", "0:3")
    assert (plan.video_index, plan.audio_index, plan.gpmd_index) == (0, 1, 3)
    assert plan.has_gpmd and not plan.gpmd_dropped
    assert plan.warnings == ()
    assert plan.as_list() == list(plan.map_args)


def test_the_unmuxable_tmcd_track_is_never_mapped():
    """Invariant #1: ``tmcd`` cannot be muxed (``codec none``), and invariant #4: it
    carries a -3.34 s packet that ``-avoid_negative_ts make_zero`` would use to shift the
    entire output.  The mov muxer regenerates its own."""
    plan = plan_stream_map([media_info("GX010200.MP4")])
    assert "0:2" not in plan.map_args
    assert plan.map_args.count("-map") == 3


def test_shorthand_stream_selectors_are_never_used():
    """``0:a`` silently maps nothing when a stream type is absent -- the real case on
    GX010373/374, which have no audio track at all."""
    plan = plan_stream_map([media_info("GX010200.MP4")])
    assert all(":a" not in a and ":v" not in a for a in plan.map_args)


# --------------------------------------------------------------------------------------
# telemetry: unanimous or dropped group-wide
# --------------------------------------------------------------------------------------


def test_one_chapter_without_gpmd_drops_telemetry_for_the_whole_group():
    """Clip 0494: chapter 01 has gpmd at index 3, chapters 02-03 have fdsc there."""
    members = [
        media_info("GH010494.MP4", layout=HERO8_LAYOUT, codec="h264"),
        media_info("GH020494.MP4", layout=BROKEN_CHAPTER_LAYOUT, codec="h264"),
        media_info("GH030494.MP4", layout=BROKEN_CHAPTER_LAYOUT, codec="h264"),
    ]
    plan = plan_stream_map(members)

    assert plan.gpmd_index is None
    assert plan.gpmd_dropped
    assert plan.map_args == ("-map", "0:0", "-map", "0:1")

    issue = plan.issue("gpmd_missing")
    assert issue is not None and issue.severity == "warning"
    assert "GH020494.MP4" in issue.message and "GH030494.MP4" in issue.message
    assert issue.members == ("GH020494.MP4", "GH030494.MP4")
    assert "2 of 3 members" in issue.message
    assert "maps later files by index" in issue.message


def test_gpmd_at_different_indices_drops_telemetry_and_names_the_indices():
    members = [
        media_info("GX010373.MP4", layout=NO_AUDIO_LAYOUT),  # gpmd at 2
        media_info("GX010374.MP4", layout=NO_AUDIO_LAYOUT),
    ]
    mixed = [media_info("GX010200.MP4"), *members]  # gpmd at 3, then 2

    with pytest.raises(StreamMapError):
        # Different audio presence trips the earlier, harder refusal first.
        plan_stream_map(mixed)

    # Same audio presence, differing gpmd index: dropped, not raised.
    shifted = [
        media_info("GX010500.MP4", layout=("hvc1", "mp4a", "gpmd", "tmcd")),  # gpmd at 2
        media_info("GX020500.MP4", layout=HERO13_LAYOUT),  # gpmd at 3
    ]
    plan = plan_stream_map(shifted)

    assert plan.gpmd_index is None and plan.gpmd_dropped
    issue = plan.issue("gpmd_index_mismatch")
    assert issue is not None
    assert "GX010500.MP4@2" in issue.message and "GX020500.MP4@3" in issue.message


def test_a_group_with_no_gpmd_at_all_is_mapped_without_it():
    members = [media_info("GX010200.MP4", layout=("hvc1", "mp4a", "tmcd")) for _ in range(2)]
    plan = plan_stream_map(members)
    assert plan.map_args == ("-map", "0:0", "-map", "0:1")
    assert not plan.has_gpmd


# --------------------------------------------------------------------------------------
# audio
# --------------------------------------------------------------------------------------


def test_an_audio_less_group_is_mapped_with_gpmd_at_its_probed_index():
    """GX010373/374: layout ``('hvc1','tmcd','gpmd')``.  ``-map 0:3`` here would have
    written telemetry into what the muxer took to be an audio track."""
    members = [media_info(f"GX01037{n}.MP4", layout=NO_AUDIO_LAYOUT) for n in (3, 4)]
    plan = plan_stream_map(members)

    assert plan.audio_index is None
    assert plan.gpmd_index == 2
    assert plan.map_args == ("-map", "0:0", "-map", "0:2")

    issue = plan.issue("no_audio")
    assert issue is not None and issue.severity == "warning"
    assert "video + telemetry only" in issue.message


def test_mixed_audio_presence_raises_rather_than_guessing():
    members = [
        media_info("GX010200.MP4", layout=HERO13_LAYOUT),
        media_info("GX020200.MP4", layout=NO_AUDIO_LAYOUT),
    ]
    with pytest.raises(StreamMapError) as exc:
        plan_stream_map(members)

    assert "some members have an audio stream and some do not" in str(exc.value)
    assert "GX020200.MP4" in str(exc.value), "the message must name the offender"


def test_audio_not_at_index_one_raises():
    members = [media_info("GX010200.MP4", layout=("hvc1", "tmcd", "mp4a", "gpmd"))]
    with pytest.raises(StreamMapError, match="audio is not stream index 1"):
        plan_stream_map(members)


def test_video_not_at_index_zero_raises():
    members = [media_info("GX010200.MP4", layout=("tmcd", "hvc1", "mp4a", "gpmd"))]
    with pytest.raises(StreamMapError, match="video is not stream index 0"):
        plan_stream_map(members)


def test_an_empty_group_raises():
    with pytest.raises(StreamMapError, match="empty group"):
        plan_stream_map([])


# --------------------------------------------------------------------------------------
# layout reporting
# --------------------------------------------------------------------------------------


def test_a_layout_difference_that_does_not_break_the_map_is_still_reported():
    """HERO8 (5 streams) beside a 4-stream file: mappable, but the user should know."""
    members = [
        media_info("GH010414.MP4", layout=HERO8_LAYOUT, codec="h264"),
        media_info("GH020414.MP4", layout=HERO13_LAYOUT, codec="h264"),
    ]
    plan = plan_stream_map(members)

    assert plan.has_gpmd, "gpmd is at index 3 in both, so it is still safe to map"
    issue = plan.issue("layout_mismatch")
    assert issue is not None
    assert "avc1,mp4a,tmcd,gpmd,fdsc" in issue.message
    assert "hvc1,mp4a,tmcd,gpmd" in issue.message


# --------------------------------------------------------------------------------------
# copy signatures
# --------------------------------------------------------------------------------------


def test_copy_signature_is_a_method_not_a_property():
    """It is called in preflight and in grouping; getting this wrong compares a bound
    method against a signature and every file looks compatible."""
    info = media_info("GX010200.MP4")
    assert isinstance(info.copy_signature(), CopySignature)
    assert info.copy_signature() == CopySignature.from_media(info)


def test_identical_files_share_a_signature():
    a = media_info("GX010200.MP4")
    b = media_info("GX020200.MP4")
    assert a.copy_signature() == b.copy_signature()
    assert a.copy_signature().compatible_with(b.copy_signature())
    assert a.copy_signature().differences(b.copy_signature()) == ()


def test_extradata_is_the_discriminator_geometry_alone_is_not():
    """Invariant #12: 2025-06-03 holds 5312x2988 clips at 120 fps and at 60 fps that
    differ only in frame rate, profile and extradata.  Matching on geometry and codec
    would have permitted an unsafe stream copy."""
    a = media_info("GX010002.MP4", fps=Fraction(120000, 1001), profile="Main", extradata="0xfad8aee7")
    b = media_info("GX010003.MP4", fps=Fraction(60000, 1001), profile="Main 10", extradata="0x8485404e")

    assert a.copy_signature() != b.copy_signature()
    reasons = a.copy_signature().differences(b.copy_signature())
    assert any("extradata CRC32" in r for r in reasons)
    assert any("frame rate" in r for r in reasons)
    assert any("video profile" in r for r in reasons)


def test_differences_are_worded_for_a_human():
    a = media_info("a.MP4", width=5312, height=2988)
    b = media_info("b.MP4", width=3840, height=2160, extradata="0xbeef0000")
    reasons = a.copy_signature().differences(b.copy_signature())
    assert "width: 5312 vs 3840" in reasons
    assert "height: 2988 vs 2160" in reasons


# --------------------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------------------


def test_gpmd_is_found_by_tag_and_by_handler_never_by_index():
    from support import winpath

    document = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "codec_tag_string": "hvc1",
             "width": 100, "height": 100, "avg_frame_rate": "60000/1001",
             "r_frame_rate": "60000/1001", "time_base": "1/60000"},
            {"index": 1, "codec_type": "data", "codec_tag_string": "tmcd"},
            # No recognisable tag: only the handler identifies it.
            {"index": 2, "codec_type": "data", "codec_tag_string": "",
             "tags": {"handler_name": "GoPro MET"}},
        ],
        "format": {"duration": "4.004"},
    }
    info = parse_probe_json(document, winpath("x.MP4"))
    assert info.gpmd_index == 2
    assert info.tmcd_index == 1
    assert info.has_gpmd


def test_streams_are_ordered_by_index_because_the_demuxer_maps_by_index():
    from support import winpath

    document = {
        "streams": [
            {"index": 2, "codec_type": "data", "codec_tag_string": "gpmd"},
            {"index": 0, "codec_type": "video", "codec_name": "hevc",
             "codec_tag_string": "hvc1", "avg_frame_rate": "60000/1001",
             "r_frame_rate": "60000/1001", "time_base": "1/60000"},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "codec_tag_string": "mp4a"},
        ],
        "format": {},
    }
    info = parse_probe_json(document, winpath("x.MP4"))
    assert info.stream_layout == ("hvc1", "mp4a", "gpmd")
    assert info.video.index == 0 and info.audio.index == 1


# --------------------------------------------------------------------------------------
# the real fixtures
# --------------------------------------------------------------------------------------


def test_probing_a_fixture_reproduces_the_hero13_shape(media):
    info = probe(media.chapters[0])

    assert info.stream_layout == ("hvc1", "mp4a", "tmcd", "gpmd")
    assert (info.gpmd_index, info.tmcd_index) == (3, 2)
    assert info.video is not None and info.video.index == 0
    assert info.audio is not None and info.audio.index == 1
    assert info.video.has_b_frames == 0, "mid-GOP outpoint truncation depends on this"
    assert info.video.avg_frame_rate == Fraction(60000, 1001)
    assert info.is_hevc


def test_probing_a_fixture_reproduces_the_hero8_five_stream_shape(media):
    info = probe(media.hero8_pair[0])
    assert info.stream_layout == ("avc1", "mp4a", "tmcd", "gpmd", "fdsc")
    assert info.gpmd_index == 3
    assert not info.is_hevc


def test_the_three_real_chapters_plan_one_map_with_telemetry(media):
    infos = probe_many(media.chapters)
    plan = plan_stream_map(infos)

    assert plan.map_args == ("-map", "0:0", "-map", "0:1", "-map", "0:3")
    assert plan.has_gpmd and not plan.gpmd_dropped
    assert plan.warnings == ()


def test_real_chapters_of_one_clip_share_a_signature(media):
    infos = probe_many(media.chapters)
    assert len({i.copy_signature() for i in infos}) == 1


@pytest.mark.parametrize(
    ("attribute", "expected"),
    [
        ("mismatch_resolution", "width"),
        ("mismatch_codec", "video codec"),
        ("mismatch_framerate", "frame rate"),
        ("mismatch_streams5", "stream layout"),
    ],
)
def test_each_mismatch_fixture_is_refused_for_a_nameable_reason(media, attribute, expected):
    base = probe(media.mismatch_base)
    other = probe(getattr(media, attribute))

    assert base.copy_signature() != other.copy_signature()
    reasons = base.copy_signature().differences(other.copy_signature())
    assert any(expected in r for r in reasons), reasons
    # Whatever else differs, the decoder configuration always does.
    assert any("extradata CRC32" in r for r in reasons)
