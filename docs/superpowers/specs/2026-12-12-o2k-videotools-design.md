# O2K Videotools — design

Date: 2026-12-12. Status: approved in conversation, awaiting written-spec review.

## Purpose

Cut the time spent turning GoPro HERO13 karting footage into a finished *Ode to Karting*
YouTube video. The user talks to Claude; Claude drives the whole edit and produces three things:
the video, the thumbnail and the description.

This repo is a set of Claude specs (one skill, brand reference files, a few scripts), not an app.
It replaces the previous `o2k-videotools` (lossless merge tool + yt-dlp front end), which was
deleted; that code remains in git history up to `v0.3.0`.

## Decisions made with the user

| Topic | Decision |
|---|---|
| Camera | GoPro HERO13 Black only, HyperView lens mode. |
| Source / destination | Sources are read from the SD card. Final outputs are written back to the card. |
| Staging | On local disk (C: has space), never on the card. Deleted at the end of every run, success or failure. |
| Sources | Never modified, never deleted. If the card lacks room for the output, stop and say so. |
| Model | The whole workflow runs on Fable 5.2 (`claude-fable-5-2`), pinned in the skill. |
| Distortion | Undo the HyperView stretch **and** the lens curvature, then crop to 16:9. Losing field of view is accepted. |
| Merge | Heats and stints of the same race go into one video. The user says which clips belong and where each pre-race ends. |
| Lap data | RaceChrono export if supplied; else GoPro GPS; else no telemetry HUD. |
| Positions | User gives the start position. Claude proposes position changes from sampled frames; the user confirms or corrects the list before render. |
| HUD content | Position, lap number, lap times (last / best). Nothing else in v1. |
| Brand | The "ODE —" Canva templates define the look. The old `*-yt-thumb` designs are ignored. |
| Thumbnail | Made in Canva from a new 16:9 ODE-style template: copy, swap photo + track logo + title, export PNG. |
| Description | Portuguese. Intro line (track, date, series), one timestamp per heat/stint start, then the user's fixed boilerplate. No overtake or best-lap timestamps. |

## Brand reference (read from Canva on 2026-12-12)

Source designs: `ODE — Capa Race Recap (template)` (`DAHTVZRCAGA`), `ODE — Capa de Reel (template)`
(`DAHTVVx6s8M`).

- Background: near-black.
- Title: wide, bold, italic, upper-case, white, with a cyan and magenta glitch offset.
- Accent: short cyan + magenta bar above the title.
- Handle: `@ode.to.karting`, small, light grey, regular sans.
- **Open item:** the title font's name was not returned by the Canva read. It is resolved in the
  first implementation task (inspect the design's elements, or ask the user) and the font file is
  stored in `brand/`. Exact hex colours are captured at the same time.

## Repo layout

```
CLAUDE.md                         hard rules (below)
.claude/skills/o2k-edit/SKILL.md  the workflow; model pinned to Fable 5.2
brand/                            brand.md (palette, font, Canva template id),
                                  description-boilerplate.md, the font file
scripts/gps.py                    GoPro GPS extraction + lap computation
scripts/lensmap.py                builds the undistortion remap, cached per resolution
scripts/hud.py                    laps + positions -> ASS subtitle file
scripts/render.py                 builds and runs the ffmpeg command, reports progress
tracks/<track>.toml               start/finish line coordinates, Canva logo asset id
races/<date>-<track>.toml         per-race record: clips, cut points, start position,
                                  confirmed position changes, laps
```

`CLAUDE.md` hard rules: never write to or delete anything under the card's `DCIM/`; staging lives
off the card and is always removed; never `shell=True`; ffmpeg/ffprobe are the Windows scoop
binaries.

## Workflow (`/o2k-edit`)

1. **Find footage.** Locate the mounted drive that has a `DCIM/` folder. List recordings grouped by
   GoPro clip number (chapters of one recording joined in order). Show the list; the user assigns
   recordings to heats/stints and gives the pre-race cut point for each. Low-res contact frames
   help the user point at the right moment.
2. **Lap data.** RaceChrono export if the user has one for this race; otherwise the GPS track from
   the GoPro's telemetry stream; otherwise skip and render without laps. With GPS, a lap is a
   crossing of the track's start/finish line, stored in `tracks/<track>.toml` the first time the
   track is used (the user confirms the line).
3. **Position changes.** Ask the start position per heat. Sample low-res frames, propose a list of
   `time, P_before -> P_after`, and let the user fix it. Nothing unconfirmed reaches the HUD.
4. **Render.** One ffmpeg pass: concat the chosen clips, trim, remap (undistort), burn in the HUD
   subtitles, encode 4K HEVC with the GPU encoder, to local staging. Copy to the card, verify
   (ffprobe reads it, duration and size match staging), delete staging.
5. **Thumbnail.** Ask for a photo. Copy the ODE 16:9 Canva template, swap photo, track logo and
   title, export PNG to the card.
6. **Description.** Write a `.txt` next to the video: intro line, heat/stint timestamps computed
   from the final timeline, boilerplate.
7. **Record.** Save `races/<date>-<track>.toml` so a re-render needs no questions.

Outputs on the card: `o2k/<date>-<track>-<series>.mp4`, `.png`, `.txt`.

## Components

- **`gps.py`** — in: source MP4 paths, start/finish line. Out: GPS samples and lap list (JSON).
  Reads the GoPro telemetry stream extracted by ffmpeg. Depends on nothing else here.
- **`lensmap.py`** — in: source resolution. Out: the two remap files ffmpeg's `remap` filter needs,
  combining un-stretch, de-fisheye and 16:9 crop in one lookup. Calibration constants are named
  values at the top of the file so they can be tuned against real footage.
- **`hud.py`** — in: lap list, confirmed position changes, heat offsets on the final timeline,
  brand values. Out: one `.ass` file. Pure text generation.
- **`render.py`** — in: clip list with trim points, remap files, `.ass` file, output path. Out: the
  staged MP4. The only script that runs ffmpeg for the final encode.

Each script is runnable alone and carries one small self-check on synthetic input.

## Failure handling

Card missing, card full, card removed during copy, or ffmpeg failure: stop, leave sources
untouched, delete staging, report plainly. Answers already given are kept in the race file so a
retry resumes without re-asking.

## Risks, proven first

Two parts are tested on one real race before the rest is built around them:

1. **Undistortion quality** — render 20 seconds through the remap and have the user judge it.
   If the result is not acceptable, revisit the distortion decision before going further.
2. **Position-change proposals** — run the proposal step on one real heat and compare against
   what the user remembers. If it is not useful, fall back to the user typing the changes; the
   HUD and race file are unaffected.

## Out of scope for v1

Speed, g-force or track-map HUD widgets; YouTube upload; other cameras or lens modes; overtake
timestamps in the description; any GUI.

## Amendments (2026-12-14, decided by the user on real footage)

- **HUD removed for now.** Laps, positions, GPS and the subtitle overlay are out of the tool
  while the user reworks the idea. The code is in git history up to commit `d805ff2`.
- **Distortion:** the fully straight correction was rejected as too cropped. The tool keeps
  about 138° across with a partial-straighten projection (`STRAIGHTEN_N = 3` in
  `scripts/lensmap.py`); the HyperView sideways stretch is still fully undone.
- **Grouping:** recordings that belong together go in one video even when they are separate
  recordings, typically everything shot on the same day (all runs of a training day). The skill
  proposes one video per day and the user confirms.
- **Card access:** the card must be in a card reader. The camera on USB is a media device with
  no path, and the cards on hand carry no GPS data.
