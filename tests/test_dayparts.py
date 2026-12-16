# -*- coding: utf-8 -*-
"""Время суток в тексте прогноза.

Слоты 06:00 09:00 12:00 15:00 18:00 21:00 должны звучать актуально:
до 17:00 — «Сегодня днём», 17:00–21:00 — «Сегодня вечером», после 21:00 —
только «Ночью». Окно дня/вечера начинается с текущего часа, а не с 9:00.
"""
import datetime

import pytest

import weather

DAY = datetime.date(2026, 12, 16)


def _now(hour, minute=0):
    return datetime.datetime.combine(DAY, datetime.time(hour, minute))


def _data():
    tomorrow = DAY + datetime.timedelta(days=1)
    times, temps = [], []
    for d in (DAY, tomorrow):
        for h in range(24):
            times.append(datetime.datetime.combine(d, datetime.time(h)).isoformat())
            temps.append(float(h))
    hourly = {
        "time": times,
        "temperature_2m": temps,
        "weather_code": [0] * len(times),
        "wind_speed_10m": [2] * len(times),
        "relative_humidity_2m": [80] * len(times),
        "pressure_msl": [760] * len(times),
    }
    daily = {
        "time": [DAY.isoformat(), tomorrow.isoformat()],
        "temperature_2m_min": [1, 2],
        "temperature_2m_max": [10, 11],
        "weather_code": [0, 0],
    }
    return {
        "source": "Open-Meteo",
        "current": {"temperature_2m": 5},
        "hourly": hourly,
        "daily": daily,
    }


def _texts(now):
    return [s for _, s in weather.build_text(_data(), now=now)]


@pytest.mark.parametrize("hour,expected", [
    (6, "Сегодня днём"),
    (9, "Сегодня днём"),
    (12, "Сегодня днём"),
    (15, "Сегодня днём"),
    (18, "Сегодня вечером"),
])
def test_schedule_slots_have_current_daypart(hour, expected):
    texts = _texts(_now(hour))
    assert any(s.startswith(expected) for s in texts)
    if expected == "Сегодня вечером":
        assert not any(s.startswith("Сегодня днём") for s in texts)
    else:
        assert not any(s.startswith("Сегодня вечером") for s in texts)


def test_17_is_already_evening():
    texts = _texts(_now(17))
    assert any(s.startswith("Сегодня вечером") for s in texts)
    assert not any(s.startswith("Сегодня днём") for s in texts)


def test_21_has_only_night_no_stale_day():
    texts = _texts(_now(21))
    assert any(s.startswith("Ночью") for s in texts)
    assert not any(s.startswith("Сегодня днём") for s in texts)
    assert not any(s.startswith("Сегодня вечером") for s in texts)


def test_day_and_evening_windows_start_at_current_hour():
    texts = _texts(_now(12))
    assert any(s.startswith(
        "Сегодня днём %s" % weather._temp_range(12, 18)) for s in texts)
    texts = _texts(_now(15))
    assert any(s.startswith(
        "Сегодня днём %s" % weather._temp_range(15, 18)) for s in texts)
    texts = _texts(_now(18))
    assert any(s.startswith(
        "Сегодня вечером %s" % weather._temp_range(18, 20)) for s in texts)


def test_morning_slot_forecasts_day_and_upcoming_night():
    texts = _texts(_now(6))
    assert any(s.startswith("Сегодня днём") for s in texts)
    assert any(s.startswith("Ночью") for s in texts)
