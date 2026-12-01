"""Unit tests for pipeline.derive_metrics (pure functions, no I/O)."""

import builtins
import sys
from datetime import datetime, timedelta, timezone

import pytest

from pipeline import derive_metrics as dm

UTC = timezone.utc


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.fixture
def block_import(monkeypatch):
    """Make ``import <name>`` raise ImportError inside the code under test."""

    def install(name: str):
        real_import = builtins.__import__

        def fake_import(mod, *args, **kwargs):
            if mod == name or mod.startswith(name + "."):
                raise ImportError(f"blocked {mod}")
            return real_import(mod, *args, **kwargs)

        monkeypatch.delitem(sys.modules, name, raising=False)
        monkeypatch.setattr(builtins, "__import__", fake_import)

    return install


# ---------------------------------------------------------------------------
# pressure_trend
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "now, before, expected",
    [
        (1015.0, 1013.0, "rising"),
        (1011.0, 1013.0, "falling"),
        (1013.0, 1013.0, "stable"),
        (1013.5, 1013.0, "stable"),
        (1012.5, 1013.0, "stable"),
        # Exactly +/-1.0 hPa is still "stable" (strict inequality).
        (1014.0, 1013.0, "stable"),
        (1012.0, 1013.0, "stable"),
        # Just past the threshold.
        (1014.01, 1013.0, "rising"),
        (1011.99, 1013.0, "falling"),
        (1030.0, 990.0, "rising"),
    ],
)
def test_pressure_trend(now, before, expected):
    assert dm.pressure_trend(now, before) == expected


# ---------------------------------------------------------------------------
# weather_category
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cloud, precip, expected",
    [
        (0, 0.0, "sunny"),
        (39.9, 0.0, "sunny"),
        (40, 0.0, "partly_cloudy"),
        (79.9, 0.0, "partly_cloudy"),
        (80, 0.0, "overcast"),
        (100, 0.0, "overcast"),
        # Precipitation threshold is strictly > 0.5 mm.
        (100, 0.5, "overcast"),
        (0, 0.5, "sunny"),
        (0, 0.51, "rain"),
        # Rain wins regardless of cloud cover.
        (0, 10.0, "rain"),
        (100, 10.0, "rain"),
    ],
)
def test_weather_category(cloud, precip, expected):
    assert dm.weather_category(cloud, precip) == expected


# ---------------------------------------------------------------------------
# tide_phase
# ---------------------------------------------------------------------------

@pytest.fixture
def tide_events():
    """A realistic semi-diurnal day (Sewells Point, 2024-06-15)."""
    return [
        {"time": utc(2024, 6, 15, 2, 35), "type": "L", "height_m": 0.19},
        {"time": utc(2024, 6, 15, 8, 17), "type": "H", "height_m": 0.61},
        {"time": utc(2024, 6, 15, 14, 35), "type": "L", "height_m": 0.15},
        {"time": utc(2024, 6, 15, 21, 1), "type": "H", "height_m": 0.71},
    ]


def test_tide_phase_no_events():
    assert dm.tide_phase([], utc(2024, 6, 15, 12)) == ("rising", None, None)


def test_tide_phase_after_low_is_rising(tide_events):
    # 05:00 -> last event L@02:35, next H@08:17 (197 min), next L@14:35 (575 min)
    assert dm.tide_phase(tide_events, utc(2024, 6, 15, 5, 0)) == ("rising", 197, 575)


def test_tide_phase_after_high_is_falling(tide_events):
    # 10:00 -> last event H@08:17, next L@14:35 (275 min), next H@21:01 (661 min)
    assert dm.tide_phase(tide_events, utc(2024, 6, 15, 10, 0)) == ("falling", 661, 275)


def test_tide_phase_before_all_events_defaults_rising(tide_events):
    phase, to_high, to_low = dm.tide_phase(tide_events, utc(2024, 6, 15, 0, 0))
    assert phase == "rising"
    assert to_high == 8 * 60 + 17
    assert to_low == 2 * 60 + 35


def test_tide_phase_after_all_events(tide_events):
    # Last event is H -> falling; nothing in the future.
    assert dm.tide_phase(tide_events, utc(2024, 6, 15, 23, 0)) == ("falling", None, None)


def test_tide_phase_event_exactly_at_midpoint_counts_as_past(tide_events):
    # H at 08:17 == midpoint -> it is the "last" event, so falling,
    # and the next high is the 21:01 one.
    phase, to_high, to_low = dm.tide_phase(tide_events, utc(2024, 6, 15, 8, 17))
    assert phase == "falling"
    assert to_high == (21 * 60 + 1) - (8 * 60 + 17)
    assert to_low == (14 * 60 + 35) - (8 * 60 + 17)


def test_tide_phase_unsorted_input(tide_events):
    shuffled = [tide_events[2], tide_events[0], tide_events[3], tide_events[1]]
    assert dm.tide_phase(shuffled, utc(2024, 6, 15, 10, 0)) == dm.tide_phase(
        tide_events, utc(2024, 6, 15, 10, 0)
    )


