"""The ``.o2k.toml`` project file.

Three promises the file makes, in order of how badly breaking them would hurt:

1. **comments survive every rewrite** -- the file is advertised as hand-editable, and a
   tool that silently ate ``# waiting on grid`` would be worse than no file at all;
2. **cut regions are stored unsnapped**, exactly as drawn.  Snapping happens at render
   time and is never written back, so changing the snapping policy -- or re-encoding a
   source -- cannot silently move a boundary the user chose;
3. **staleness is detected by ``os.stat`` alone**.  Reopening a 45 GB session must not
   cost 400 ffprobe launches.
"""

from __future__ import annotations

import datetime as dt
import os
import re

import pytest

from o2k.project import (
    BrokenProjectError,
    Cut,
    Member,
    Project,
    ProjectError,
    edits_dir,
    format_timestamp,
    load_all,
    output_path_for,
    parse_timestamp,
    project_path_for,
    quantise,
    safe_name,
)
from o2k.winexec import WinPath

pytestmark = pytest.mark.requires_wsl

MODIFIED_LINE = re.compile(r"^modified = .*$", re.MULTILINE)


def without_modified(text: str) -> str:
    """``modified`` is a wall clock and is meant to move; everything else must not."""
    return MODIFIED_LINE.sub("modified = <stamp>", text)


@pytest.fixture
def sources(tmp_path):
    """Three real files on disk, so ``os.stat`` has something to look at."""
    out = []
    for n, size in enumerate((4096, 4096, 2048), start=1):
        path = tmp_path / "src" / f"GX0{n}0200.MP4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * size)
        out.append(path)
    return out


@pytest.fixture
def project(tmp_path, sources):
    return Project(
        name="2025-11-04_HERO13-Black-2",
        output=str(tmp_path / "edits" / "2025-11-04_HERO13-Black-2.MP4"),
        members=[
            Member(
                path=WinPath.of(str(p)),
                duration=d,
                offset=o,
                size=p.stat().st_size,
                mtime_ns=p.stat().st_mtime_ns,
                clip=200,
                chapter=n,
            )
            for n, (p, d, o) in enumerate(
                zip(sources, (4.004, 4.004, 2.002), (0.0, 4.004, 8.008), strict=True), start=1
            )
        ],
        camera="HERO13 Black 2",
        dates=[dt.date(2025, 11, 4)],
        clips=[200],
    )


# --------------------------------------------------------------------------------------
# timestamps
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0.0, "00:00:00.000"),
        (4821.5, "01:20:21.500"),
        (2.002, "00:00:02.002"),
        (3661.0, "01:01:01.000"),
    ],
)
def test_timestamps_round_trip_through_the_file_format(seconds, text):
    assert format_timestamp(seconds) == text
    assert parse_timestamp(text) == pytest.approx(seconds)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("90", 90.0),
        ("20:21.5", 1221.5),
        (750, 750.0),
        (750.25, 750.25),
        ("01:20:21.500", 4821.5),
    ],
)
def test_a_bare_number_of_seconds_is_accepted_on_input(value, seconds):
    """Typing ``90`` is faster than typing ``00:01:30.000``; the file normalises it."""
    assert parse_timestamp(value) == pytest.approx(seconds)


@pytest.mark.parametrize("value", ["", "nonsense", True, "1:2:3:4"])
def test_an_unparseable_timestamp_refuses(value):
    with pytest.raises(ProjectError):
        parse_timestamp(value)


def test_quantise_matches_the_millisecond_resolution_of_the_file():
    """Otherwise the offset chain "repairs" itself by 1 ms on every load."""
    assert quantise(4.0040004) == 4.004
    assert format_timestamp(quantise(4.0040004)) == "00:00:04.004"


# --------------------------------------------------------------------------------------
# output location
# --------------------------------------------------------------------------------------


