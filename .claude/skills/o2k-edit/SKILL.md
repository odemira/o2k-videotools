---
name: o2k-edit
description: Produce an Ode to Karting video from the GoPro SD card - group a day's recordings, merge them, cut the dead time, remove HyperView distortion, then make the thumbnail and description. Use when the user wants to edit, curate or produce a karting video.
model: claude-fable-5-2
---

# o2k-edit

You produce one finished video, its thumbnail and its description. Work through the steps in
order. Ask the user only what the steps say to ask. Read `CLAUDE.md` first: its hard rules apply
to every command here.

All commands run from the repo root. `CARD` is the card's mount point, e.g. `/mnt/e`.

There is no HUD for now (laps, positions and telemetry were removed on 2026-12-14 while the
user reworks the idea). Do not ask about lap data or positions.

## 1. Find the footage and group it by day

```bash
ls -d /mnt/*/DCIM
```

No result: ask the user to put the card in a **card reader**. The camera on USB does not work:
it shows up as a media device with no drive letter. WSL also does not see a drive inserted
after it started; ask the user to run `sudo mkdir -p /mnt/e` and `sudo mount -t drvfs E: /mnt/e`
(with their drive letter).

```bash
python3 scripts/render.py list --card CARD
```

This prints every recording grouped by the day it was shot, with its length and chapter files.

**Group by day, not by recording.** The user wants recordings that belong together in ONE
video even when they are separate recordings: all the training runs of a training day, or all
heats and stints of a race day. So propose one video per day, containing every recording of
that day in order, and ask the user to confirm or adjust: which day (or days) to edit now, any
recording to leave out (a pit-lane test, a false start), and a name for each part
("Treino 1", "Manga 2", "Stint 3"). Also ask the track, the series or kind of session, and the
video title. Never decide the grouping without showing it; the day is a proposal.

If a race file `races/<date>-<track>.toml` already exists, offer to reuse it and skip to step 4.

## 2. Cut points

For each recording, make contact sheets and read them to find where the driving starts and ends:

```bash
python3 scripts/render.py sheets --card CARD --prefix r0160 DCIM/100GOPRO/GX010160.MP4 DCIM/100GOPRO/GX020160.MP4
```

The command prints how a sheet and cell map to seconds, and uses the camera's small proxy files,
so it is quick. Use a different `--prefix` for every call. Propose `start` (a few seconds before
the kart leaves the pit or grid) and `end` (after the flag and slow-down, before the kart is
parked). Zoom in with `--start S --end E --fps 4` when you need to be precise. Tell the user
what you chose; they can give their own times instead, as seconds or `mm:ss`.

## 3. Race file

Write `races/<date>-<track>.toml`:

```toml
date = "2025-10-31"
track = "alcanede"
series = "Treino"
title = "TREINO — ALCANEDE"

[[heat]]
name = "Treino 1"
files = ["DCIM/100GOPRO/GX010160.MP4", "DCIM/100GOPRO/GX020160.MP4"]
start = 312.0
end = 1215.5

[[heat]]
name = "Treino 2"
files = ["DCIM/100GOPRO/GX010161.MP4"]
start = 12.0
end = 170.0
```

One `[[heat]]` per recording that goes in the video, in order. `files` are relative to the card.
`start` and `end` are seconds into that recording (its chapters joined).

## 4. Render

The first time for a new camera setup, show a preview and get a yes:

```bash
python3 scripts/render.py render --card CARD races/2025-10-31-alcanede.toml --preview 600
```

`--preview N` renders 20 seconds of the first heat only, starting N seconds into its recording.
Tell the user the Windows path of the preview (`C:\Users\Pedro\AppData\Local\Temp\o2k-staging\preview.mp4`).

Then the real render. It is slow (about 3.5 hours per hour of video on this machine): tell the
user the estimate, run it in the background, and report progress now and then. Send its output
to a file; never print ffmpeg's progress lines into the conversation.

```bash
python3 scripts/render.py render --card CARD races/2025-10-31-alcanede.toml
```

```bash
python3 scripts/render.py finish --card CARD races/2025-10-31-alcanede.toml
```

`finish` prints the video's path on the card.

## 5. Thumbnail

If `canva_thumb_template` in `brand/brand.toml` is empty, skip this step and tell the user the
thumbnail template does not exist yet.

Ask the user for a photo. In Canva: copy the design whose id is `canva_thumb_template`, upload
the photo and put it in the photo frame, set the title text to the race file's `title`, place
the track's logo (`canva_logo` in `tracks/<track>.toml`; if missing, search the user's Canva
uploads for the track name, confirm with them and save the id). Export as PNG, download it to
`CARD/o2k/<same name as the video>.png`, and show it to the user.

## 6. Description

```bash
python3 scripts/race.py chapters races/2025-10-31-alcanede.toml
```

Write `CARD/o2k/<same name>.txt`, in Portuguese: one intro line with track, date and series; a
blank line; the chapter lines exactly as printed; a blank line; `brand/description-boilerplate.md`
verbatim.

## 7. Clean up - always

```bash
python3 scripts/render.py clean
```

Run this at the end of every run, including when something failed or the user stopped. Then
commit the race file, and tell the user the files on the card.

## If something fails

Stop. Do not touch `DCIM/`. Report the command's message in plain words. The race file keeps the
answers so far, so a retry starts at the step that failed. Run step 7 before ending.

One exception: when `finish` fails, do NOT clean. The staged render took hours. Tell the user
what `finish` said, wait for them to fix it (free space, remount the card), and run `finish`
again. Clean only after `finish` succeeds or the user says to give up on this render.
