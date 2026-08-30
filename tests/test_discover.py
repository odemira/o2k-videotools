"""Discovery: what counts as a source file, and what emphatically does not.

The expensive mistake here is quiet.  ``2025-07-12/HERO13 Black 2/Proxies/GX010081.MP4``
is 406x720 h264 with no telemetry; its sibling one directory up is 3840x2160 hevc with
telemetry, same clip number, same duration.  A recursive scan yields both under the same
identity and may merge the proxy in place of the original -- a silently worthless render.

Three defences, tested here in order of reliability: enumerate at the exact expected
depth, exclude the folders by name, and **hard-fail on a duplicate
``(date, camera, clip, chapter)``**.

Discovery never opens a file, so most of these run against ``touch``-ed trees rather
than the media fixtures -- which is also what lets them cover shapes the fixture set
deliberately does not contain.
"""

from __future__ import annotations

import datetime as dt
import os

import pytest

from o2k.discover import (
    CardSource,
    ClipName,
    DuplicateIdentityError,
    LibrarySource,
    NoSourceError,
    camera_slug,
    open_source,
)

pytestmark = pytest.mark.requires_wsl


def touch(root, *parts, content: bytes = b"x") -> str:
    path = os.path.join(str(root), *parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(content)
    return path


# --------------------------------------------------------------------------------------
# the filename grammar
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "clip", "chapter", "enc"),
    [
        ("GX010200.MP4", 200, 1, "GX"),
        ("GH110500.MP4", 500, 11, "GH"),
        ("gx010200.mp4", 200, 1, "GX"),  # a card after a filesystem round trip
    ],
)
def test_valid_gopro_names_parse_chapter_before_clip(name, clip, chapter, enc):
    """The digits appear the other way round in the filename from how they sort."""
    parsed = ClipName.parse(name)
    assert parsed is not None
    assert (parsed.clip, parsed.chapter, parsed.enc) == (clip, chapter, enc)
    assert parsed.filename == f"{enc}{chapter:02d}{clip:04d}.MP4"


@pytest.mark.parametrize(
    "name",
    [
        "endurance.MP4",  # a previous merge output sitting beside the sources
        "sprintcup.MP4",
        "GX0102000.MP4",  # one digit too many
        "GX10200.MP4",  # one digit too few
        "GX010200.LRV",  # the proxy
        "GX010200.THM",  # the thumbnail
        "GX010200.MP4.part",
        "GoPro.MP4",
        ".GX010200.MP4",
    ],
)
def test_names_that_are_not_inputs_are_rejected(name):
    assert ClipName.parse(name) is None


def test_the_encoding_prefix_is_only_a_hint():
    assert ClipName.parse("GX010200.MP4").codec_hint == "hevc"
    assert ClipName.parse("GH010414.MP4").codec_hint == "h264"


def test_camera_slug_survives_the_real_folder_names():
    assert camera_slug("HERO13 Black 2") == "HERO13-Black-2"
    assert camera_slug("Càmera ｜ 🚜 Two").startswith("Càmera")
    assert "/" not in camera_slug("a/b") and "|" not in camera_slug("a|b")


# --------------------------------------------------------------------------------------
# library mode against the media fixtures
# --------------------------------------------------------------------------------------


def test_the_library_scan_finds_exactly_the_gopro_named_sources(media):
    scan = LibrarySource(str(media.library)).scan()

    assert [f.filename for f in scan] == [
        "GX010200.MP4",
        "GX020200.MP4",
        "GX030200.MP4",
        "GX010201.MP4",
        "GX010203.MP4",
        "GH010414.MP4",
        "GH020414.MP4",
        "GX010300.MP4",
        "GX030300.MP4",
        "GX010500.MP4",
    ]
    assert scan.origin == "library"
    assert scan.n_clips == 6


def test_previous_merge_outputs_are_excluded_by_the_filename_grammar(media):
    """``endurance.MP4`` and ``sprintcup.MP4`` are fully playable MP4s.  They must be
    excluded by their *name*, not by failing to open -- discovery never opens a file."""
    scan = LibrarySource(str(media.library)).scan()

    names = {f.filename for f in scan}
    assert "endurance.MP4" not in names and "sprintcup.MP4" not in names

    skipped = {os.path.basename(s.path.linux) for s in scan.skipped_for("not-gopro-filename")}
    assert {"endurance.MP4", "sprintcup.MP4"} <= skipped


def test_files_are_ordered_by_date_camera_clip_chapter_never_by_creation_time(media):
    """The HERO8 stamps distinct clips with an identical ``creation_time``; ordering by
    it would interleave chapters of different recordings."""
    scan = LibrarySource(str(media.library)).scan()
    hero8 = [f for f in scan if f.camera == "HERO8 BLACK 1"]

    assert [f.filename for f in hero8] == ["GH010414.MP4", "GH020414.MP4"]
    assert [f.sort_key for f in scan] == sorted(f.sort_key for f in scan)


