---
name: o2k-edit
description: Produce an Ode to Karting race video from the GoPro SD card - merge heats and stints, cut the pre-race, remove HyperView distortion, add the HUD, then make the thumbnail and description. Use when the user wants to edit, curate or produce a karting video.
model: claude-fable-5-2
---

# o2k-edit

You produce one finished race video, its thumbnail and its description. Work through the
steps in order. Ask the user only what the steps say to ask. Read `CLAUDE.md` first: its hard
rules apply to every command here.

All commands run from the repo root. `CARD` is the card's mount point, e.g. `/mnt/g`.

## 1. Find the footage

```bash
ls -d /mnt/*/DCIM
```

No result: ask the user to insert the card. WSL does not see a drive inserted after it started;
if they say it is in, ask them to run `sudo mount -t drvfs G: /mnt/g` (with their drive letter).

List `CARD/DCIM/*/G[HX]*.MP4`. A name is `GX` + 2-digit chapter + 4-digit recording number:
`GX010081`, `GX020081` are chapters 1 and 2 of recording 0081. Group by recording number, order
chapters within it. Get each file's length with
`python3 -c "import sys; sys.path.insert(0,'scripts'); import ff; print(ff.duration(sys.argv[1]))" FILE`,
show the user each recording with its total length, and ask which recordings are which heat or stint of the race, in order, plus the
race's date, track, series and video title.

If a race file `races/<date>-<track>.toml` already exists, offer to reuse it and skip to step 5.

## 2. Cut points

For each heat, make contact sheets and read them to find where the race starts and ends:

```bash
python3 scripts/render.py sheets --card CARD --prefix h0 DCIM/100GOPRO/GX010081.MP4 DCIM/100GOPRO/GX020081.MP4
```

The command prints how a sheet and cell map to seconds. Propose `start` (a few seconds before
the kart leaves the grid or pit) and `end` (after the chequered flag and slow-down). Zoom in
with `--start S --end E --fps 4` when you need to be precise. Tell the user what you chose and
why; they can give their own times instead, as seconds or `mm:ss`.

## 3. Lap data

Ask: "Do you have a RaceChrono session for this race?"

- **Yes:** read the export they give you and take the lap times from it. Ask for (or find on the
  sheets) the recording time of the first start/finish crossing in each heat. `laps` is that time
  followed by the running total of the lap times.
- **No:** use the GoPro's GPS. If `tracks/<track>.toml` has no `line`, ask the user for a moment
  the kart crosses start/finish at speed (or find one on the sheets), then:

  ```bash
  python3 scripts/gps.py line --at 330.2 CARD/DCIM/100GOPRO/GX010081.MP4 CARD/DCIM/100GOPRO/GX020081.MP4
  ```

  Save the printed `line = [...]` in `tracks/<track>.toml`. Then, per heat:

  ```bash
  python3 scripts/gps.py laps --line 38.70010,-9.09955,38.69990,-9.09955 CARD/DCIM/100GOPRO/GX010081.MP4 CARD/DCIM/100GOPRO/GX020081.MP4
  ```

  The JSON list is that heat's `laps`. Show the user the lap times (differences) as a sanity
  check. Exit code 3 means no GPS fix: tell the user and carry on with no laps for that heat.

## 4. Position changes

Ask the start position of each heat. Then propose position changes:

1. Read the 1 fps sheets for the kept part of the heat. Look for a kart ahead that gets closer
   and disappears past the edge of the frame (an overtake: position improves by one), and for a
   kart that appears from the edge and pulls ahead (being overtaken: position worsens by one).
2. For each candidate, make a 4 fps sheet of the ten seconds around it and confirm or drop it.
3. Show the user a list: time on the recording as `mm:ss`, what you saw, and the position
   before and after. Say plainly that passes from behind are easy to miss.
4. Apply their corrections. Only what they confirm goes in the race file.

## 5. Race file

Write `races/<date>-<track>.toml`:

```toml
date = "2026-12-06"
track = "braga"
series = "Gold"
title = "GOLD — BRAGA"

[[heat]]
name = "Manga 1"
files = ["DCIM/100GOPRO/GX010081.MP4", "DCIM/100GOPRO/GX020081.MP4"]
start = 312.0
end = 1215.5
start_position = 5
laps = [330.2, 385.9]

[[heat.position_change]]
t = 420.0
position = 4
```

`files` are relative to the card. All times are seconds into the heat's joined recording.
`start_position`, `laps` and `position_change` are optional.

## 6. Render

First time on a new track or after changing `scripts/lensmap.py`, show a preview and get a yes:

```bash
python3 scripts/render.py render --card CARD races/2026-12-06-braga.toml --preview 600
```

`--preview N` renders 20 seconds of the first heat only, starting N seconds into its recording.
Tell the user the Windows path of the preview (`C:\Users\Pedro\AppData\Local\Temp\o2k-staging\preview.mp4`).

Then the real render, in the background, reporting progress now and then:

```bash
python3 scripts/render.py render --card CARD races/2026-12-06-braga.toml
```

```bash
python3 scripts/render.py finish --card CARD races/2026-12-06-braga.toml
```

`finish` prints the video's path on the card. If it stops because the card is full or the name
exists, tell the user, let them fix it, and run `finish` again. The staged render is still there.

## 7. Thumbnail

If `canva_thumb_template` in `brand/brand.toml` is empty, skip this step and tell the user the
thumbnail template does not exist yet.

Ask the user for a photo. In Canva: copy the design whose id is `canva_thumb_template` in
`brand/brand.toml`, upload the photo and put it in the photo frame, set the title text to the
race file's `title`, place the track's logo (`canva_logo` in `tracks/<track>.toml`; if missing,
search the user's Canva uploads for the track name, confirm with them and save the id). Export as
PNG, download it to `CARD/o2k/<same name as the video>.png`, and show it to the user.

## 8. Description

```bash
python3 scripts/hud.py chapters races/2026-12-06-braga.toml
```

Write `CARD/o2k/<same name>.txt`, in Portuguese: one intro line with track, date and series; a
blank line; the chapter lines exactly as printed; a blank line; `brand/description-boilerplate.md`
verbatim.

## 9. Clean up - always

```bash
python3 scripts/render.py clean
```

Run this at the end of every run, including when something failed or the user stopped. Then
commit the race file and any new track file, and tell the user the three files on the card.

## If something fails

Stop. Do not touch `DCIM/`. Report the command's message in plain words. The race file keeps the
answers so far, so a retry starts at the step that failed. Run step 9 before ending.

One exception: when `finish` fails, do NOT clean. The staged render took hours. Tell the user
what `finish` said, wait for them to fix it (free space, remount the card), and run `finish`
again. Clean only after `finish` succeeds or the user says to give up on this render.
