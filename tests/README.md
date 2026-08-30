# Test fixtures

The suite runs against ~2.7 MB of synthetic media, never against the 1.2 TB library.
Only tests marked `real_footage` touch `/mnt/d/VideoMaking/GoPro/`, and they are deselected by
default (`addopts = "-m 'not real_footage'"` in `pyproject.toml`).

```
pytest tests/                                   # synthetic only
pytest -m real_footage tests/                   # the gates, read-only + tmp scratch
python tests/fixtures/generate.py --force       # rebuild all fixtures
python tests/fixtures/generate.py --verify      # ffprobe report, no build
```

Fixtures are built once into `tests/fixtures/generated/` (gitignored) and cached. They rebuild
when a file goes missing, or when `generate.FIXTURE_VERSION` changes — bump it whenever the
generator's semantics move. A full build takes ~10 s; a cache hit ~0.4 s.

## How the fixtures are made

`tests/fixtures/generate.py` drives the Windows `ffmpeg.exe` for the video and audio.
`tests/fixtures/gopro_mp4.py` then splices the GoPro side tracks (`tmcd`, `gpmd`, `fdsc`) into
the `moov` by hand.

That splice is not gratuitous. ffmpeg 9.0.1 **cannot create these tracks**:

- the raw `data` demuxer yields `codec_id = none`, so `-c copy -tag:d gpmd` is rejected with
  `Tag gpmd incompatible with output codec id '0'`;