def test_tide_phase_naive_midpoint_treated_as_utc(tide_events):
    assert dm.tide_phase(tide_events, datetime(2024, 6, 15, 10, 0)) == (
        "falling",
        661,
        275,
    )


def test_tide_phase_all_naive_events_treated_as_utc(tide_events):
    naive = [{**e, "time": e["time"].replace(tzinfo=None)} for e in tide_events]
    assert dm.tide_phase(naive, utc(2024, 6, 15, 10, 0)) == ("falling", 661, 275)


def test_tide_phase_non_utc_aware_midpoint(tide_events):
    est = timezone(timedelta(hours=-5))
    # 05:00 EST == 10:00 UTC
    midpoint = datetime(2024, 6, 15, 5, 0, tzinfo=est)
    assert dm.tide_phase(tide_events, midpoint) == ("falling", 661, 275)


def test_tide_phase_non_utc_aware_events(tide_events):
    est = timezone(timedelta(hours=-5))
    events = [{**e, "time": e["time"].astimezone(est)} for e in tide_events]
    assert dm.tide_phase(events, utc(2024, 6, 15, 10, 0)) == ("falling", 661, 275)


def test_tide_phase_only_highs(tide_events):
    highs = [e for e in tide_events if e["type"] == "H"]
    assert dm.tide_phase(highs, utc(2024, 6, 15, 10, 0)) == ("falling", 661, None)


def test_tide_phase_truncates_partial_minutes(tide_events):
    # 10:00:30 -> 14:35 is 274.5 min, truncated toward zero by int().
    _, _, to_low = dm.tide_phase(tide_events, utc(2024, 6, 15, 10, 0, 30))
    assert to_low == 274


def test_tide_phase_does_not_mutate_input(tide_events):
    before = [dict(e) for e in tide_events]
    dm.tide_phase(list(reversed(tide_events)), utc(2024, 6, 15, 10, 0))
    assert tide_events == before


@pytest.mark.xfail(
    raises=TypeError,
    strict=True,
    reason="Bug: events are sorted before tz normalisation, so mixing naive and "
    "aware event times raises TypeError instead of treating naive as UTC.",
)
def test_tide_phase_mixed_naive_and_aware_events(tide_events):
    mixed = [dict(e) for e in tide_events]
    mixed[0]["time"] = mixed[0]["time"].replace(tzinfo=None)
    assert dm.tide_phase(mixed, utc(2024, 6, 15, 10, 0)) == ("falling", 661, 275)


# ---------------------------------------------------------------------------
# tide_type
# ---------------------------------------------------------------------------
# Jan 2024 moon phases (UTC): new 2024-01-11 11:57, full 2024-01-25 17:54,
# previous full 2023-12-27 00:33. tide_type uses 00:00 UTC of the given date.

@pytest.mark.parametrize(
    "day, expected",
    [
        (datetime(2024, 1, 11), "spring"),  # new moon day
        (datetime(2024, 1, 10), "spring"),  # ~1.5 days before new
        (datetime(2024, 1, 13), "spring"),  # ~1.5 days after new
        (datetime(2024, 1, 14), "neap"),    # ~2.5 days after new
        (datetime(2024, 1, 18), "neap"),    # first quarter
        (datetime(2024, 1, 25), "spring"),  # full moon day
        (datetime(2024, 1, 4), "neap"),     # last quarter
    ],
)
def test_tide_type(day, expected):
    assert dm.tide_type(day) == expected


def test_tide_type_ignores_time_of_day():
    assert dm.tide_type(utc(2024, 1, 14, 0, 0)) == dm.tide_type(utc(2024, 1, 14, 23, 59))


def test_tide_type_without_ephem_defaults_to_neap(block_import):
    block_import("ephem")
    assert dm.tide_type(datetime(2024, 1, 11)) == "neap"


# ---------------------------------------------------------------------------
# sun_phase
# ---------------------------------------------------------------------------

SUNRISE = utc(2024, 6, 15, 10, 0)
SOLAR_NOON = utc(2024, 6, 15, 17, 0)
SUNSET = utc(2024, 6, 16, 0, 0)


@pytest.mark.parametrize(
    "midpoint, expected",
    [
        (SUNRISE - timedelta(hours=3), "pre-dawn"),
        (SUNRISE - timedelta(minutes=31), "pre-dawn"),
        (SUNRISE - timedelta(minutes=30), "dawn"),  # boundary inclusive
        (SUNRISE, "dawn"),
        (SUNRISE + timedelta(minutes=29), "dawn"),
        (SUNRISE + timedelta(minutes=30), "morning"),
        (SOLAR_NOON - timedelta(hours=2, minutes=1), "morning"),
        (SOLAR_NOON - timedelta(hours=2), "afternoon"),
        (SOLAR_NOON + timedelta(hours=2), "afternoon"),
        (SUNSET - timedelta(hours=2, minutes=1), "afternoon"),
        (SUNSET - timedelta(hours=2), "dusk"),
        (SUNSET, "dusk"),
        (SUNSET + timedelta(minutes=29), "dusk"),
        (SUNSET + timedelta(minutes=30), "night"),
        (SUNSET + timedelta(hours=4), "night"),
    ],
)
def test_sun_phase(midpoint, expected):
    assert dm.sun_phase(SUNRISE, SUNSET, SOLAR_NOON, midpoint) == expected


