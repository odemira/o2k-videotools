"""Shared pytest fixtures for o2k-videotools.

The synthetic media is built **once per session**, cached in
``tests/fixtures/generated/`` and only regenerated when a file is missing or
``generate.FIXTURE_VERSION`` changes.  Nothing in this file touches
``/mnt/d/VideoMaking/GoPro/``; the real-footage gates carry their own
``@pytest.mark.real_footage`` and are deselected by default.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent

# The engine is imported from the working tree, not from an install: `pip install -e .`
# is not a precondition for running the suite, and a stale install would silently test
# the wrong code.
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(TESTS_DIR / "fixtures"))
sys.path.insert(0, str(TESTS_DIR))

import generate  # noqa: E402  (tests/fixtures/generate.py)

# The engine's probe and keyframe caches are keyed by (win_path, size, mtime_ns), so
# pointing them at the gitignored fixture tree is safe -- a rebuilt fixture invalidates
# its own entries -- and keeps the suite from writing into the developer's ~/.cache.
os.environ.setdefault("O2K_CACHE_DIR", str(TESTS_DIR / "fixtures" / "generated" / ".o2k-cache"))

# --------------------------------------------------------------------------
# Real footage (gates only)
# --------------------------------------------------------------------------

REAL_LIBRARY = Path("/mnt/d/VideoMaking/GoPro")
GATE1_DIR = REAL_LIBRARY / "2025-11-04" / "HERO13 Black 2"
GATE1_CLIPS = [GATE1_DIR / f"GX01020{n}.MP4" for n in (0, 1, 2)]


# --------------------------------------------------------------------------
# Tool discovery
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def ffmpeg_bin() -> str:
    if not Path(generate.FFMPEG).exists():
        pytest.skip(f"ffmpeg not found at {generate.FFMPEG} (set O2K_FFMPEG)")
    return generate.FFMPEG


@pytest.fixture(scope="session")
def ffprobe_bin() -> str:
    if not Path(generate.FFPROBE).exists():
        pytest.skip(f"ffprobe not found at {generate.FFPROBE} (set O2K_FFPROBE)")
    return generate.FFPROBE


# --------------------------------------------------------------------------
# The generated media
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Media:
    """Every fixture path the suite needs, resolved once.

    Attribute names are stable; the on-disk layout is not.  Tests should use
    the attributes, never hard-coded relative paths.
    """

    root: Path

    # -- library-shaped source tree: <YYYY-MM-DD>/<Camera Name>/GX<cc><nnnn>.MP4
    @property
    def library(self) -> Path:
        return self.root / "library"

    @property
    def hero13_day(self) -> Path:
        return self.library / "2025-11-04" / "HERO13 Black 2"

    @property
    def hero8_day(self) -> Path:
        return self.library / "2025-11-04" / "HERO8 BLACK 1"

    @property
    def chapters(self) -> list[Path]:
        """Clip 0200, chapters 01/02/03 -- 240 + 240 + 120 frames."""
        return [self.hero13_day / f"GX0{n}0200.MP4" for n in (1, 2, 3)]

    @property
    def chapter_frames(self) -> list[int]:
        return [240, 240, 120]

    @property
    def clip_0201(self) -> Path:
        """Single-chapter clip, numerically consecutive with 0200."""
        return self.hero13_day / "GX010201.MP4"

    @property
    def clip_0203(self) -> Path:
        """Single-chapter clip across a numbering GAP (0202 does not exist)."""
        return self.hero13_day / "GX010203.MP4"

    @property
    def decoys(self) -> list[Path]:
        """Previous merge outputs sitting beside the sources."""
        return [self.hero13_day / "endurance.MP4", self.hero13_day / "sprintcup.MP4"]

    @property
    def hero8_pair(self) -> list[Path]:
        """5-stream h264 chapters that share one (broken) creation_time."""
        return [self.hero8_day / "GH010414.MP4", self.hero8_day / "GH020414.MP4"]

    @property
    def missing_chapter_day(self) -> Path:
        """Clip 0300 has chapters 01 and 03; chapter 02 is absent."""
        return self.library / "2025-11-05" / "HERO13 Black 2"

    @property
    def pathological_camera_dir(self) -> Path:
        """Camera folder whose name has spaces, U+FF5C and an emoji."""
        return self.library / "2025-11-06" / "Càmera ｜ 🚜 Two"

    # -- card-shaped source tree: DCIM/100GOPRO/GX<cc><nnnn>.MP4
    @property
    def card(self) -> Path:
        return self.root / "card"

    @property
    def card_dir(self) -> Path:
        return self.card / "DCIM" / "100GOPRO"

    @property
    def card_proxy(self) -> Path:
        return self.card_dir / "GX010700.LRV"

    @property
    def card_thumb(self) -> Path:
        return self.card_dir / "GX010700.THM"

    # -- signature-mismatch set (one dimension differs from `base` each time)
    @property
    def mismatch(self) -> Path:
        return self.root / "mismatch"

    @property
    def mismatch_base(self) -> Path:
        return self.mismatch / "base.MP4"

    @property
    def mismatch_resolution(self) -> Path:
        return self.mismatch / "resolution.MP4"

    @property
    def mismatch_codec(self) -> Path:
        return self.mismatch / "codec.MP4"

    @property
    def mismatch_framerate(self) -> Path:
        return self.mismatch / "framerate.MP4"

    @property
    def mismatch_streams5(self) -> Path:
        """HERO8-shaped 5-stream clip; pairs with `mismatch_base` (4 streams)."""
        return self.mismatch / "streams5.MP4"

    # -- pathological names
    @property
    def pathological(self) -> Path:
        return self.root / "pathological"

    @property
    def name_full_house(self) -> Path:
        """Mirrors a file that really exists in the user's library."""
        return self.pathological / generate.PATHOLOGICAL_NAME

    @property
    def name_spaces(self) -> Path:
        return self.pathological / "clip with spaces.MP4"

    @property
    def name_quote(self) -> Path:
        """Embedded ``'`` -- ffconcat must escape it as ``'\\''``."""
        return self.pathological / "it's a lap.MP4"

    @property
    def name_emoji(self) -> Path:
        return self.pathological / "🥇 podium.MP4"

    @property
    def name_nested_dirs(self) -> Path:
        return self.pathological / "dir with spaces" / "nested ｜ dir" / "GX010900.MP4"

    @property
    def all_clips(self) -> list[Path]:
        return [c.path for c in generate.catalogue()]


