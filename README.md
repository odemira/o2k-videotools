# o2k-videotools

GoPro merge/trim and YouTube retrieval for the **Ode to Karting** channel.

Two jobs it removes:

- **Merging GoPro footage.** The camera splits recordings into ~4 GB chapters; a race day is
  many clips; every seam between stints holds dead time (grid, pit lane) you'd otherwise cut by
  hand in Premiere. This merges losslessly *and* trims the seams **in one pass**.
- **Getting footage back from YouTube.** Chapter- and time-range-scoped downloads, so a 30-second
  overtake doesn't mean re-downloading a two-hour endurance race.

## Installing

From a [GitHub release](https://github.com/odemira/o2k-videotools/releases) — download the
`.whl` and:

```bash
pip install o2k_videotools-0.1.0-py3-none-any.whl
```

Or from a checkout, for development:

```bash
pip install -e ".[dev]"
```

Either way you also need the Windows-side binaries (`ffmpeg`, `ffprobe`, `yt-dlp`), which
are found automatically at `~/scoop/shims/` and overridable with `O2K_FFMPEG`,
`O2K_FFPROBE`, `O2K_YT_DLP`.

## Running it

```bash
o2k
```

Opens as a chromeless Edge window (`msedge.exe --app=`). Useful flags:

```bash
o2k --no-browser                 # just serve; print the URL
o2k --library /mnt/d/VideoMaking/GoPro
o2k --output-root ./scratch      # send renders somewhere safe while experimenting
```

Binds `127.0.0.1` only — there is deliberately no flag to change that, because this app can
write to irreplaceable footage.

## Downloading from YouTube

```bash
o2k-yt <url> --info                      # title, duration, chapters, formats
o2k-yt <url> --chapters                  # list chapters with their ranges
o2k-yt <url>                             # whole video, max quality
o2k-yt <url> -c 3                        # just chapter 3
o2k-yt <url> --split-chapters            # every chapter as its own file
o2k-yt <url> -r 01:00:00-01:00:30        # a time range
o2k-yt <url> --last 2:00                 # the final two minutes
o2k-yt <url> -r 41:12-41:48 --dry-run    # plan and preflight only
```

A range pulls **only its own bytes**: 15 s out of a 2 h 19 m, 19.26 GB upload measured at
40.9 MB — 0.21 % of the file, in 13.6 s. That is the point of the feature; downloading two
hours for a 30-second overtake is what this exists to avoid.

Sections carry **head padding** because the demuxer seeks back to a keyframe, and the tool
always tells you what you actually got:

```
asked 01:00:00.000-01:00:15.000 (15.000s); got 17.428s starting at 00:59:57.572 (-2.428s)
```

Padding is 2-3 s at 2160p but was measured at 10 s on a 480p source. `--trim keyframe` removes
it losslessly, and **refuses** above 1.5 s rather than cutting past the moment you wanted.

Output is **MKV**, which is the opposite of the GoPro rule and deliberately so: YouTube's top
tiers are VP9/AV1 + Opus. `--mp4` remuxes losslessly but produces a `vp09` file Premiere,
QuickTime and Windows will not open.

**Authentication is the awkward part.** `--cookies-from-browser edge` effectively never works
here: background `msedgewebview2.exe` processes hold the Edge profile's cookie database open, and
other Windows apps keep them alive — verified with the Edge browser fully closed, so closing Edge
does not help. Export a `cookies.txt` and pass `--cookies-file`.

That matters more than it used to, because YouTube has started refusing **anonymous** requests
from this machine with a bot check, even for public videos. It is rate/reputation-based rather
than permanent — an anonymous download succeeded earlier the same day — but preflight cannot
predict it, so a clean preflight can still fail at extraction. The failure is loud and free: it
happens before any bytes move.

## How it decides what to merge

Sources are read from `<library>/<YYYY-MM-DD>/<Camera>/`, or from a card at `DCIM/1NNGOPRO/`.
Outputs go to `<library>/edits/`, never beside the sources.

Two levels, which are easy to conflate:

- **Chapters → clip.** `GH010481`, `GH020481`, `GH030481` are chapters 1-3 of *one* recording.
  Always merged, always contiguous. A missing chapter is a hard error, never a silent join.
- **Clips → session.** Grouped by date, camera, and a **copy signature** whose decisive field is
  the video extradata CRC32 — the only reliable test of whether a stream copy is safe. Matching
  on "same day, same resolution" is not enough: `2025-06-03` holds three formats interleaved
  clip-by-clip, two of them sharing geometry exactly.

**Session boundaries are proposed, never decided.** Your own past merges split a day at
*consecutive* clip numbers and merged *across* a numbering gap — no heuristic can infer that.
Splitting and joining are one action each.

## Trimming

Cuts are picked by dragging on a strip of real thumbnails around each seam, and are stored
**unsnapped** in the project file, so your intent survives a re-render or a swapped source.

Cuts snap to the keyframe grid (1.001 s on both cameras) at render time, and the applied
adjustment is always stated — `asked 402.00 -> cutting at 402.402 (+0.402s)`. Nothing is ever
silently moved.

Merge and trim happen in a **single ffmpeg pass** via per-entry `inpoint`/`outpoint` in the
concat script. Writing a 43 GB merge and re-cutting it would double I/O on the bottleneck device
and need intermediate space that doesn't exist.

## Telemetry

The `gpmd` GPMF track is preserved so RaceRender still works. It is mapped **only when every
member has it at the same index** — 2 clips in the library have a final chapter that lost its
telemetry track, and mapping by index there would splice `fdsc` packets into a track claiming to
be telemetry. When that happens the telemetry is dropped for the whole group and the offending
chapter is named.

`fdsc` is dropped (GoPro-internal, carries nothing RaceRender reads). `tmcd` is regenerated by
the muxer.

## Development

```bash
pytest                     # fast, hermetic, synthetic fixtures only
pytest -m real_footage     # touches the 1.2 TB library; deselected by default
```

Reproduce exactly what CI runs — no ffmpeg, no WSL:

```bash
O2K_NO_WSL=1 O2K_FFMPEG=/nonexistent O2K_FFPROBE=/nonexistent pytest -q
```

On this machine that is `344 passed`; in CI conditions `73 passed, 271 skipped`. GitHub
runners have no WSL, no Windows ffmpeg and no 1.2 TB library, so the media and path-bridge
tests self-skip. What CI guards is the portable correctness core — the timeline cut
algebra, keyframe snapping and probe parsing — plus lint and that the wheel builds with
its templates. **The full suite is only meaningful on the target machine**, so run it
before releasing; `scripts/release.sh` does.

## Versioning and releases

Semantic versioning, where the number describes risk to your footage rather than API
stability: **MAJOR** if an existing project file could render differently than before,
**MINOR** for new capability with unchanged output, **PATCH** for fixes with unchanged
output.

`src/o2k/__init__.py` holds the single source of truth; `pyproject.toml` reads it, and the
release workflow refuses to publish a tag that disagrees with it.

To cut a release: write the `## [X.Y.Z]` section in `CHANGELOG.md` first (the release body
is extracted from it), then

```bash
scripts/release.sh 0.2.0
git push origin main --follow-tags
```

Pushing the tag triggers `.github/workflows/release.yml`, which re-checks the version,
builds, and attaches the wheel and sdist to the GitHub release.

**Read [`docs/ffmpeg-invariants.md`](docs/ffmpeg-invariants.md) before touching any ffmpeg command
line.** It records 21 sections of behaviour measured on this machine, several of which contradict
standard practice — `-map 0 -copy_unknown` fails here, MKV cannot carry telemetry, an unsnapped
`inpoint` yields negative timestamps that are then *invisible* in the output, and a Windows path
inside a filter argument silently loses its backslashes. Each one is a way to quietly corrupt a
40 GB render.

Architecture notes and the settled decisions are in [`CLAUDE.md`](CLAUDE.md).
