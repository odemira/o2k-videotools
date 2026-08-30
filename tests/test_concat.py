r"""The ffconcat script writer.

Every rule here is a *silent* failure if broken: a mangled path is reported as a generic
open error, a stray ``duration`` desynchronises the timeline downstream of it, and a
directive on the wrong side of its ``file`` line applies to the previous entry.

The escaping tests end with a real ffprobe run over the concat demuxer, because
"the string looks right" and "ffmpeg can open it" are different claims and only the
second one matters.
"""

from __future__ import annotations

import os
import subprocess

import pytest
from support import FRAME, members

from o2k.concat import (
    ConcatError,
    quote_path,
    script_text,
    sweep_work_dir,
    work_dir_for,
    write_script,
)
from o2k.timeline import Segment
from o2k.winexec import WinPath

pytestmark = pytest.mark.requires_wsl


def segment(member, inpoint=None, outpoint=None, region=0):
    return Segment(member=member, inpoint=inpoint, outpoint=outpoint, region=region)


def lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith("#")]


# --------------------------------------------------------------------------------------
# quoting
# --------------------------------------------------------------------------------------


def test_a_backslash_path_is_refused_outright():
    """Invariant #5, the documented corruption: the parser eats ``\\`` as an escape and
    ``D:\\VideoMaking\\GoPro\\2025-11-13`` is read as ``GoPro\\x025-11-13``."""
    with pytest.raises(ConcatError) as exc:
        quote_path(r"D:\VideoMaking\GoPro\2025-11-13\GX010200.MP4")
    assert "backslash" in str(exc.value)
    assert "win_fwd" in str(exc.value), "the message must name the fix, not just the fault"


def test_an_embedded_apostrophe_is_escaped_shell_style():
    """``it's a lap.MP4`` really exists in this library."""
    assert quote_path("D:/x/it's a lap.MP4") == r"'D:/x/it'\''s a lap.MP4'"


@pytest.mark.parametrize(
    "name",
    [
        "clip with spaces.MP4",
        "SWS Sprints @ KIP Palmela ｜ 🚜 + 💥 = 🚀 Final B.MP4",
        "🥇 podium.MP4",
        "dir with spaces/nested ｜ dir/GX010900.MP4",
    ],
)
def test_pathological_names_are_quoted_not_altered(name):
    quoted = quote_path(f"D:/media/{name}")
    assert quoted.startswith("'") and quoted.endswith("'")
    assert quoted[1:-1] == f"D:/media/{name}", "the path itself must survive verbatim"


def test_a_newline_in_a_path_is_refused():
    """A newline would split one entry into two, silently adding a file."""
    with pytest.raises(ConcatError, match="newline"):
        quote_path("D:/media/one\ntwo.MP4")


# --------------------------------------------------------------------------------------
# script structure
# --------------------------------------------------------------------------------------


def test_directives_come_after_the_file_line_they_modify():
    """Before it, ``inpoint``/``outpoint`` would silently apply to the previous entry."""
    a, b = members(4.004, 4.004)
    text = script_text([segment(a), segment(b, inpoint=1.001, outpoint=3.003)])

    assert lines(text) == [
        "ffconcat version 1.0",
        "file 'D:/media/GX010200.MP4'",
        "file 'D:/media/GX020200.MP4'",
        "inpoint 1.001000",
        "outpoint 3.003000",
    ]


def test_no_duration_directive_is_ever_emitted():
    """The demuxer derives the length from the two points; a ``duration`` that disagrees
    by a rounding error desynchronises everything after it."""
    (m,) = members(4.004)
    text = script_text([segment(m, inpoint=1.001, outpoint=3.003)])
    assert "duration" not in text


def test_a_whole_file_segment_carries_no_directives_at_all():
    """``inpoint 0`` is a pointless seek and an ``outpoint`` at the file duration can drop
    the last frame to a container/video-track rounding difference."""
    (m,) = members(4.004)
    text = script_text([segment(m)])
    assert lines(text) == ["ffconcat version 1.0", "file 'D:/media/GX010200.MP4'"]


def test_the_same_file_may_appear_twice():
    """That is exactly how a cut interior to one file is expressed."""
    (m,) = members(4.004)
    text = script_text([segment(m, outpoint=1.001), segment(m, inpoint=2.002)])

    assert lines(text) == [
        "ffconcat version 1.0",
        "file 'D:/media/GX010200.MP4'",
        "outpoint 1.001000",
        "file 'D:/media/GX010200.MP4'",
        "inpoint 2.002000",
    ]


def test_only_forward_slash_paths_reach_the_script():
    (m,) = members(4.004)
    text = script_text([segment(m)])
    assert "\\" not in text
    assert "D:/media/GX010200.MP4" in text


def test_relative_paths_are_refused():
    """A relative entry resolves against the script's own directory, which is not where
    the media lives."""
    relative = WinPath(linux="/tmp/x.MP4", win="media\\x.MP4", win_fwd="media/x.MP4")
    (m,) = members(4.004)
    with pytest.raises(ConcatError, match="absolute"):
        script_text([segment(type(m)(**{**_fields(m), "path": relative}))])


