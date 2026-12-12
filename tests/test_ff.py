import ff


def test_win_gives_forward_slash_windows_path():
    assert ff.win("/mnt/c/Users") == "C:/Users"