@pytest.fixture(scope="session")
def media(ffmpeg_bin, ffprobe_bin) -> Media:
    """Build (or reuse) the synthetic media tree and return path accessors."""
    return Media(generate.build())


# --------------------------------------------------------------------------
# Probing helpers
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    """Thin ffprobe wrappers.

    These exist so fixture *verification* does not depend on ``src/o2k``.
    Tests of the engine should use the engine's own probe module instead.
    """

    def json(self, path: Path) -> dict:
        return generate.probe(path)

    def streams(self, path: Path) -> list[str]:
        """``['hevc', 'aac', 'tmcd', 'gpmd']`` -- codec name, tag for data tracks."""
        return generate.stream_summary(path)

    def keyframes(self, path: Path) -> list[float]:
        return generate.keyframe_times(path)

    def video_stream(self, path: Path) -> dict:
        return next(s for s in self.json(path)["streams"] if s["codec_type"] == "video")

    def stream_by_tag(self, path: Path, tag: str) -> dict | None:
        return next(
            (s for s in self.json(path)["streams"] if s.get("codec_tag_string") == tag), None
        )

    def video_frames(self, path: Path) -> int:
        return int(self.video_stream(path)["nb_frames"])

    def video_duration(self, path: Path) -> float:
        """Video-stream duration.

        Prefer this over ``format.duration``: the container duration is skewed
        by AAC padding and by ``-avoid_negative_ts``, the video track is exact.
        """
        return float(self.video_stream(path)["duration"])


@pytest.fixture(scope="session")
def probe(ffprobe_bin) -> Probe:
    return Probe()


# --------------------------------------------------------------------------
# Scratch space
# --------------------------------------------------------------------------