def test_unc_paths_are_accepted_as_absolute():
    """Invariant #13: the Windows binaries read WSL-side files over ``//wsl.localhost``,
    which is what lets the suite keep its fixtures in the repo."""
    unc = WinPath(
        linux="/home/pfsm/x.MP4",
        win="\\\\wsl.localhost\\Ubuntu-22.04\\home\\pfsm\\x.MP4",
        win_fwd="//wsl.localhost/Ubuntu-22.04/home/pfsm/x.MP4",
    )
    (m,) = members(4.004)
    text = script_text([segment(type(m)(**{**_fields(m), "path": unc}))])
    assert "file '//wsl.localhost/Ubuntu-22.04/home/pfsm/x.MP4'" in text


def test_an_empty_script_is_refused():
    with pytest.raises(ConcatError, match="empty concat script"):
        script_text([])


def test_the_header_is_commented_out():
    (m,) = members(4.004)
    text = script_text([segment(m)], header="job abc\n2 segments")
    assert "# job abc" in text and "# 2 segments" in text
    assert lines(text)[0] == "ffconcat version 1.0"


def test_timestamps_are_written_at_microsecond_precision():
    """Rounding a boundary to milliseconds would move it by up to a frame."""
    (m,) = members(4.004)
    text = script_text([segment(m, inpoint=1.0010005, outpoint=2.0020015)])
    assert "inpoint 1.001000" in text or "inpoint 1.001001" in text
    assert len(text.split("inpoint ")[1].split("\n")[0].split(".")[1]) == 6


# --------------------------------------------------------------------------------------
# writing and sweeping
# --------------------------------------------------------------------------------------


def test_write_script_puts_the_job_id_in_the_filename(tmp_path):
    """The cancellation sweep and the targeted PowerShell kill both find artefacts by
    the job UUID, so it has to be in the name."""
    output = WinPath.of(str(tmp_path / "out.MP4"))
    work = work_dir_for(output)
    (m,) = members(4.004)

    written = write_script([segment(m)], work, "abc123", header="hi")

    assert written.name == "o2k-abc123.ffconcat"
    assert work.name == ".o2k-work"
    assert os.path.dirname(work.linux) == str(tmp_path)
    assert written.linux.startswith(work.linux)


def test_write_script_uses_lf_endings(tmp_path):
    """A CRLF script is parsed with a stray ``\\r`` on the end of every path."""
    output = WinPath.of(str(tmp_path / "out.MP4"))
    (m,) = members(4.004)
    written = write_script([segment(m)], work_dir_for(output), "abc123")
    assert b"\r" not in open(written.linux, "rb").read()


def test_sweep_removes_stale_scripts_but_never_a_live_job(tmp_path):
    output = WinPath.of(str(tmp_path / "out.MP4"))
    work = work_dir_for(output)
    (m,) = members(4.004)

    stale = write_script([segment(m)], work, "oldjob")
    live = write_script([segment(m)], work, "livejob")
    fresh = write_script([segment(m)], work, "freshjob")
    old = 10 * 24 * 3600
    for path in (stale, live):
        os.utime(path.linux, (0, os.path.getmtime(path.linux) - old))

    removed = sweep_work_dir(work, keep=("livejob",))

    assert removed == [stale.linux]
    assert not os.path.exists(stale.linux)
    assert os.path.exists(live.linux), "a live job's script must never be swept"
    assert os.path.exists(fresh.linux), "nothing younger than the age floor is touched"


# --------------------------------------------------------------------------------------
# the escaping actually works -- ffmpeg's opinion, not ours
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attribute",
    [
        "name_full_house",
        "name_spaces",
        "name_quote",
        "name_emoji",
        "name_nested_dirs",
    ],
)
def test_ffmpeg_opens_every_pathological_name_through_a_written_script(
    media, ffprobe_bin, tmp_path, attribute
):
    """Spaces, ``@``, U+FF5C, emoji, ``+``, ``=`` and an embedded apostrophe.

    One file per script on purpose: the concat demuxer opens later entries lazily, so a
    multi-file script that exits 0 proves only that the *first* path was escaped right.
    """
    path = getattr(media, attribute)
    clip = WinPath.from_linux(str(path))
    (m,) = members(1.001, names=[clip.name])
    seg = segment(type(m)(**{**_fields(m), "path": clip}))

    output = WinPath.of(str(tmp_path / "out.MP4"))
    script = write_script([seg], work_dir_for(output), "escapes")
    assert quote_path(clip.win_fwd) in open(script.linux, encoding="utf-8").read()

    result = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-f", "concat", "-safe", "0",
            "-select_streams", "v:0", "-count_packets",
            "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0",
            "-i", script.win,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip().rstrip(",")) > 0, "the file was never actually read"


def test_an_interior_cut_script_plays_back_at_the_planned_length(
    media, ffprobe_bin, tmp_path
):
    """The same file listed twice, with an outpoint then an inpoint, must demux to the
    two spans and nothing between them."""
    clip = WinPath.from_linux(str(media.chapters[0]))  # 240 frames = 4.004 s
    (m,) = members(4.004, names=[clip.name])
    m = type(m)(**{**_fields(m), "path": clip})

    segs = [segment(m, outpoint=1.001), segment(m, inpoint=2.002)]
    planned = sum(s.duration for s in segs)

    output = WinPath.of(str(tmp_path / "out.MP4"))
    script = write_script(segs, work_dir_for(output), "interior")

    result = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-f", "concat", "-safe", "0",
            "-select_streams", "v:0", "-count_packets",
            "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0",
            "-i", script.win,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    frames = int(result.stdout.strip().rstrip(","))
    assert frames == pytest.approx(round(planned / FRAME), abs=1)


def _fields(member) -> dict:
    return {f: getattr(member, f) for f in member.__slots__}
