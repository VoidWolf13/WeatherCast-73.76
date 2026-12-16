# -*- coding: utf-8 -*-
"""Обратная связь о ходе синтеза: этапы, попытки Edge TTS, переход на резерв.

Заказчик видел бесконечное «крутит и крутит» и не понимал, что программа
работает. Теперь ядро сообщает этапы и номера попыток, а интерфейс показывает
их в прогресс-баре. Edge TTS остаётся приоритетным и повторяется до успеха.
"""
import asyncio
import os
import sys
import tempfile
import threading
import types

import pytest

import weather


@pytest.fixture(autouse=True)
def _cleanup_synth_temps():
    """synthesize() создаёт wtts_out_* в /tmp; тесты не должны их копить."""
    yield
    weather.cleanup_tmp()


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
    def fake_mix(voice, out_file=None):
        with open(out_file, "wb") as fh:
            fh.write(b"RIFF0000WAVE")

    monkeypatch.setattr(weather, "mix", fake_mix)
    monkeypatch.setattr(weather, "duration", lambda path: 1.0)
    monkeypatch.setattr(weather, "verify_output", lambda path: 35.0)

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
    assert events == ["Edge TTS: Дмитрий, попытка 1 из 3…"]
    # Голос должен попасть в модульный LAST_VOICE, иначе синтез запишет «—»
    # и калибровка Edge возьмёт средний сдвиг вместо сдвига выбранного голоса.
    assert weather.LAST_VOICE == "ru-RU-DmitryNeural"


def test_synthesize_falls_back_when_conversion_fails(monkeypatch):
    """Битый mp3 от Edge — сбой движка, а не остановка цепочки."""
    monkeypatch.setattr(weather, "LAST_RESULT", {})
    monkeypatch.setattr(weather, "PROGRESS_HOOK", lambda *_: None)

    def fake_edge(sentences, mp3):
        open(mp3, "wb").write(b"not-an-mp3")
        return True

    def fake_gtts(sentences, mp3):
        open(mp3, "wb").write(b"fake-gtts")
        return True

    calls = []

    def fake_to_wav(src, dst):
        calls.append(src)
        if len(calls) == 1:
            raise RuntimeError("ffmpeg: invalid data")
        open(dst, "wb").write(b"RIFF0000WAVE")

    monkeypatch.setattr(weather, "synth_edge", fake_edge)
    monkeypatch.setattr(weather, "synth_gtts", fake_gtts)
    monkeypatch.setattr(weather, "to_wav", fake_to_wav)
    monkeypatch.setattr(weather, "_atempo", lambda p, f: p)
    monkeypatch.setattr(weather, "shorten_pauses", lambda p: p)

    wav = weather.synthesize(["Текст"], chain=["Edge TTS", "gTTS"])
    assert os.path.isfile(wav)
    assert weather.LAST_RESULT["used"] == "gTTS"
    assert weather.LAST_RESULT["skipped"] == ["Edge TTS"]
    assert len(calls) == 2


def test_gtts_receives_timeout(monkeypatch, tmp_path):
    captured = {}

    class FakeGTTS:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def save(self, path):
            open(path, "wb").write(b"ID3" + b"0" * 16)

    fake_mod = types.ModuleType("gtts")
    fake_mod.gTTS = FakeGTTS
    monkeypatch.setitem(sys.modules, "gtts", fake_mod)
    assert weather.synth_gtts(["Текст"], str(tmp_path / "voice.mp3")) is True
    assert captured["timeout"] == weather.GTTS_TIMEOUT_S


def test_piper_receives_timeout(monkeypatch, tmp_path):
    captured = {}
    out = tmp_path / "voice.wav"

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        idx = cmd.index("--output_file")
        open(cmd[idx + 1], "wb").write(b"RIFF0000WAVE")
        return types.SimpleNamespace(returncode=0, stderr=b"", stdout=b"")

    monkeypatch.setattr(weather, "_tool", lambda name: "piper")
    monkeypatch.setattr(weather, "resolve_piper_model", lambda m: "model.onnx")
    monkeypatch.setattr(weather.subprocess, "run", fake_run)
    assert weather.synth_piper(["Текст"], str(out)) is True
    assert captured.get("timeout") == weather.PIPER_TIMEOUT_S


def test_edge_cancel_interrupts_await(monkeypatch):
    weather.reset_cancel()

    async def slow():
        await asyncio.sleep(10)

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.call_later(0.15, weather.request_cancel)
        with pytest.raises(weather.Cancelled):
            await weather._cancelable_await(slow())

    try:
        asyncio.run(scenario())
    finally:
        weather.reset_cancel()