def test_outputs_live_under_the_library_root_never_beside_their_sources():
    """Discovery can then never mistake an output for an input, and the irreplaceable
    source folders are never written to."""
    root = "/mnt/d/VideoMaking/GoPro"
    assert edits_dir(root).linux == f"{root}/edits"
    out = output_path_for("2025-11-04_HERO13-Black-2", root)
    assert out.linux == f"{root}/edits/2025-11-04_HERO13-Black-2.MP4"
    assert project_path_for(out).linux == f"{root}/edits/2025-11-04_HERO13-Black-2.o2k.toml"


def test_the_edits_folder_is_configurable_including_off_the_library(monkeypatch):
    monkeypatch.setenv("O2K_EDITS_DIR", "/mnt/e/renders")
    assert edits_dir("/mnt/d/VideoMaking/GoPro").linux == "/mnt/e/renders"


def test_safe_name_survives_the_real_camera_folder_names():
    # U+FF5C is a legal Windows filename character and is deliberately kept; only the
    # ASCII characters Windows forbids are replaced.
    assert safe_name("Càmera ｜ 🚜 Two") == "Càmera-｜-🚜-Two"
    assert safe_name("HERO13 Black 2") == "HERO13-Black-2"
    for bad in '<>:"/\\|?*':
        assert bad not in safe_name(f"a{bad}b")
    assert safe_name("") == "session"


# --------------------------------------------------------------------------------------
# round trip
# --------------------------------------------------------------------------------------


def test_a_saved_project_reloads_to_the_same_model(project, tmp_path):
    project.add_cut("00:00:05.000", "00:00:06.000", label="pit lane")
    path = project.save()

    reloaded = Project.load(path)

    assert reloaded.name == project.name
    assert reloaded.output.linux == project.output.linux
    assert reloaded.camera == "HERO13 Black 2"
    assert reloaded.dates == [dt.date(2025, 11, 4)]
    assert reloaded.clips == [200]
    assert [m.name for m in reloaded] == [m.name for m in project]
    assert [m.duration for m in reloaded] == [m.duration for m in project]
    assert [m.offset for m in reloaded] == [m.offset for m in project]
    assert [(c.start, c.end, c.kind, c.label) for c in reloaded.cuts] == [
        (5.0, 6.0, "drop", "pit lane")
    ]
    assert reloaded.warnings == []


def test_hand_written_comments_survive_a_rewrite(project):
    """The file is advertised as hand-editable.  A comment above a cut, an inline one
    after a value, and a free-standing block must all still be there afterwards."""
    project.add_cut(5.0, 6.0, label="pit lane")
    path = project.save()

    text = open(path.linux, encoding="utf-8").read()
    text = text.replace(
        '[[cuts]]',
        "# the long red-flag stoppage -- keep an eye on this one\n[[cuts]]",
        1,
    )
    text += "\n# TODO: check whether stint 3 is worth keeping at all\n"
    with open(path.linux, "w", encoding="utf-8") as fh:
        fh.write(text)

    reopened = Project.load(path)
    reopened.add_cut(9.0, 9.5, label="cool-down")
    reopened.save()

    after = open(path.linux, encoding="utf-8").read()
    assert "# the long red-flag stoppage -- keep an eye on this one" in after
    assert "# TODO: check whether stint 3 is worth keeping at all" in after
    assert "cool-down" in after
    assert "pit lane" in after


def test_the_header_explains_that_cuts_are_stored_unsnapped(project):
    text = project.dumps()
    assert "stored UNSNAPPED" in text
    assert "keyframe snapping happens at render time" in text


def test_repeated_saves_are_byte_identical(project):
    """A load/edit/save cycle must not grow a blank line, or the file stops diffing
    cleanly.  ``modified`` is the one field that is meant to move."""
    project.add_cut(5.0, 6.0, label="pit lane")
    path = project.save()
    Project.load(path).save()

    baseline = open(path.linux, encoding="utf-8").read()
    for _ in range(3):
        Project.load(path).save()
        assert without_modified(open(path.linux, encoding="utf-8").read()) == without_modified(
            baseline
        )


