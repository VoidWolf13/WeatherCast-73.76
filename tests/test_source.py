# -*- coding: utf-8 -*-
"""Источник данных в эфире и ровная длительность фона.

Заказчик просил называть реальный источник прогноза в начале текста, а файл
должен быть ровно 35 секунд. Здесь проверяются оба контракта: подпись
Open-Meteo / met.no и фактическая длина фоновой дорожки.
"""
import wave

import pytest

import weather


@pytest.mark.parametrize("source", ["Open-Meteo", "met.no"])
def test_build_text_starts_with_real_source(source):
    data = {
        "source": source,
        "current": {"temperature_2m": 11},
        "hourly": {}, "daily": {},
    }
    pri = weather.build_text(data)
    assert pri[0] == (
        0, "По данным %s, в Ростове сейчас одиннадцать градусов." % source)


def test_build_text_without_source_keeps_old_wording():
    pri = weather.build_text({
        "current": {"temperature_2m": 11}, "hourly": {}, "daily": {},
    })
    assert pri[0] == (0, "В Ростове сейчас одиннадцать градусов.")


def test_fetch_weather_marks_openmeteo(monkeypatch):
    monkeypatch.setattr(
        weather, "_fetch_openmeteo",
        lambda: {"current": {}, "hourly": {}, "daily": {}})
    monkeypatch.setattr(
        weather, "_fetch_metno",
        lambda: pytest.fail("met.no не должен вызываться, пока жив Open-Meteo"))
    data = weather.fetch_weather()
    assert data["source"] == "Open-Meteo"


def test_fetch_weather_marks_metno_on_fallback(monkeypatch):
    def broken_openmeteo():
        raise RuntimeError("Open-Meteo недоступен")

    monkeypatch.setattr(weather, "_fetch_openmeteo", broken_openmeteo)
    monkeypatch.setattr(
        weather, "_fetch_metno",
        lambda: {"current": {}, "hourly": {}, "daily": {}})
    data = weather.fetch_weather()
    assert data["source"] == "met.no"


def test_background_is_exactly_35_seconds():
    with wave.open(weather.BG_FILE, "rb") as w:
        duration = w.getnframes() / float(w.getframerate())
    assert duration == pytest.approx(35.0, abs=1e-6)