def test_sun_phase_naive_inputs_treated_as_utc():
    naive = [d.replace(tzinfo=None) for d in (SUNRISE, SUNSET, SOLAR_NOON)]
    assert dm.sun_phase(*naive, datetime(2024, 6, 15, 13, 0)) == "morning"


def test_sun_phase_mixed_timezones():
    est = timezone(timedelta(hours=-5))
    # 08:00 EST == 13:00 UTC -> morning
    assert dm.sun_phase(SUNRISE, SUNSET, SOLAR_NOON, datetime(2024, 6, 15, 8, 0, tzinfo=est)) == "morning"


def test_sun_phase_from_recorded_api_response(load_fixture):
    """Wire the recorded sunrise-sunset.org response straight into sun_phase."""
    results = load_fixture("sunrise_sunset")["results"]
    sr, ss, sn = (
        datetime.fromisoformat(results[k]) for k in ("sunrise", "sunset", "solar_noon")
    )
    # Sunrise 09:45 UTC; 06:00 local EDT == 10:00 UTC -> dawn
    assert dm.sun_phase(sr, ss, sn, utc(2024, 6, 15, 10, 0)) == "dawn"
    assert dm.sun_phase(sr, ss, sn, utc(2024, 6, 15, 3, 0)) == "pre-dawn"


@pytest.mark.xfail(
    strict=True,
    reason="Suspected bug: 'afternoon' starts 2h *before* solar noon "
    "(mp < solar_noon - 2h is the morning cutoff), so late morning is "
    "labelled 'afternoon'.",
)
def test_sun_phase_late_morning_is_morning():
    one_hour_before_noon = SOLAR_NOON - timedelta(hours=1)
    assert dm.sun_phase(SUNRISE, SUNSET, SOLAR_NOON, one_hour_before_noon) == "morning"


# ---------------------------------------------------------------------------
# wind_cardinal
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "degrees, expected",
    [
        (0, "N"),
        (45, "NE"),
        (90, "E"),
        (135, "SE"),
        (180, "S"),
        (225, "SW"),
        (270, "W"),
        (315, "NW"),
        (360, "N"),
        (10, "N"),
        (22.4, "N"),
        (22.6, "NE"),
        (350, "N"),
        (337.4, "NW"),
        (337.6, "N"),
        (200, "S"),
        (250, "W"),
        # Out-of-range inputs wrap around.
        (-45, "NW"),
        (-10, "N"),
        (405, "NE"),
        (720, "N"),
    ],
)
def test_wind_cardinal(degrees, expected):
    assert dm.wind_cardinal(degrees) == expected


@pytest.mark.xfail(
    strict=True,
    reason="Bug: round() uses banker's rounding, so exact sector boundaries "
    "(22.5, 112.5, 202.5, 292.5) round down while 67.5, 157.5, ... round up.",
)
@pytest.mark.parametrize("degrees, expected", [(22.5, "NE"), (112.5, "SE"), (202.5, "SW"), (292.5, "NW")])
def test_wind_cardinal_boundaries_round_consistently(degrees, expected):
    # 67.5 -> "E", 157.5 -> "S" etc. (round half up); the other half should match.
    assert dm.wind_cardinal(degrees) == expected


# ---------------------------------------------------------------------------
# get_timezone
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "lat, lon, expected",
    [
        (37.0, -76.3, "America/New_York"),   # Chesapeake Bay
        (24.7, -81.1, "America/New_York"),   # Florida Keys
        (41.8, -70.1, "America/New_York"),   # Cape Cod
        (51.5, -0.12, "Europe/London"),
    ],
)
def test_get_timezone(lat, lon, expected):
    assert dm.get_timezone(lat, lon) == expected


def test_get_timezone_open_ocean_returns_valid_zone():
    # timezonefinder >= 6 covers oceans with Etc/GMT±N zones.
    tz = dm.get_timezone(27.5, -90.5)  # Gulf of Mexico
    assert tz.startswith("Etc/GMT") or "/" in tz


def test_get_timezone_falls_back_to_utc_when_lookup_fails(monkeypatch):
    import timezonefinder

    class NoMatch:
        def timezone_at(self, *, lat, lng):
            return None

    monkeypatch.setattr(timezonefinder, "TimezoneFinder", NoMatch)
    assert dm.get_timezone(0.0, 0.0) == "UTC"


def test_get_timezone_without_timezonefinder(block_import):
    block_import("timezonefinder")
    assert dm.get_timezone(37.0, -76.3) == "UTC"