def test_a_freshly_created_file_loses_one_blank_line_on_its_first_reload(project):
    """Pinned, not endorsed.

    A project built in memory writes two blank lines between the last ``[[members]]``
    entry and ``[[cuts]]``; loading that file and saving it again writes one, and it is a
    fixed point from then on.  So creating a project and then opening it produces a
    one-line diff that the user did not make.  Cosmetic, but real -- and this test exists
    so it cannot quietly grow into something bigger than a blank line.
    """
    project.add_cut(5.0, 6.0, label="pit lane")
    path = project.save()
    created = open(path.linux, encoding="utf-8").read()

    Project.load(path).save()
    reloaded = open(path.linux, encoding="utf-8").read()

    assert without_modified(created) != without_modified(reloaded)
    assert without_modified(created).replace("\n\n\n", "\n\n") == without_modified(reloaded)


def test_dumps_is_idempotent(project):
    project.add_cut(5.0, 6.0)
    assert without_modified(project.dumps()) == without_modified(project.dumps())


def test_load_all_skips_an_unreadable_project_rather_than_failing(project, tmp_path):
    project.save()
    broken = tmp_path / "edits" / "junk.o2k.toml"
    broken.write_text("this is not [ valid toml")

    found = load_all(tmp_path / "edits")
    assert [p.name for p in found] == ["2025-11-04_HERO13-Black-2"]


def test_a_save_is_atomic(project, tmp_path):
    path = project.save()
    assert not os.path.exists(path.linux + ".partial")
    assert os.path.isfile(path.linux)


# --------------------------------------------------------------------------------------
# cut regions stay unsnapped
# --------------------------------------------------------------------------------------


def test_cut_regions_are_written_exactly_as_drawn(project):
    """5.037 s is nowhere near the 1.001 s keyframe grid and must stay that way on disk."""
    project.add_cut(5.037, 6.523)
    text = project.dumps()

    assert "start = \"00:00:05.037\"" in text
    assert "end = \"00:00:06.523\"" in text
    assert "05.005" not in text and "06.006" not in text, "a snapped value reached the file"


def test_kept_segments_are_the_unsnapped_complement_of_the_drops(project):
    project.add_cut(5.037, 6.523)
    assert project.kept_segments() == [
        pytest.approx((0.0, 5.037)),
        pytest.approx((6.523, 10.010)),
    ]


def test_a_keep_region_inverts_the_default(project):
    project.add_cut(2.0, 8.0, kind="keep")
    assert project.kept_segments() == [pytest.approx((2.0, 8.0))]


def test_drops_apply_inside_keeps(project):
    project.add_cut(1.0, 9.0, kind="keep")
    project.add_cut(4.0, 5.0, kind="drop")
    assert project.kept_segments() == [
        pytest.approx((1.0, 4.0)),
        pytest.approx((5.0, 9.0)),
    ]


def test_a_cut_that_ends_before_it_starts_refuses():
    with pytest.raises(ProjectError, match="ends before it starts"):
        Cut(start=6.0, end=5.0)


def test_an_unknown_cut_kind_refuses():
    with pytest.raises(ProjectError, match="unknown cut kind"):
        Cut(start=1.0, end=2.0, kind="maybe")


def test_cuts_keep_the_files_own_order_until_sorting_is_asked_for(project):
    """Measured tomlkit behaviour: a standalone comment above a ``[[cuts]]`` header is
    parsed into the *preceding* table, so silently re-sorting would reattach it to the
    wrong region."""
    project.add_cut(8.0, 9.0)
    project.add_cut(2.0, 3.0)
    assert [c.start for c in project.cuts] == [8.0, 2.0]
    assert [c.start for c in project.cuts_in_time_order()] == [*[2.0, 3.0][:1], 8.0]

    project.sort_cuts()
    assert [c.start for c in project.cuts] == [2.0, 8.0]


# --------------------------------------------------------------------------------------
# the offset chain
# --------------------------------------------------------------------------------------