def test_the_folder_date_is_authoritative(media):
    scan = LibrarySource(str(media.library)).scan()
    by_name = {f.filename: f for f in scan}
    assert by_name["GX010200.MP4"].date == dt.date(2025, 11, 4)
    assert by_name["GX010300.MP4"].date == dt.date(2025, 11, 5)
    assert all(f.date_source == "folder" for f in scan)


def test_a_camera_folder_with_spaces_a_fullwidth_bar_and_an_emoji_is_scanned(media):
    scan = LibrarySource(str(media.library)).scan()
    weird = [f for f in scan if f.filename == "GX010500.MP4"]
    assert len(weird) == 1
    assert weird[0].camera == "Càmera ｜ 🚜 Two"


def test_stat_matches_detects_a_changed_file_without_reprobing(media, tmp_path):
    source = touch(tmp_path, "2025-11-04", "CAM", "GX010001.MP4", content=b"abc")
    scan = LibrarySource(str(tmp_path)).scan()
    (file,) = list(scan)

    assert file.stat_matches()
    with open(source, "wb") as fh:
        fh.write(b"abcdef")
    assert not file.stat_matches()


# --------------------------------------------------------------------------------------
# the depth rule -- the load-bearing defence
# --------------------------------------------------------------------------------------


def test_a_directory_below_the_camera_folder_is_never_descended_into(tmp_path):
    """``Proxies/GX010081.MP4`` is a 406x720 re-encode with the original's exact name.
    Only the directory depth can tell them apart."""
    touch(tmp_path, "2025-07-12", "HERO13 Black 2", "GX010081.MP4")
    touch(tmp_path, "2025-07-12", "HERO13 Black 2", "Proxies", "GX010081.MP4")

    scan = LibrarySource(str(tmp_path)).scan()

    assert len(scan) == 1
    assert scan.files[0].path.linux.endswith("HERO13 Black 2/GX010081.MP4")
    assert "Proxies" not in scan.files[0].path.linux


def test_an_arbitrary_nested_directory_is_reported_with_its_lookalike_count(tmp_path):
    """Not named ``Proxies``, so only the depth rule catches it -- and the user is told
    how many GoPro-named files were passed over, rather than left to wonder."""
    touch(tmp_path, "2025-07-12", "CAM", "GX010081.MP4")
    touch(tmp_path, "2025-07-12", "CAM", "backup", "GX010081.MP4")
    touch(tmp_path, "2025-07-12", "CAM", "backup", "GX010082.MP4")

    scan = LibrarySource(str(tmp_path)).scan()

    assert [f.filename for f in scan] == ["GX010081.MP4"]
    assert [os.path.basename(s.path.linux) for s in scan.skipped_for("nested-directory")] == [
        "backup"
    ]
    assert any("contains 2 file(s) with GoPro names" in w for w in scan.warnings)


def test_the_edits_folder_is_never_walked_into(tmp_path):
    """Outputs live in ``<library root>/edits/`` precisely so discovery cannot mistake a
    render for a source."""
    touch(tmp_path, "2025-11-04", "CAM", "GX010001.MP4")
    touch(tmp_path, "edits", "2025-11-04_CAM.MP4")
    touch(tmp_path, "edits", "GX010001.MP4")

    scan = LibrarySource(str(tmp_path)).scan()

    assert [f.filename for f in scan] == ["GX010001.MP4"]
    assert not any("/edits/" in f.path.linux for f in scan)
    assert [os.path.basename(s.path.linux) for s in scan.skipped_for("excluded-folder")] == [
        "edits"
    ]


@pytest.mark.parametrize("name", ["Proxies", "proxies", "PROXIES", "edits", "Edits"])
def test_excluded_folder_names_are_matched_case_insensitively(tmp_path, name):
    touch(tmp_path, "2025-11-04", "CAM", "GX010001.MP4")
    touch(tmp_path, "2025-11-04", "CAM", name, "GX010001.MP4")

    scan = LibrarySource(str(tmp_path)).scan()

    assert len(scan) == 1
    assert scan.skipped_for("excluded-folder")


def test_a_folder_that_is_not_a_date_is_skipped_with_a_warning(tmp_path):
    touch(tmp_path, "2025-11-04", "CAM", "GX010001.MP4")
    touch(tmp_path, "assorted", "CAM", "GX010002.MP4")

    scan = LibrarySource(str(tmp_path)).scan()

    assert [f.filename for f in scan] == ["GX010001.MP4"]
    assert any("not a YYYY-MM-DD folder" in w for w in scan.warnings)
    assert scan.skipped_for("not-a-date-folder")


def test_dotfiles_and_dot_directories_are_skipped(tmp_path):
    touch(tmp_path, "2025-11-04", "CAM", "GX010001.MP4")
    touch(tmp_path, "2025-11-04", "CAM", ".GX010002.MP4")
    touch(tmp_path, ".Trash-1000", "2025-11-04", "CAM", "GX010003.MP4")

    scan = LibrarySource(str(tmp_path)).scan()
    assert [f.filename for f in scan] == ["GX010001.MP4"]
    assert scan.skipped_for("dotfile")


