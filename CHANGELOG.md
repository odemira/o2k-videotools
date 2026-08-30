# Changelog

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning is [semantic](https://semver.org/): `MAJOR.MINOR.PATCH`.

Because this is a personal tool rather than a library, the version communicates risk to
the footage, not API stability:

- **MAJOR** — a change to how footage is grouped, cut or muxed, where an existing project
  file could render differently than before.
- **MINOR** — new capability, no change to existing render output.
- **PATCH** — fixes and internals, no change to existing render output.

## [Unreleased]

## [0.1.1] - 2026-08-30

### Fixed

- **Renders defaulted to the wrong drive once installed.** `--output-root` fell back to
  `<repo>/scratch` whenever that directory existed, which was a development guard against
  writing into the library. An editable install still sees the repo, so a real 40 GB merge
  would have landed silently on the WSL VM disk instead of `D:`, where the footage lives
  and where the free space was checked. The default is now the library root, matching the
  settled decision that outputs go to `<library>/edits/`. Pass `--output-root` or set
  `O2K_OUTPUT_ROOT` to send renders somewhere disposable while experimenting.

## [0.1.0] - 2026-08-30

First release. Merges and trims GoPro footage losslessly in a single pass, with a
terminal-styled local web UI.

### Added

- **Discovery** for both source shapes: the imported `<library>/<date>/<camera>/` tree and
  a raw card at `DCIM/1NNGOPRO/`. Ordering is by `(date, camera, clip, chapter)` — never
  by `creation_time`, which is broken on the HERO8.
- **Grouping** at two levels: chapters into a clip (always, contiguous, a gap is fatal),
  and clips into a proposed session keyed on a copy signature whose decisive field is the
  video extradata CRC32. Session boundaries are proposed, never decided.
- **Single-pass merge and trim** via per-entry `inpoint`/`outpoint` in the concat script,
  so a 43 GB merge is not written and then re-cut.
- **Seam picker**: real thumbnail strips around each merge point, cached, with timestamps
  resolved from actual keyframes rather than an assumed cadence.
- **Telemetry preservation**: `gpmd` is mapped only when every member has it at the same
  index, and dropped group-wide with the offending chapter named when they disagree.
- **Preflight**: 15 hard-blocking checks — free space, copy compatibility, stream layout,
  chapter contiguity, keyframe-resolved in-points, output collision.
- **Jobs**: progress from `out_time_us`, byte-driven ETA, `q`-based cancellation leaving a
  valid shorter file, atomic publish, stale-partial sweeping.
- **Local web UI** on `127.0.0.1`, launched as a chromeless Edge window.
- `docs/ffmpeg-invariants.md` — 21 sections of ffmpeg behaviour measured against the real
  footage, several of which contradict standard practice.

### Fixed

Both found by the test suite before any real render, and both would have been silent:

- Preflight hard-blocked the first render into the configured `edits/` folder, because
  `os.access(W_OK)` is `False` for a directory that does not exist yet.
- `keyframes.snap_up` treated a backward ffprobe seek as end-of-stream, so the guard
  written to prevent the invariant-15 mis-cut was itself causing it.

### Known limitations

- Card mode is written and unit-tested but **unverified against a real SD card** — none
  was available. See the checklist in the plan for what to confirm on first insert.
- RaceRender's tolerance of the preserved `gpmd` track is confirmed only at the container
  level.
- CI runs the portable subset only (73 tests). The media and WSL-bridge tests are
  meaningful solely on the target machine.

[Unreleased]: https://github.com/odemira/o2k-videotools/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/odemira/o2k-videotools/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/odemira/o2k-videotools/releases/tag/v0.1.0
