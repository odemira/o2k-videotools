r"""The WSL -> Windows bridge.

Three representations of one file are carried together and must never be conflated:

* ``linux``    -- ``/mnt/d/...``  for ``os.stat`` / ``os.rename`` / ``open``
* ``win``      -- ``D:\...``      for argv arguments to the Windows binaries
* ``win_fwd``  -- ``D:/...``      **required** inside ffconcat scripts (invariant #5)

Conflating them is not a loud failure.  A backslash path inside a concat script is
mangled into a nonexistent path and reported as a generic open error; a ``.win`` string
handed to Python's ``open`` succeeds on ext4, because a backslash is a legal filename
character there, and quietly writes a 40 GB file into the current directory under a name
nobody will ever look for.
"""

from __future__ import annotations

import os

import pytest

from o2k.winexec import (
    PathTranslationError,
    WinPath,
    binaries,
    mount_root,
    run,
)

pytestmark = pytest.mark.requires_wsl


# --------------------------------------------------------------------------------------
# translation
# --------------------------------------------------------------------------------------


def test_a_mount_path_translates_without_forking():
    """A library scan touches hundreds of files; none of them may cost a ``wslpath``."""
    path = WinPath.from_linux("/mnt/d/VideoMaking/GoPro/2025-11-04/GX010200.MP4")

    assert path.linux == "/mnt/d/VideoMaking/GoPro/2025-11-04/GX010200.MP4"
    assert path.win == r"D:\VideoMaking\GoPro\2025-11-04\GX010200.MP4"
    assert path.win_fwd == "D:/VideoMaking/GoPro/2025-11-04/GX010200.MP4"


def test_the_three_representations_are_never_the_same_string():
    path = WinPath.from_linux("/mnt/d/a/b.MP4")
    assert path.linux != path.win != path.win_fwd
    assert "\\" in path.win and "\\" not in path.win_fwd and "\\" not in path.linux


def test_windows_paths_round_trip_back_to_wsl():
    for text in (r"D:\VideoMaking\GoPro", "D:/VideoMaking/GoPro"):
        path = WinPath.from_windows(text)
        assert path.linux == "/mnt/d/VideoMaking/GoPro"
        assert path.win == r"D:\VideoMaking\GoPro"


def test_a_round_trip_is_stable_in_both_directions():
    original = WinPath.from_linux("/mnt/d/VideoMaking/GoPro/x.MP4")
    assert WinPath.from_windows(original.win) == original
    assert WinPath.from_linux(original.linux) == original


def test_drive_letter_case_is_normalised_so_paths_hash_equal():
    """``WinPath`` is a dict key and a probe-cache key; two values for one file must
    compare and hash equal."""
    lower = WinPath.from_linux("/mnt/d/a/b.MP4")
    upper = WinPath.from_windows(r"D:\a\b.MP4")
    assert lower == upper
    assert hash(lower) == hash(upper)
    assert len({lower, upper}) == 1


def test_a_drive_relative_windows_path_is_refused_rather_than_guessed():
    """``D:foo`` is relative to that drive's current directory, which WSL cannot know."""
    with pytest.raises(PathTranslationError, match="drive-relative"):
        WinPath.from_windows("D:foo")


def test_a_relative_wsl_path_is_refused():
    with pytest.raises(PathTranslationError, match="not an absolute"):
        WinPath.from_linux("relative/path.MP4")


def test_an_empty_path_is_refused():
    with pytest.raises(PathTranslationError):
        WinPath.from_linux("")


@pytest.mark.parametrize(
    "name",
    [
        "clip with spaces.MP4",
        "it's a lap.MP4",
        "SWS Sprints @ KIP Palmela ｜ 🚜 + 💥 = 🚀 Final B.MP4",
        "🥇 podium.MP4",
    ],
)
def test_pathological_names_survive_translation_unchanged(name):
    path = WinPath.from_linux(f"/mnt/d/VideoMaking/{name}")
    assert path.name == name
    assert path.win.endswith(name.replace("/", "\\"))
    assert path.win_fwd.endswith(name)
    assert WinPath.from_windows(path.win) == path


def test_a_wsl_side_path_translates_over_unc(tmp_path):
    """Invariant #13: ``ffmpeg.exe`` reads ``//wsl.localhost/...`` fine, which is what
    lets the suite keep its fixtures in the repo rather than on ``D:``."""
    path = WinPath.from_linux(str(tmp_path / "x.MP4"))
    assert path.win.startswith("\\\\")
    assert path.win_fwd.startswith("//")
    assert "\\" not in path.win_fwd


