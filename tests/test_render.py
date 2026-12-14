import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

import ff
import render

WIN_TMP = Path("/mnt/c/Users/Pedro/AppData/Local/Temp")
HEATS = [{"start": 10.0, "end": 20.5}, {"start": 0.0, "end": 5.0}]


def test_segments_pick_the_chapters_a_cut_touches(tmp_path, monkeypatch):
    lengths = {"a.mp4": 100.0, "b.mp4": 100.0, "c.mp4": 50.0}
    monkeypatch.setattr(render, "duration", lambda p: lengths[p.name])
    files = ["a.mp4", "b.mp4", "c.mp4"]
    assert render.segments(tmp_path, files, 150.0, 220.0) == [(tmp_path / "b.mp4", 50.0, 100.0), (tmp_path / "c.mp4", 0.0, 20.0)]
    assert render.segments(tmp_path, files, 10.0, 20.0) == [(tmp_path / "a.mp4", 10.0, 20.0)]
    assert render.segments(tmp_path, files, 100.0, 200.0) == [(tmp_path / "b.mp4", 0.0, 100.0)]


def test_render_argv_seeks_each_file_directly():
    """-ss on a concat list decodes from the start (162 s to reach 120 s on real footage)."""
    argv = render.render_argv([("E:/a.MP4", 10.0, 20.5), ("E:/b.MP4", 0.0, 5.0)], "libx265", ["-crf", "22"])
    assert "concat" not in argv[:argv.index("-filter_complex")]
    i = argv.index("-ss")
    assert argv[i:i + 6] == ["-ss", "10.0", "-to", "20.5", "-i", "E:/a.MP4"] and argv[i - 2:i] == ["-hwaccel", "d3d11va"]
    graph = argv[argv.index("-filter_complex") + 1]
    assert graph == (
        "[0:v:0][0:a:0][1:v:0][1:a:0]concat=n=2:v=1:a=1[cv][ca];[cv]format=yuv444p[c4];"
        "[c4][2:v][3:v]remap,format=yuv420p[v]"
    )
    assert argv[-1] == "out.mp4" and "libx265" in argv


def test_sheets_read_the_cameras_small_proxy_when_it_is_there(tmp_path):
    """Sheets of a 188 s 4K clip took 203 s; from its GL*.LRV proxy, 15 s."""
    (tmp_path / "GX010163.MP4").touch()
    (tmp_path / "GX020163.MP4").touch()
    (tmp_path / "GL010163.LRV").touch()
    assert render.proxy(tmp_path / "GX010163.MP4") == tmp_path / "GL010163.LRV"
    assert render.proxy(tmp_path / "GX020163.MP4") == tmp_path / "GX020163.MP4"


def test_finish_leaves_nothing_behind_when_the_copy_cannot_be_verified(tmp_path, monkeypatch):
    """A truncated <name>.mp4 left on the card would block the retry and pass for the video."""
    (tmp_path / "DCIM").mkdir()
    staged = tmp_path / "out.mp4"
    staged.write_bytes(b"render")

    def broken(path):
        raise subprocess.CalledProcessError(1, "ffprobe")

    monkeypatch.setattr(render, "duration", broken)
    with pytest.raises(subprocess.CalledProcessError):
        render.finish(staged, tmp_path / "o2k", "race")
    assert list((tmp_path / "o2k").iterdir()) == [] and staged.exists()


def test_finish_refuses_a_folder_that_is_not_the_card(tmp_path):
    """/mnt/e can be an empty leftover folder when the card is not mounted."""
    staged = tmp_path / "out.mp4"
    staged.write_bytes(b"render")
    with pytest.raises(SystemExit, match="DCIM"):
        render.finish(staged, tmp_path / "o2k", "race")
    assert not (tmp_path / "o2k").exists()


def test_cuts_must_lie_inside_the_recording(tmp_path, monkeypatch):
    """An end past the footage shifted every later heat's HUD and chapter time."""
    monkeypatch.setattr(render, "duration", lambda p: 100.0)
    ok = {"name": "ok", "files": ["a.mp4", "b.mp4"], "start": 50.0, "end": 200.0}
    render.check_cuts(tmp_path, [ok])
    for start, end in ((50.0, 300.0), (250.0, 260.0), (-1.0, 20.0)):
        with pytest.raises(SystemExit, match="Manga 1"):
            render.check_cuts(tmp_path, [ok, dict(ok, name="Manga 1", start=start, end=end)])


def test_a_preview_never_takes_the_final_renders_name():
    """finish copies out.mp4; a preview written there would land on the card as the video."""
    argv = render.render_argv([("E:/a.MP4", 0.0, 20.0)], "libx265", [], out="preview.mp4")
    assert argv[-1] == "preview.mp4"