- `tmcd` and `fdsc` read back out of real footage as `codec_id = none` too — which is precisely
  why `-map 0 -c copy -copy_unknown` fails (invariant #1).

So ffmpeg muxes video + audio with `moov` last (no `+faststart`), and `add_data_tracks()` appends
a second `mdat` and rewrites the trailing `moov`. Every pre-existing chunk offset stays valid.
The `gpmd` payloads are real, walkable GPMF (`DEVC` → `DVID`/`DVNM`/`STRM` → `STMP`/`TSMP`/`SIUN`/
`SCAL`/`ACCL`) with synthetic sample values — no real telemetry is copied into the repo.

## Measured properties (verified with ffprobe, not assumed)

| Property | Fixtures | Real cameras |
|---|---|---|
| Frame rate | `60000/1001`, `time_base 1/60000` | same |
| Keyframes | exactly `0.000, 1.001, 2.002, 3.003, …` | same grid, measured deep into a 4 GB file |
| `has_b_frames` | `0` on every clip | `0` on both cameras |
| HERO13 shape | `hevc/hvc1, aac/mp4a, tmcd, gpmd` (4) | `hvc1, mp4a, tmcd, gpmd` |
| HERO8 shape | `h264/avc1, aac/mp4a, tmcd, gpmd, fdsc` (5) | `avc1, mp4a, tmcd, gpmd, fdsc` |
| `gpmd` stream | `codec_name=bin_data`, `codec_tag=gpmd`, handler `GoPro MET`, timescale 1000, one sample per 1.001 s | same |
| `-map 0 -c copy -copy_unknown` | fails: *"Could not find tag for codec none in stream #2"* | identical failure |
| MKV output with `gpmd` | fails: *"Only audio, video, and subtitles are supported for Matroska"* | identical failure |
| Off-grid `inpoint` | rebases negative (`inpoint 2.5` → first packet `-0.498`) | `inpoint 5.0` → `-0.996` |
| On-grid `inpoint` | first packet exactly `0.000000` | same |

**Deliberate differences from the real cameras**, so no test over-fits:

- Resolution is 640×360 (HERO13-shaped) / 480×270 (HERO8-shaped), not 5312×2988 / 2704×1520.
- Clips are 1–4 s, not 4–15 min. Chapter clip 0200 is 240 + 240 + 120 frames.
- Audio is a sine tone, deliberately cut ~20 ms short of the video so each chapter ends with a
  small audio *gap* like the real footage (invariant #6) rather than an overlap. It is not
  bit-continuous across a seam the way the real camera's audio re-anchoring is.
- Assert on the **video stream** duration/`nb_frames`, not `format.duration`: the container
  duration is skewed by AAC padding and `-avoid_negative_ts`. A 240+240+120 merge measures
  `nb_frames = 600`, video duration `10.010000` exactly.
- `fdsc` payload bytes are placeholders; the real track's content is opaque and unused.

## What each fixture is for

### `library/` — library-shaped discovery: `<YYYY-MM-DD>/<Camera Name>/GX<cc><nnnn>.MP4`

| Path | Mirrors |
|---|---|
| `2025-11-04/HERO13 Black 2/GX010200.MP4`, `GX020200`, `GX030200` | one clip in three chapters (240/240/120 frames). Chapter comes **first** in the name. Grouping order, seam cuts, timeline algebra. |
| `…/GX010201.MP4` | a second clip number, numerically **consecutive** with 0200 — the user has split a day here. |
| `…/GX010203.MP4` | a third clip number across a **numbering gap** (0202 absent) — the user has merged across one of these. Session boundaries are proposed, never decided. |
| `…/endurance.MP4`, `…/sprintcup.MP4` | previous merge outputs sitting beside the sources, exactly as in `2025-02-15/HERO8 BLACK 1/`. Fully playable — they must be excluded by the **filename grammar**, not by failing to open. |
| `2025-11-04/HERO8 BLACK 1/GH010414.MP4`, `GH020414.MP4` | HERO8 shape: `GH` prefix, h264, 5 streams. Both carry the **same `creation_time`** — the HERO8's broken timestamps, fixtured so a test can prove ordering never uses them. |
| `2025-11-05/HERO13 Black 2/GX010300.MP4`, `GX030300.MP4` | clip 0300 with chapter **02 missing**. Grouping must raise, not silently join 01 to 03. |
| `2025-11-06/Càmera ｜ 🚜 Two/GX010500.MP4` | a camera **folder** name with spaces, U+FF5C and an emoji. |

### `card/DCIM/100GOPRO/` — card-shaped discovery

`GX010700.MP4` + `GX020700.MP4` (two chapters), `GX010701.MP4` (second clip), `endurance.MP4`
(decoy), plus `GX010700.LRV` and `GX010700.THM` — the proxy and thumbnail a real card carries,
which must be ignored. Flat, no date folders: the date is not derivable from the path here.

### `mismatch/` — preflight negatives

Each differs from `base.MP4` in exactly one dimension, so a refusal can be attributed:

| File | Differs by |
|---|---|
| `base.MP4` | reference: hevc, 640×360, 60000/1001, 4 streams |
| `resolution.MP4` | resolution (512×288) |
| `codec.MP4` | codec (h264) |
| `framerate.MP4` | frame rate (30000/1001 — still a 1.001 s keyframe grid) |
| `streams5.MP4` | stream count (5 vs 4) — the HERO8-vs-HERO13 pair |

### `pathological/` — path handling

Video + audio only; these exist for path and concat-escaping work, not media structure.

| File | Contains |
|---|---|
| `SWS Sprints @ KIP Palmela ｜ 🚜 + 💥 = 🚀 Final B.MP4` | mirrors a file that really exists in `/mnt/d/VideoMaking/Ode to Karting/` — spaces, `@`, U+FF5C, emoji, `+`, `=` |
| `clip with spaces.MP4` | plain spaces |
| `it's a lap.MP4` | embedded `'` — ffconcat must escape it as `'\''` |
| `🥇 podium.MP4` | leading emoji |
| `dir with spaces/nested ｜ dir/GX010900.MP4` | pathological **directory** components with a GoPro-legal filename (4 streams, so it can also be rendered) |

## Using the fixtures

`tests/conftest.py` exposes a session-scoped `media` fixture with named accessors — use those,
never a hardcoded relative path, so the on-disk layout can move:

```python
def test_something(media, probe):
    assert probe.streams(media.chapters[0]) == ["hevc", "aac", "tmcd", "gpmd"]
```

Also available: `probe` (thin ffprobe wrappers — `streams`, `keyframes`, `video_stream`,
`stream_by_tag`, `video_frames`, `video_duration`), `ffmpeg_bin` / `ffprobe_bin` (skip the test
if the Windows binaries are absent), and `render_dir` (a tmp output directory).

## The suite

| File | Covers |
|---|---|
| `test_fixture_media.py` | the fixtures still mirror the real cameras, and invariants #1/#2/#3/#19 still reproduce on them |
| `test_winexec.py` | the three path representations, and the refusals that stop them being conflated |
| `test_probe.py` | probing, `CopySignature`, and `plan_stream_map`'s group-aware telemetry policy (#11) |
| `test_probecache.py` | `(win_path, size, mtime_ns)` keying, version partitioning, graceful degradation |
| `test_discover.py` | the filename grammar, the depth rule, excluded folders, duplicate-identity hard-fail (#14) |
| `test_grouping.py` | chapter contiguity, compatibility grading (#12), session split/join |
| `test_project.py` | comments survive, cuts stay unsnapped, staleness by `stat` alone |
| `test_timeline.py` | the cut algebra — the correctness core. Pure, no media, no binaries |
| `test_concat.py` | ffconcat escaping and structure (#5), verified by ffprobe over the demuxer |
| `test_keyframes.py` | snapping, and the `-read_intervals` seek-back trap (#15) against a fake ffprobe |
| `test_render.py` | the canonical command line, `prepare`, split output, partial naming |
| `test_preflight.py` | every hard block, asserted on the message the user sees |
| `test_jobs.py` | progress parsing, cancellation, verification, atomic publish, partial sweeping |
| `test_end_to_end.py` | scan → group → project → preflight → render, with the real ffmpeg |
| `test_real_footage_gates.py` | the `real_footage` gates (deselected by default) |

`tests/support.py` holds builders for the pure tests — `TimelineMember`, `MediaInfo`,
`SourceFile` and `WinPath` values for files that need not exist. Nothing in it touches a
disk or a binary.

`conftest.py` carries a suite-wide autouse guard that fails any test which leaves a
Windows path behind as a literal filename in the working directory. That happens two
ways, both measured: `open("\\\\wsl.localhost\\...")` succeeds on ext4 because a
backslash is a legal filename character there, and a `.win` path inside an ffmpeg
*filter* argument has its backslashes eaten and collapses to a relative name (#19).

Two tests are `xfail(strict=True)` and each pins a real defect rather than hiding it —
they will report an `XPASS` failure the moment the defect is fixed, which is the signal
to delete them:

- `test_keyframes.py::test_a_narrow_window_must_not_conclude_no_keyframe`
- `test_preflight.py::test_a_missing_output_directory_is_created_or_explained`

## Rules for anything added here

- Never write under `/mnt/d/VideoMaking/GoPro/`. Real-footage gates read the library and write
  only into a pytest tmp directory (`real_scratch`).
- No unmarked test may need the library present.
- Never assert on wall-clock timings — the D: drive runs 115–143 MB/s and varies.
- Verify with ffprobe before trusting a generated file. `--verify` prints measured keyframe
  positions, stream lists and `has_b_frames` for every fixture, and exits non-zero on drift.
