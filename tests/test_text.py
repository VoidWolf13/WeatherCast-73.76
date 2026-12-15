# -*- coding: utf-8 -*-
"""Текст прогноза: согласование числительных в ночном блоке.

Найдено на сборке 0.27.1: при одиночной ночной температуре звучало
«Ночью минус два градусов» вместо «минус два градуса».
"""
import datetime

import weather


def test_night_single_temperature_word():
    today = datetime.date.today()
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
    pri = weather.build_text(data)
    night = [s for _, s in pri if s.startswith("Ночью")]
    assert night == ["Ночью минус два градуса, ясно."]