def test_a_missing_root_is_refused_rather_than_returning_nothing(tmp_path):
    with pytest.raises(NoSourceError, match="not a directory"):
        LibrarySource(str(tmp_path / "nope")).scan()


# --------------------------------------------------------------------------------------
# the generic backstop
# --------------------------------------------------------------------------------------


def test_a_duplicate_identity_hard_fails_and_names_both_paths(tmp_path):
    """The grammar is case-insensitive, so ``GX010200.MP4`` and ``gx010200.mp4`` in one
    folder are two files claiming the same position in one recording.  Picking one is
    never right; the scan refuses and says which two."""
    a = touch(tmp_path, "2025-11-04", "CAM", "GX010200.MP4")
    b = touch(tmp_path, "2025-11-04", "CAM", "gx010200.mp4")

    with pytest.raises(DuplicateIdentityError) as exc:
        LibrarySource(str(tmp_path)).scan()

    message = str(exc.value)
    assert a in message and b in message
    assert exc.value.identity == (dt.date(2025, 11, 4), "CAM", 200, 1)


def test_files_of_the_same_number_in_different_cameras_are_not_a_collision(tmp_path):
    touch(tmp_path, "2025-11-04", "HERO13 Black 2", "GX010200.MP4")
    touch(tmp_path, "2025-11-04", "HERO8 BLACK 1", "GX010200.MP4")

    scan = LibrarySource(str(tmp_path)).scan()
    assert len(scan) == 2
    assert scan.cameras == ("HERO13 Black 2", "HERO8 BLACK 1")


# --------------------------------------------------------------------------------------
# card mode
# --------------------------------------------------------------------------------------


def test_the_card_scan_finds_clips_and_attaches_their_sidecars(media):
    card = CardSource(str(media.card_dir), date_override=dt.date(2025, 11, 7))
    scan = card.scan()

    assert [f.filename for f in scan] == ["GX010700.MP4", "GX020700.MP4", "GX010701.MP4"]
    assert scan.origin == "card"

    first = scan.files[0]
    assert first.proxy is not None and first.proxy.name == "GX010700.LRV"
    assert first.thumbnail is not None and first.thumbnail.name == "GX010700.THM"
    assert first.date == dt.date(2025, 11, 7)
    assert first.date_source == "override"

    sidecars = {os.path.basename(s.path.linux) for s in scan.skipped_for("sidecar")}
    assert {"GX010700.LRV", "GX010700.THM"} <= sidecars


def test_a_decoy_on_the_card_is_excluded_too(media):
    scan = CardSource(str(media.card_dir), date_override=dt.date(2025, 11, 7)).scan()
    assert "endurance.MP4" not in {f.filename for f in scan}


def test_card_dates_come_from_creation_time_per_clip(media):
    """A card spanning midnight yields two dates, not one."""
    scan = CardSource(str(media.card_dir)).scan()
    assert {f.date for f in scan} == {dt.date(2025, 11, 7)}
    assert all(f.date_source == "creation_time" for f in scan)


def test_clip_numbers_repeating_across_card_folders_are_distinct_recordings(tmp_path):
    """Clip numbers roll over across ``100GOPRO``, ``101GOPRO``, ... The containing
    folder is part of the identity, so this is a rollover and not a collision."""
    touch(tmp_path, "DCIM", "100GOPRO", "GX010001.MP4")
    touch(tmp_path, "DCIM", "101GOPRO", "GX010001.MP4")

    a = CardSource(str(tmp_path / "DCIM" / "100GOPRO"), date_override=dt.date(2025, 1, 1)).scan()
    b = CardSource(str(tmp_path / "DCIM" / "101GOPRO"), date_override=dt.date(2025, 1, 1)).scan()

    assert a.files[0].camera == "card 100GOPRO"
    assert b.files[0].camera == "card 101GOPRO"
    assert a.files[0].clip_key != b.files[0].clip_key


def test_a_card_clip_with_no_proxy_is_warned_about(tmp_path):
    touch(tmp_path, "DCIM", "100GOPRO", "GX010001.MP4")
    scan = CardSource(str(tmp_path / "DCIM" / "100GOPRO"), date_override=dt.date(2025, 1, 1)).scan()
    assert any("no .LRV proxy" in w for w in scan.warnings)


# --------------------------------------------------------------------------------------
# picking a mode
# --------------------------------------------------------------------------------------


def test_open_source_picks_the_mode_from_the_shape(media, tmp_path):
    assert isinstance(open_source(str(media.library)), LibrarySource)
    assert isinstance(open_source(str(media.card_dir)), CardSource)
    assert isinstance(open_source(str(media.card)), CardSource), "the mount point works too"
    assert isinstance(open_source(str(tmp_path)), LibrarySource)