def test_out_name():
    assert render.out_name({"date": "2026-12-06", "track": "Braga", "series": "Gold Cup"}) == "2026-12-06-braga-gold-cup"


def test_finish_refuses_to_overwrite(tmp_path):
    staged = tmp_path / "out.mp4"
    staged.write_bytes(b"new")
    (tmp_path / "DCIM").mkdir()
    out_dir = tmp_path / "o2k"
    out_dir.mkdir()
    (out_dir / "race.mp4").write_bytes(b"old")
    with pytest.raises(SystemExit):
        render.finish(staged, out_dir, "race")
    assert (out_dir / "race.mp4").read_bytes() == b"old" and staged.exists()


def test_check_sources_rejects_mixed_shapes(tmp_path, monkeypatch):
    shapes = {"a.mp4": (3840, 2160, "60000/1001"), "b.mp4": (3840, 2160, "30000/1001")}
    monkeypatch.setattr(render, "video_shape", lambda p: shapes[p.name])
    with pytest.raises(SystemExit, match="differ"):
        render.check_sources(tmp_path, [{"files": ["a.mp4"]}, {"files": ["b.mp4"]}])


def test_check_sources_rejects_non_hyperview(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "video_shape", lambda p: (4000, 3000, "30/1"))
    with pytest.raises(SystemExit, match="16:9"):
        render.check_sources(tmp_path, [{"files": ["a.mp4"]}])


def clip(path, seconds):
    subprocess.run(
        [ff.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=d={seconds}:s=640x360:r=30",
         "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx265", "-x265-params", "log-level=error",
         "-g", "30", "-c:a", "aac", "-shortest", path.name],
        cwd=path.parent, check=True,
    )


def test_end_to_end_on_synthetic_clips(monkeypatch):
    """Two heats (one of two chapters) through the real ffmpeg graph, onto a fake card."""
    root = WIN_TMP / f"o2k-test-{uuid.uuid4().hex[:8]}"
    card, staging = root / "card", root / "staging"
    dcim = card / "DCIM" / "100GOPRO"
    dcim.mkdir(parents=True)
    monkeypatch.setattr(render, "STAGING", staging)
    try:
        for name in ("GX010001.MP4", "GX020001.MP4", "GX010002.MP4"):
            clip(dcim / name, 4)
        race = {
            "date": "2026-12-06", "track": "test", "series": "gold",
            "heat": [
                {"name": "Manga 1", "files": ["DCIM/100GOPRO/GX010001.MP4", "DCIM/100GOPRO/GX020001.MP4"],
                 "start": 2.5, "end": 6.5},
                {"name": "Manga 2", "files": ["DCIM/100GOPRO/GX010002.MP4"], "start": 1.0, "end": 3.0},
            ],
        }
        segs = render.stage(race, card, out_size=(320, 180))
        assert sorted(p.name for p in staging.iterdir()) == ["xmap.pgm", "ymap.pgm"]
        enc, args = render.pick_encoder()
        subprocess.run(render.render_argv(segs, enc, args), cwd=staging, check=True)
        dst = render.finish(staging / "out.mp4", card / "o2k", render.out_name(race))
        assert dst == card / "o2k" / "2026-12-06-test-gold.mp4"
        assert abs(ff.duration(dst) - 6.0) < 0.1
        video = next(s for s in ff.probe(dst)["streams"] if s["codec_type"] == "video")
        assert (video["width"], video["height"], video["codec_name"]) == (320, 180, "hevc")
        assert sorted(p.name for p in dcim.iterdir()) == ["GX010001.MP4", "GX010002.MP4", "GX020001.MP4"]
        render.clean()
        assert not staging.exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_recordings_are_grouped_by_day_then_recording_with_chapters_in_order(tmp_path):
    """A training day is several recordings; the user wants them offered as one video."""
    import os
    d = tmp_path / "DCIM" / "100GOPRO"
    d.mkdir(parents=True)
    day1, day2 = 1761912000, 1763121600  # 2025-10-31 12:00 UTC, 2025-11-14 12:00 UTC
    for name, when in (("GX020160.MP4", day1 + 600), ("GX010160.MP4", day1), ("GX010161.MP4", day1 + 3600),
                       ("GX010182.MP4", day2), ("GL010182.LRV", day2), ("GX010182.THM", day2), ("notes.MP4", day2)):
        (d / name).touch()
        os.utime(d / name, (when, when))
    assert render.recordings(tmp_path) == {
        "2025-10-31": {"0160": ["DCIM/100GOPRO/GX010160.MP4", "DCIM/100GOPRO/GX020160.MP4"],
                       "0161": ["DCIM/100GOPRO/GX010161.MP4"]},
        "2025-11-14": {"0182": ["DCIM/100GOPRO/GX010182.MP4"]},
    }
