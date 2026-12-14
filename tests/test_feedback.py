# -*- coding: utf-8 -*-
"""Обратная связь о ходе синтеза: этапы, попытки Edge TTS, переход на резерв.

Заказчик видел бесконечное «крутит и крутит» и не понимал, что программа
работает. Теперь ядро сообщает этапы и номера попыток, а интерфейс показывает
их в прогресс-баре. Edge TTS остаётся приоритетным и повторяется до успеха.
"""
import sys
import types

import weather


def test_run_reports_stages_and_source(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(weather, "PROGRESS_HOOK", events.append)
    monkeypatch.setattr(weather, "LAST_RESULT", {})
    monkeypatch.setattr(weather, "LOG_FILE", str(tmp_path / "weather.log"))
    monkeypatch.setattr(
        weather, "fetch_weather",
        lambda: {"source": "Open-Meteo"})
    monkeypatch.setattr(weather, "build_text", lambda data: [(0, "Текст.")])
    monkeypatch.setattr(weather, "voice_budget", lambda: 30.5)
    monkeypatch.setattr(
        weather, "fit",
        lambda pri, target, chain=None: str(tmp_path / "voice.wav"))
    monkeypatch.setattr(weather, "mix", lambda voice, out_file=None: None)
    monkeypatch.setattr(weather, "duration", lambda path: 1.0)

    weather.run(out_file=str(tmp_path / "ПОГОДА.wav"))

    assert events == [
        "Получаю прогноз погоды…",
        "Данные получены, формирую текст…",
        "Текст готов, синтезирую голос…",
    ]
    log_text = (tmp_path / "weather.log").read_text(encoding="utf-8")
    assert "[источник] Open-Meteo" in log_text


def test_synthesize_reports_fallback(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(weather, "PROGRESS_HOOK", events.append)
    monkeypatch.setattr(weather, "LAST_RESULT", {})
    monkeypatch.setattr(weather, "synth_edge", lambda sentences, mp3: False)
    monkeypatch.setattr(weather, "shorten_pauses", lambda path: path)

    def fake_piper(sentences, wav):
        with open(wav, "wb") as fh:
            fh.write(b"RIFF0000WAVE")
        return True

    monkeypatch.setattr(weather, "synth_piper", fake_piper)

    wav = weather.synthesize(["Текст"], chain=["Edge TTS", "Piper"])

    assert wav.endswith("voice.wav")
    assert weather.LAST_RESULT["used"] == "Piper"
    assert weather.LAST_RESULT["skipped"] == ["Edge TTS"]
    assert "Синтез речи: Edge TTS…" in events
    assert "Edge TTS не сработал — пробую следующий…" in events
    assert "Синтез речи: Piper…" in events
    assert events[-1] == "Голос получен: Piper"


def test_edge_reports_attempt_number(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(weather, "PROGRESS_HOOK", events.append)
    monkeypatch.setattr(weather, "EDGE_VOICES", ["ru-RU-DmitryNeural"])

    class FakeCommunicate:
        def __init__(self, text, voice):
            self.text = text
            self.voice = voice

        async def save(self, path):
            with open(path, "wb") as fh:
                fh.write(b"ID3" + b"0" * 16)

    fake_edge = types.ModuleType("edge_tts")
    fake_edge.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge)

    mp3 = tmp_path / "voice.mp3"
    assert weather.synth_edge(["Текст"], str(mp3)) is True
    assert events == ["Edge TTS: Дмитрий, попытка 1 из 6…"]
