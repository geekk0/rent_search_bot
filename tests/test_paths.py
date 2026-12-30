from pathlib import Path

from app import paths


def test_state_lives_next_to_the_scrapers_unless_a_data_dir_is_configured(monkeypatch):
    monkeypatch.setattr(paths.settings, "data_dir", "")
    assert paths.data_path("rent_bot_userbot") == Path(paths.__file__).parent / "scrapers" / "rent_bot_userbot"
    monkeypatch.setattr(paths.settings, "data_dir", "/data")
    assert paths.data_path("rent_bot_userbot") == Path("/data/rent_bot_userbot")