def test_run_cleans_temp_dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(weather, "fetch_weather",
                        lambda: {"source": "Open-Meteo",
                                 "current": {"temperature_2m": 5},
                                 "hourly": {}, "daily": {}})
    monkeypatch.setattr(weather, "build_text", lambda data: [(0, "Текст.")])
    monkeypatch.setattr(weather, "voice_budget", lambda: 20.0)
    monkeypatch.setattr(weather, "duration", lambda p: 1.0)
    monkeypatch.setattr(weather, "verify_output", lambda p: 35.0)

    created = []

    def fake_fit(pri, target, chain=None):
        d = tempfile.mkdtemp(prefix="wtts_out_")
        created.append(d)
        weather._TMP_DIRS.append(d)
        p = os.path.join(d, "voice.wav")
        open(p, "wb").write(b"RIFF0000WAVE")
        return p

    def fake_mix(voice, out_file=None):
        open(out_file, "wb").write(b"RIFF0000WAVE")

    monkeypatch.setattr(weather, "fit", fake_fit)
    monkeypatch.setattr(weather, "mix", fake_mix)

    weather.run(out_file=str(tmp_path / "ПОГОДА.wav"))
    assert created and not os.path.exists(created[0])


def test_run_rejects_empty_forecast(monkeypatch, tmp_path):
    monkeypatch.setattr(weather, "fetch_weather", lambda: {"source": "Open-Meteo"})
    monkeypatch.setattr(weather, "build_text", lambda data: [])
    monkeypatch.setattr(weather, "voice_budget", lambda: 30.5)
    with pytest.raises(RuntimeError, match="пустые данные"):
        weather.run(out_file=str(tmp_path / "ПОГОДА.wav"))


def test_selftest_ok_requires_sentences(monkeypatch):
    monkeypatch.setattr(weather.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=0,
                                                              stdout="", stderr=""))
    monkeypatch.setattr(weather, "fetch_weather", lambda: {"source": "Open-Meteo"})
    monkeypatch.setattr(weather, "build_text", lambda data: [])
    monkeypatch.setattr(weather, "synthesize", lambda sentences, chain=None: "voice.wav")
    res = weather.selftest()
    assert res["sentences"] == 0
    assert res["ok"] is False


def test_synth_edge_cancel_is_not_swallowed(monkeypatch, tmp_path):
    class FakeCommunicate:
        def __init__(self, text, voice):
            pass

        async def save(self, path):
            await asyncio.sleep(8)

    fake = types.ModuleType("edge_tts")
    fake.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake)
    monkeypatch.setattr(weather, "EDGE_VOICES", ["ru-RU-DmitryNeural"])
    timer = threading.Timer(0.2, weather.request_cancel)
    timer.start()
    try:
        with pytest.raises(weather.Cancelled):
            weather.synth_edge(["Текст"], str(tmp_path / "voice.mp3"))
    finally:
        timer.cancel()
        weather.reset_cancel()


def test_edge_never_substitutes_voice_and_uses_cooldown(monkeypatch, tmp_path):
    """Выбран только Дмитрий: Светлану не пробуем; после серии неудач — пауза."""
    calls = []

    class FailingCommunicate:
        def __init__(self, text, voice):
            calls.append(voice)

        async def save(self, path):
            raise RuntimeError("NoAudioReceived")

    fake = types.ModuleType("edge_tts")
    fake.Communicate = FailingCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake)
    monkeypatch.setattr(weather, "EDGE_VOICES", ["ru-RU-DmitryNeural"])
    monkeypatch.setattr(weather, "EDGE_TRIES", 2)
    monkeypatch.setattr(weather, "EDGE_MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr(weather, "EDGE_RETRY_BASE_S", 0.0)
    monkeypatch.setattr(weather, "EDGE_FAIL_COOLDOWN_S", 60.0)
    monkeypatch.setattr(weather, "PROGRESS_HOOK", lambda *_: None)
    monkeypatch.setattr(weather, "LOG_HOOK", None)

    assert weather.synth_edge(["Текст"], str(tmp_path / "voice.mp3")) is False
    assert calls == ["ru-RU-DmitryNeural", "ru-RU-DmitryNeural"]
    assert "ru-RU-SvetlanaNeural" not in calls

    # Следующий запуск в пределах паузы не делает новых запросов.
    assert weather.synth_edge(["Текст"], str(tmp_path / "voice.mp3")) is False
    assert calls == ["ru-RU-DmitryNeural", "ru-RU-DmitryNeural"]
    assert weather.LAST_VOICE is None