@pytest.fixture
def render_dir(tmp_path: Path) -> Path:
    """Somewhere to write test renders.  Never inside the real library."""
    out = tmp_path / "render"
    out.mkdir()
    return out


# --------------------------------------------------------------------------
# Real-footage gates
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def gate1_clips() -> list[Path]:
    missing = [p for p in GATE1_CLIPS if not p.is_file()]
    if missing:
        pytest.skip(f"real footage not mounted: {missing[0]}")
    return GATE1_CLIPS


@pytest.fixture(scope="session")
def real_scratch(tmp_path_factory) -> Path:
    """Scratch space for the real-footage gates.

    Deliberately *outside* the library.  Nothing in this suite may write under
    ``/mnt/d/VideoMaking/GoPro/``.
    """
    d = tmp_path_factory.mktemp("o2k-real-gate")
    yield d
    shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------
# Working-directory debris guard
# --------------------------------------------------------------------------

#: A filename can only look like this if a Windows path reached something that wanted a
#: POSIX one.  Two mechanisms produce it, both measured:
#:
#: * ``open("\\\\wsl.localhost\\...")`` on ext4 -- a backslash is a legal filename
#:   character there, so the whole Windows path becomes one literal relative filename in
#:   the CWD and nothing raises;
#: * a ``.win`` path interpolated into an ffmpeg **filter** argument (invariants #19),
#:   where every backslash is eaten as a filtergraph escape and the path collapses to a
#:   relative name -- ffmpeg then exits 0.
#:
#: Either way a render can write its output somewhere entirely unintended, so the whole
#: suite watches for it rather than any one test.
_DEBRIS_MARKERS = ("\\", "wsl.localhost", "Ubuntu-22.04")


def _cwd_debris() -> set[str]:
    try:
        entries = os.listdir(os.getcwd())
    except OSError:  # pragma: no cover - defensive
        return set()
    return {e for e in entries if any(marker in e for marker in _DEBRIS_MARKERS)}


@pytest.fixture(autouse=True)
def no_windows_path_debris_in_cwd():
    """Fail any test that leaves a Windows path behind as a literal filename."""
    before = _cwd_debris()
    yield
    appeared = _cwd_debris() - before
    if appeared:
        for name in appeared:
            try:
                os.unlink(os.path.join(os.getcwd(), name))
            except OSError:  # pragma: no cover
                pass
        raise AssertionError(
            "a Windows path was used where a POSIX path was expected and created "
            f"{len(appeared)} file(s) in {os.getcwd()}: {sorted(appeared)!r}. "
            "See docs/ffmpeg-invariants.md #5 and #19."
        )

# --------------------------------------------------------------------------
# WSL availability
# --------------------------------------------------------------------------
#
# Most of this suite exercises the WSL->Windows bridge: `wslpath` translation and
# `/mnt/<drive>` paths.  On a plain Linux runner (CI) neither exists, so those tests are
# inapplicable rather than failing.  Modules that need the bridge declare
# `pytestmark = pytest.mark.requires_wsl` and are skipped here.
#
# What survives off WSL is the portable correctness core -- the timeline cut algebra,
# keyframe snapping and probe parsing -- which is the part worth guarding in CI anyway.
# The full suite is meaningful only on the target machine, where real ffmpeg and the
# real library are present.


def _wsl_available() -> bool:
    # `O2K_NO_WSL=1` forces the CI code path so it can be reproduced locally:
    #   O2K_NO_WSL=1 O2K_FFMPEG=/nonexistent O2K_FFPROBE=/nonexistent pytest
    if os.environ.get("O2K_NO_WSL"):
        return False
    return shutil.which("wslpath") is not None and Path("/mnt/c").exists()


WSL_AVAILABLE = _wsl_available()


def pytest_collection_modifyitems(config, items):
    if WSL_AVAILABLE:
        return
    skip = pytest.mark.skip(reason="requires WSL (wslpath + /mnt drives)")
    for item in items:
        if item.get_closest_marker("requires_wsl") is not None:
            item.add_marker(skip)
