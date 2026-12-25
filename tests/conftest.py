"""Shared fixtures. Tests must never touch the user's real ~/.tv_cast directory."""

import pytest

from tv_cast import casting, config, conversion, rio, youtube


@pytest.fixture(autouse=True)
def isolated_state(tmp_path_factory, monkeypatch):
    """Redirect config and caches to a temp dir and restore global state afterwards."""
    home = tmp_path_factory.mktemp("tv_cast_home")
    monkeypatch.setattr(config, "CONFIG_DIR", str(home))
    monkeypatch.setattr(config, "CONFIG_FILE", str(home / "config.json"))
    monkeypatch.setattr(conversion, "HLS_CACHE_DIR", str(home / "hls_cache"))
    for module in (conversion, rio):
        monkeypatch.setattr(module, "IMAGE_CACHE_DIR", str(home / "image_videos"))
    for module in (conversion, youtube):
        monkeypatch.setattr(module, "YOUTUBE_CACHE_DIR", str(home / "youtube"))
    monkeypatch.setitem(config._state, "current_device", None)
    monkeypatch.setitem(config._state, "discovered_devices", [])
    monkeypatch.setattr(casting, "_active_playback_control_url", None)
