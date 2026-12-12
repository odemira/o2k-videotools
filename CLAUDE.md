# o2k-videotools

Claude specs for editing *Ode to Karting* videos. The workflow is the `/o2k-edit` skill;
`scripts/` holds the few exact steps. Design: `docs/superpowers/specs/2026-12-12-o2k-videotools-design.md`.

## Hard rules

1. Never modify or delete anything under the SD card's `DCIM/`. Outputs go to `<card>/o2k/` only.
2. Staging is `/mnt/c/Users/Pedro/AppData/Local/Temp/o2k-staging`. Never on the card. Every run
   ends with `python3 scripts/render.py clean`, success or failure.
3. Never `shell=True`. Always `subprocess.run(argv_list)`.
4. ffmpeg/ffprobe are the Windows scoop binaries (`scripts/ff.py`). WSL's apt ffmpeg is not used.
5. Python standard library only. numpy is not installed.
6. Camera is the GoPro HERO13 Black in HyperView (16:9). Other cameras and lens modes are out of scope.
7. The whole edit runs on Fable 5.2 (`claude-fable-5-2`).

## Testing

`python3 -m pytest tests/` — synthetic data only; `test_render.py` makes its own tiny clips.