def test_a_hand_broken_offset_is_repaired_loudly_on_load(project):
    """The offsets are redundant on purpose; the durations are the truth."""
    path = project.save()
    text = open(path.linux, encoding="utf-8").read()
    text = text.replace('offset = "00:00:04.004"', 'offset = "00:09:99.000"'.replace("99", "59"))
    with open(path.linux, "w", encoding="utf-8") as fh:
        fh.write(text)

    reloaded = Project.load(path)

    assert [m.offset for m in reloaded] == [0.0, 4.004, 8.008]
    assert any("does not follow the preceding durations" in w for w in reloaded.warnings)


def test_the_virtual_timeline_is_the_sum_of_the_member_durations(project):
    assert project.duration == pytest.approx(10.010)
    assert project.member_at(0.0).name == "GX010200.MP4"
    assert project.member_at(5.0).name == "GX020200.MP4"
    assert project.member_at(9.0).name == "GX030200.MP4"
    assert project.member_at(99.0) is None


# --------------------------------------------------------------------------------------
# staleness -- stat only
# --------------------------------------------------------------------------------------


def test_an_intact_project_reports_clean(project):
    report = project.check()
    assert report.ok and not report.broken
    assert report.describe() == "all members present and unchanged"


def test_a_changed_member_is_detected_from_size_alone(project, sources):
    sources[1].write_bytes(b"\0" * 8192)

    report = project.check()

    assert not report.ok
    assert not report.broken, "changed is not the same as gone"
    assert [m.name for m in report.changed] == ["GX020200.MP4"]
    assert "changed on disk" in report.describe()


def test_a_touched_member_is_detected_from_mtime_alone(project, sources):
    stat = sources[0].stat()
    os.utime(sources[0], ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    report = project.check()
    assert [m.name for m in report.changed] == ["GX010200.MP4"]


def test_a_missing_member_breaks_the_project_and_names_the_orphaned_cuts(project, sources):
    """The user needs to know which of their decisions are now unanchored -- naming them
    is more useful than silently dropping them."""
    project.add_cut(5.0, 6.0, label="pit lane")
    project.add_cut(0.5, 1.0, label="rolling start")
    sources[1].unlink()

    report = project.check()

    assert report.broken
    assert [m.name for m in report.missing] == ["GX020200.MP4"]
    assert [c.label for c in report.affected_cuts] == ["pit lane"]
    assert project.broken

    with pytest.raises(BrokenProjectError) as exc:
        project.require_intact()
    assert "GX020200.MP4" in str(exc.value)
    assert "pit lane" in str(exc.value)


def test_the_staleness_check_never_launches_a_subprocess(project, monkeypatch):
    """Reopening a 45 GB session must cost one ``os.stat`` per member, not 400 probes."""
    import subprocess

    def refuse(*args, **kwargs):
        raise AssertionError("project.check() spawned a subprocess")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)

    assert project.check().ok


def test_refresh_stat_adopts_the_new_baseline(project, sources):
    sources[0].write_bytes(b"\0" * 9000)
    assert not project.check().ok

    project.members[0].refresh_stat()
    assert project.check().ok


# --------------------------------------------------------------------------------------
# from a session
# --------------------------------------------------------------------------------------


def test_for_session_lays_the_members_out_end_to_end(media, tmp_path):
    from o2k.discover import LibrarySource
    from o2k.grouping import group
    from o2k.probe import probe_many

    scan = LibrarySource(str(media.library)).scan()
    sessions = group(scan, probe_many(scan.paths))
    session = sessions["2025-11-04_HERO13-Black-2_0200"]

    built = Project.for_session(session, str(tmp_path))

    assert built.name == "2025-11-04_HERO13-Black-2"
    assert built.output.linux == str(tmp_path / "edits" / "2025-11-04_HERO13-Black-2.MP4")
    assert [m.name for m in built] == [c.filename for c in session.members]
    assert built.members[0].offset == 0.0
    assert built.duration == pytest.approx(session.duration, abs=0.002)

    running = 0.0
    for member in built:
        assert member.offset == pytest.approx(running, abs=0.002)
        running += member.duration

    # And it survives a save/load with its identity intact.
    reloaded = Project.load(built.save())
    assert [m.name for m in reloaded] == [m.name for m in built]
    assert reloaded.clips == list(session.clip_numbers)
