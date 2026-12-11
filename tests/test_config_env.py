import importlib
from pathlib import Path

import pytest

import config
from config import Settings


def test_dotenv_loaded_without_overriding_real_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("FISHING_LOG_TEST_FROM_FILE=file\nFISHING_LOG_TEST_BOTH=file\n")
    monkeypatch.setenv("FISHING_LOG_TEST_BOTH", "shell")
    monkeypatch.delenv("FISHING_LOG_TEST_FROM_FILE", raising=False)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    from dotenv import load_dotenv

    load_dotenv(config.BASE_DIR / ".env", override=False)

    import os

    assert os.environ["FISHING_LOG_TEST_FROM_FILE"] == "file"
    assert os.environ["FISHING_LOG_TEST_BOTH"] == "shell"
    monkeypatch.delenv("FISHING_LOG_TEST_FROM_FILE")


def test_settings_defaults():
    s = Settings.from_env({})
    assert s.data_dir == config.BASE_DIR / "data"
    assert s.default_tz == "America/New_York"
    assert s.default_noaa_station is None
    assert s.spot_match_radius_km == 10.0
    assert (s.display_temp_unit, s.display_speed_unit,
            s.display_length_unit, s.display_weight_unit) == ("F", "mph", "in", "lb")


def test_blank_values_mean_default():
    s = Settings.from_env({"DEFAULT_TZ": "", "DEFAULT_NOAA_STATION": "  ",
                           "SPOT_MATCH_RADIUS_KM": "", "DISPLAY_TEMP_UNIT": ""})
    assert s == Settings.from_env({})


def test_settings_env_overrides(tmp_path):
    s = Settings.from_env({
        "FISHING_LOG_DATA_DIR": str(tmp_path),
        "DEFAULT_TZ": "Pacific/Honolulu",
        "DEFAULT_NOAA_STATION": "0000009",
        "SPOT_MATCH_RADIUS_KM": "2.5",
        "DISPLAY_TEMP_UNIT": "c",
        "DISPLAY_SPEED_UNIT": "KNOTS",
        "DISPLAY_LENGTH_UNIT": "cm",
        "DISPLAY_WEIGHT_UNIT": "kg",
    })
    assert s.data_dir == tmp_path
    assert s.default_tz == "Pacific/Honolulu"
    assert s.default_noaa_station == "0000009"
    assert s.spot_match_radius_km == 2.5
    assert (s.display_temp_unit, s.display_speed_unit,
            s.display_length_unit, s.display_weight_unit) == ("C", "knots", "cm", "kg")


def test_legacy_tz_variable():
    assert Settings.from_env({"FISHING_LOG_TZ": "UTC"}).default_tz == "UTC"
    assert Settings.from_env({"FISHING_LOG_TZ": "UTC",
                              "DEFAULT_TZ": "Pacific/Honolulu"}).default_tz == "Pacific/Honolulu"


@pytest.mark.parametrize("name, value", [
    ("DISPLAY_TEMP_UNIT", "K"),
    ("DISPLAY_SPEED_UNIT", "kph"),
    ("SPOT_MATCH_RADIUS_KM", "far"),
    ("SPOT_MATCH_RADIUS_KM", "-1"),
])
def test_invalid_values_rejected(name, value):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: value})


def test_module_constants_follow_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FISHING_LOG_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SPOT_MATCH_RADIUS_KM", "3")
    monkeypatch.setenv("DEFAULT_NOAA_STATION", "0000009")
    monkeypatch.setenv("DISPLAY_TEMP_UNIT", "C")
    saved = dict(vars(config))
    try:
        importlib.reload(config)
        assert config.DATA_DIR == tmp_path
        assert config.DB_PATH == tmp_path / "fishing_log.db"
        assert config.FITS_DIR == Path(tmp_path) / "fits"
        assert config.SPOT_MATCH_RADIUS_KM == 3.0
        assert config.DEFAULT_NOAA_STATION == "0000009"
        assert config.DISPLAY_TEMP_UNIT == "C"
    finally:
        # Restore the original module state for the rest of the session.
        vars(config).update(saved)


def test_recommend_thresholds():
    s = Settings.from_env({})
    assert (s.recommend_max_wind_mps, s.recommend_max_gust_mps, s.recommend_max_wave_m) == \
        (11.0, 15.0, 2.5)
    s = Settings.from_env({"RECOMMEND_MAX_GUST_MPS": "12.5", "RECOMMEND_CAUTION_WAVE_M": "1"})
    assert s.recommend_max_gust_mps == 12.5 and s.recommend_caution_wave_m == 1.0
    with pytest.raises(ValueError, match="RECOMMEND_MAX_WIND_MPS"):
        Settings.from_env({"RECOMMEND_MAX_WIND_MPS": "gale"})
