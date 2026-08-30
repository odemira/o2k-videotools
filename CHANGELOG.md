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

## [0.3.0] - 2026-08-30

### Added

- **YouTube screen in the app.** Paste a URL, see chapters with their ranges, pick whole video /
  chapters / split-chapters / a time range / the last N minutes, preflight, then download with
  the same WebSocket progress and cancel the render screen uses. Reachable as tab `4`.

### Fixed

- **`plan_download()` created its destination before `preflight()` could refuse it**, so the
  `forbidden_dest` guard could never actually prevent a directory appearing inside the GoPro
  library. Destination validation now happens before anything is created, via a shared
  `validate_dest()` used by both.
- **Cancelling a job could leave it spinning forever.** The cancel route overwrote the terminal
  state with `cancelling` after the blocking cancel call returned, and a job can finish *during*
  that call. Affected renders too.
- **Cancel was a silent no-op for any job not stored in `JobRecord.job`.**
- **Corrected the cookie diagnosis.** It is not "Edge is running": verified with Edge fully
  closed, background `msedgewebview2.exe` processes hold the cookie database open and other
  Windows apps keep them alive. Closing Edge does not help; use an exported `cookies.txt`.

### Known

- YouTube is currently refusing **anonymous** requests from this machine with a bot check, even
  for public videos, having served one successfully earlier the same day. Preflight cannot
  predict it. See invariant 28.

## [0.2.0] - 2026-08-30

### Added

- **YouTube retrieval** (`o2k-yt`), the half of the tool that was specified in the plan but
  never built in 0.1.x. Whole video, a chapter, several chapters, `--split-chapters`, an
  arbitrary time range, or `--last`. Metadata is fetched once per video and cached, so chapter
  lists and range validation never touch the network again.
- Chapter ranges are derived **numerically** from the cached JSON rather than by matching
  titles, which on this channel contain emoji and `｜`.
- Cookies from Edge by default, with an offline availability probe and graceful fallback to
  anonymous, since Edge locks its cookie database while running and this app launches Edge.
- Local lossless trimming of a downloaded section, reusing `timeline.build_plan`.
- Invariants 20-27 in `docs/ffmpeg-invariants.md`, covering yt-dlp.

### Notes

- A range transfers only its own bytes: 15 s of a 2 h 19 m / 19.26 GB upload measured at
  40.9 MB (0.21 %) in 13.6 s.
- The obvious `-S "...,br,..."` selector resolves to **HLS**, and HLS with
  `--download-sections` hangs indefinitely at 0 bytes rather than downloading slowly. Formats
  are pinned to `protocol^=https` with no HLS fallback, and preflight blocks a section download
  that resolves to m3u8.
- Audio defaults to AAC 129 kbps over Opus 93 kbps, because the ranking puts bitrate ahead of
  codec. Kept deliberately: these files go into Premiere, where AAC is the safer input. Move
  `acodec` before `br` in the sort string to prefer Opus.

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

[Unreleased]: https://github.com/odemira/o2k-videotools/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/odemira/o2k-videotools/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/odemira/o2k-videotools/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/odemira/o2k-videotools/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/odemira/o2k-videotools/releases/tag/v0.1.0
