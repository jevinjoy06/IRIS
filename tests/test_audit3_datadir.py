from hub import paths


def test_lock_down_only_in_production_posix(tmp_path, monkeypatch):
    env = {"IRIS_HOME": str(tmp_path / "d")}
    monkeypatch.setattr(paths.sys, "platform", "linux")
    assert paths.lock_down_data_dir(env) is True
    assert (tmp_path / "d").is_dir()
    assert paths.lock_down_data_dir({}) is False  # dev checkout: untouched


def test_windows_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(paths.sys, "platform", "win32")
    assert paths.lock_down_data_dir({"IRIS_HOME": str(tmp_path / "w")}) is False