def test_fspath_yields_the_linux_side_so_open_and_stat_just_work(tmp_path):
    """The one safe default: anything that consumes ``os.PathLike`` gets the POSIX form,
    never the Windows one."""
    target = tmp_path / "x.MP4"
    target.write_bytes(b"hello")
    path = WinPath.of(str(target))

    assert os.fspath(path) == path.linux
    assert open(path, "rb").read() == b"hello"
    assert os.stat(path).st_size == 5
    assert path.exists() and path.is_file() and not path.is_dir()


def test_pathlib_style_helpers_keep_all_three_representations_in_step():
    path = WinPath.from_linux("/mnt/d/VideoMaking/GoPro/2025-11-04/GX010200.MP4")

    assert path.name == "GX010200.MP4"
    assert path.stem == "GX010200"
    assert path.suffix == ".MP4"
    assert path.parent.linux == "/mnt/d/VideoMaking/GoPro/2025-11-04"
    assert path.parent.win == r"D:\VideoMaking\GoPro\2025-11-04"

    joined = path.parent / "GX020200.MP4"
    assert joined.linux.endswith("2025-11-04/GX020200.MP4")
    assert joined.win.endswith("2025-11-04\\GX020200.MP4")
    assert joined.win_fwd.endswith("2025-11-04/GX020200.MP4")

    renamed = path.with_name("merged.MP4")
    assert renamed.name == "merged.MP4"
    assert renamed.parent == path.parent


def test_mount_root_is_read_from_the_environment_when_set(monkeypatch):
    monkeypatch.setenv("O2K_WSL_MOUNT_ROOT", "/windows")
    mount_root.cache_clear()
    try:
        assert mount_root() == "/windows"
    finally:
        monkeypatch.delenv("O2K_WSL_MOUNT_ROOT")
        mount_root.cache_clear()
        assert mount_root() == "/mnt"


# --------------------------------------------------------------------------------------
# process spawning
# --------------------------------------------------------------------------------------


def test_a_command_string_is_refused_because_shell_true_is_never_used():
    """Real filenames contain spaces, U+FF5C and emoji; an argv list is the only safe way
    to carry them across the interop boundary."""
    with pytest.raises(TypeError) as exc:
        run("ffprobe -version")
    assert "shell=True is never used" in str(exc.value)


def test_a_winpath_in_argv_is_refused_so_the_caller_must_choose(tmp_path):
    """``.win`` for argv, ``.win_fwd`` for ffconcat, ``.linux`` for the binary itself.
    Letting a ``WinPath`` stringify itself would pick one silently, and the wrong choice
    writes a Windows path into the CWD as a literal filename."""
    path = WinPath.of(str(tmp_path / "x.MP4"))
    with pytest.raises(TypeError) as exc:
        run(["ffprobe", path])
    assert "pass the representation explicitly" in str(exc.value)
    assert ".win for argv" in str(exc.value)


def test_an_empty_argv_is_refused():
    with pytest.raises(ValueError, match="empty argv"):
        run([])


def test_the_windows_binaries_are_found_and_are_the_expected_versions(ffprobe_bin):
    """The WSL apt ffmpeg is 4.4.2 and must never be picked up: this project is measured
    against the Windows scoop build."""
    registry = binaries()
    ffprobe = registry.ffprobe

    assert ffprobe.path.linux.endswith(".exe") or "shims" in ffprobe.path.linux
    assert ffprobe.short_version.startswith("9."), ffprobe.short_version
    assert registry.ffmpeg.short_version.startswith("9.")


def test_run_captures_utf8_output_whatever_the_wsl_locale(ffprobe_bin):
    """The gyan build emits UTF-8 regardless of the locale, and a mojibake decode error
    must never take down a render."""
    proc = run(binaries().ffprobe.argv("-version"), timeout=60)
    assert proc.returncode == 0
    assert "ffprobe version" in proc.stdout
    assert isinstance(proc.stdout, str)


def test_the_windows_binaries_can_read_a_wsl_side_file_over_unc(media, ffprobe_bin):
    """Invariant #13, exercised rather than assumed -- the whole fixture strategy rests
    on it."""
    path = WinPath.from_linux(str(media.chapters[0]))
    proc = run(
        binaries().ffprobe.argv(
            "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path.win
        ),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert float(proc.stdout.strip().rstrip(",")) > 0


def test_a_path_with_an_emoji_reaches_the_binary_intact(media, ffprobe_bin):
    path = WinPath.from_linux(str(media.name_emoji))
    proc = run(
        binaries().ffprobe.argv(
            "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path.win
        ),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert float(proc.stdout.strip().rstrip(",")) > 0
