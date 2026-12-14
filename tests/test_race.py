import pytest

import race

HEAT1 = {"name": "Treino 1", "start": 100.0, "end": 400.0}
HEAT2 = {"name": "Treino 2", "start": 20.0, "end": 80.0}


def test_chapters_are_on_the_final_videos_timeline():
    assert race.chapters({"heat": [HEAT1, HEAT2]}) == ["0:00 Treino 1", "5:00 Treino 2"]
    first = {"name": "Stint 1", "start": 0.0, "end": 3725.0}
    second = {"name": "Stint 2", "start": 0.0, "end": 10.0}
    assert race.chapters({"heat": [first, second]}) == ["0:00 Stint 1", "1:02:05 Stint 2"]


def test_load_rejects_a_heat_that_ends_before_it_starts(tmp_path):
    p = tmp_path / "r.toml"
    p.write_text('[[heat]]\nname = "x"\nfiles = []\nstart = 50.0\nend = 10.0\n')
    with pytest.raises(SystemExit):
        race.load(p)
