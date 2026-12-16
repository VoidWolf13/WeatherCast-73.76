# -*- coding: utf-8 -*-
"""Текст прогноза: согласование числительных в ночном блоке.

Найдено на сборке 0.27.1: при одиночной ночной температуре звучало
«Ночью минус два градусов» вместо «минус два градуса».
"""
import datetime

import weather


def test_night_single_temperature_word():
    today = weather._today_msk()
    tomorrow = today + datetime.timedelta(days=1)
    times = [datetime.datetime.combine(today, datetime.time(h)).isoformat()
             for h in (21, 22, 23)]
    times += [datetime.datetime.combine(tomorrow, datetime.time(h)).isoformat()
              for h in range(0, 7)]
    n = len(times)
    hourly = {
        "time": times,
        "temperature_2m": [-2] * n,
        "weather_code": [0] * n,
        "relative_humidity_2m": [80] * n,
        "pressure_msl": [760] * n,
    }
    data = {
        "source": "Open-Meteo",
        "current": {"temperature_2m": -2},
        "hourly": hourly,
        "daily": {},
    }
    pri = weather.build_text(data, now=datetime.datetime.combine(today, datetime.time(21)))
    night = [s for _, s in pri if s.startswith("Ночью")]
    assert night == ["Ночью минус два градуса, ясно."]


def _day_hours(day, h0, h1, temps, codes=None):
    n = h1 - h0
    return {
        "time": [datetime.datetime.combine(day, datetime.time(h)).isoformat()
                 for h in range(h0, h1)],
        "temperature_2m": temps if isinstance(temps, list) else [temps] * n,
        "weather_code": codes if isinstance(codes, list) else [codes or 0] * n,
    }


def test_minus_zero_is_not_said():
    assert weather._temp(-0.4) == "ноль"
    pri = weather.build_text({
        "source": "Open-Meteo",
        "current": {"temperature_2m": -0.4},
        "hourly": {}, "daily": {},
    })
    assert "минус ноль" not in pri[0][1]
    assert "ноль градусов" in pri[0][1]


def test_thousands_are_declined():
    assert weather.num_word(3000) == "три тысячи"
    assert weather.num_word(4000) == "четыре тысячи"
    assert weather.num_word(21000) == "двадцать одна тысяча"
    assert weather.num_word(22000) == "двадцать две тысячи"
    assert weather.num_gen(100) == "ста"
    assert weather.num_gen(250) == "двухсот пятидесяти"


def test_source_is_announced_without_current_temperature():
    today = weather._today_msk()
    hourly = _day_hours(today, 9, 19, 5)
    data = {"source": "met.no", "current": {}, "hourly": hourly, "daily": {}}
    pri = weather.build_text(
        data, now=datetime.datetime.combine(today, datetime.time(10)))
    assert pri[0][1].startswith("По данным метеосервиса met.no, в Ростове сегодня днём")


def test_tomorrow_is_looked_up_by_msk_date_not_by_index():
    today = weather._today_msk()
    tomorrow = today + datetime.timedelta(days=1)
    hourly = _day_hours(today, 9, 19, 5)
    h2 = _day_hours(tomorrow, 9, 19, 7)
    hourly["time"] += h2["time"]
    hourly["temperature_2m"] += h2["temperature_2m"]
    hourly["weather_code"] += h2["weather_code"]
    daily = {
        "time": [today.strftime("%Y-%m-%d"), tomorrow.strftime("%Y-%m-%d")],
        "temperature_2m_min": [3, 6],
        "temperature_2m_max": [6, 9],
        "weather_code": [0, 1],
    }
    pri = weather.build_text({"source": "Open-Meteo",
                              "current": {"temperature_2m": 5},
                              "hourly": hourly, "daily": daily},
                             now=datetime.datetime.combine(today, datetime.time(10)))
    assert any(s.startswith("Завтра") for _, s in pri)


def test_drizzle_does_not_add_rain_tomorrow():
    today = weather._today_msk()
    tomorrow = today + datetime.timedelta(days=1)
    hourly = _day_hours(tomorrow, 9, 19, 5, 51)
    daily = {
        "time": [today.strftime("%Y-%m-%d"), tomorrow.strftime("%Y-%m-%d")],
        "temperature_2m_min": [3, 4],
        "temperature_2m_max": [6, 7],
        "weather_code": [0, 51],
    }
    pri = weather.build_text({"source": "Open-Meteo",
                              "current": {"temperature_2m": 5},
                              "hourly": hourly, "daily": daily},
                             now=datetime.datetime.combine(today, datetime.time(10)))
    text = " ".join(s for _, s in pri)
    assert "морось" in text
    assert "Возможен дождь" not in text


def test_hours_skip_broken_timestamps_and_use_base_date():
    day = weather._today_msk()
    hourly = {
        "time": ["не дата",
                 datetime.datetime.combine(day, datetime.time(10)).isoformat(),
                 None],
        "temperature_2m": [1, 2, 3],
    }
    assert weather._hours(hourly, 0, 9, 19, base=day) == [1]


def test_partial_data_does_not_crash_build_text():
    day = weather._today_msk()
    data = {
        "source": "Open-Meteo",
        "current": None,
        "hourly": _day_hours(day, 9, 19, [None, 1, 2, 3, 4, 5, 6, 7, 8, 9]),
        "daily": None,
    }
    pri = weather.build_text(
        data, now=datetime.datetime.combine(day, datetime.time(10)))
    assert pri and "По данным метеосервиса Open-Meteo" in pri[0][1]
