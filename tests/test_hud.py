import pytest

import hud

BRAND = {"font_name": "Test Font", "cyan": "#00FFFF", "magenta": "#FF00FF"}
HEAT1 = {
    "name": "Manga 1", "start": 100.0, "end": 400.0, "start_position": 5,
    "laps": [110.0, 170.0, 228.5, 450.0],
    "position_change": [{"t": 150.0, "position": 4}, {"t": 999.0, "position": 1}],
}
HEAT2 = {"name": "Manga 2", "start": 20.0, "end": 80.0}


def test_states_follow_laps_and_positions_and_ignore_what_is_outside():
    assert hud.states(HEAT1) == [
        (100.0, 110.0, 5, None, None, None),
        (110.0, 150.0, 5, 1, None, None),
        (150.0, 170.0, 4, 1, None, None),
        (170.0, 228.5, 4, 2, 60.0, 60.0),
        (228.5, 400.0, 4, 3, 58.5, 58.5),
    ]


def test_lap_number_disappears_after_the_last_crossing():
    heat = {"name": "x", "start": 0.0, "end": 300.0, "laps": [110.0, 170.0]}
    assert hud.states(heat)[-1] == (170.0, 300.0, None, None, 60.0, 60.0)


def test_heat_without_telemetry_has_no_events():
    text = hud.ass({"heat": [HEAT2]}, BRAND)
    assert "Dialogue" not in text and "Style: Big,Test Font," in text


def test_ass_times_are_on_the_final_timeline():
    text = hud.ass({"heat": [HEAT2, HEAT1]}, BRAND)
    assert "Dialogue: 0,0:01:00.00,0:01:10.00,Big,,0,0,0,,P5" in text
    assert r"Dialogue: 0,0:02:10.00,0:03:08.50,Small,,0,0,0,,VOLTA 2\NÚLTIMA 1:00.000\NMELHOR 1:00.000" in text
    assert "&H00FFFF00" in text and "&H00FF00FF" in text


def test_chapters():
    assert hud.chapters({"heat": [HEAT1, HEAT2]}) == ["0:00 Manga 1", "5:00 Manga 2"]
    long = {"name": "Stint 2", "start": 0.0, "end": 10.0}
    first = {"name": "Stint 1", "start": 0.0, "end": 3725.0}
    assert hud.chapters({"heat": [first, long]}) == ["0:00 Stint 1", "1:02:05 Stint 2"]


def test_load_rejects_a_heat_that_ends_before_it_starts(tmp_path):
    p = tmp_path / "r.toml"
    p.write_text('[[heat]]\nname = "x"\nfiles = []\nstart = 50.0\nend = 10.0\n')
    with pytest.raises(SystemExit):
        hud.load(p)
