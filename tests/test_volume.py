# -*- coding: utf-8 -*-
"""Громкость голоса по синтезаторам.

100 % — целевая громкость: активный RMS первых 4 с сырого фона (−8,71 dBFS).
Движки и голоса калибруются базовым сдвигом; 50–200 % — диапазон.
Проверяем: дефолты, чтение конфига, множитель с калибровкой, голос в
результате синтеза и страховочный лимитер в миксе.
"""
import array
import math
import os
import types
import wave

import pytest

import weather


@pytest.fixture(autouse=True)
def isolated_volume_state(monkeypatch):
    monkeypatch.setattr(weather, "VOICE", weather.VOICE)
    monkeypatch.setattr(weather, "EDGE_VOICES", list(weather.EDGE_VOICES))
    monkeypatch.setattr(weather, "PIPER_MODEL", weather.PIPER_MODEL)
    monkeypatch.setattr(weather, "SYNTH_VOLUME", dict(weather.SYNTH_VOLUME))
    monkeypatch.setattr(weather, "LAST_RESULT", {})


def test_defaults_are_all_100():
    assert weather.DEFAULT_SYNTH_VOLUME == {
        "Edge TTS": 100, "gTTS": 100, "Piper": 100}


def test_clamp_volume():
    assert weather.clamp_volume("150") == 150
    assert weather.clamp_volume(999) == 200
    assert weather.clamp_volume(0) == 50
    assert weather.clamp_volume("abc") == 100
    assert weather.clamp_volume(None) == 100


def test_apply_config_reads_volumes(tmp_path):
    cfg = {
        "out_file": str(tmp_path / "x.wav"),
        "synth": [
            {"name": "Edge TTS", "enabled": True, "voice": "", "volume": 150},
            {"name": "gTTS", "enabled": False, "voice": "", "volume": 80},
            {"name": "Piper", "enabled": True, "voice": ""},
        ],
    }
    out, chain = weather.apply_config(cfg)
    assert out == str(tmp_path / "x.wav")
    assert chain == ["Edge TTS", "Piper"]
    assert weather.SYNTH_VOLUME == {
        "Edge TTS": 150, "gTTS": 80, "Piper": 100}


def test_apply_config_old_config_uses_100():
    weather.SYNTH_VOLUME["Edge TTS"] = 170
    weather.apply_config({"synth": [
        {"name": "Edge TTS", "enabled": True, "voice": ""}]})
    assert weather.SYNTH_VOLUME == weather.DEFAULT_SYNTH_VOLUME


def test_apply_config_without_synth_resets_volumes():
    weather.SYNTH_VOLUME["Edge TTS"] = 170
    weather.apply_config({"out_file": "x.wav"})
    assert weather.SYNTH_VOLUME == weather.DEFAULT_SYNTH_VOLUME


@pytest.mark.parametrize("used,voice,percent,expected", [
    ("Edge TTS", "ru-RU-DmitryNeural", 100, 3.3768),
    ("Edge TTS", "ru-RU-SvetlanaNeural", 100, 3.6475),
    ("gTTS", "gTTS", 80, 2.3994),
    ("Piper", "ru_RU-denis-medium.onnx", 140, 3.8118),
    ("Piper", "ru_RU-ruslan-medium.onnx", 100, 3.4874),
    ("неизвестный", "", 100, 1.0),
])
def test_voice_gain_uses_engine_volume(used, voice, percent, expected):
    weather.SYNTH_VOLUME = {used: percent}
    assert weather.voice_gain(used, voice) == pytest.approx(expected, abs=0.001)


def test_voice_gain_reads_last_result_and_voice():
    weather.SYNTH_VOLUME = {"Edge TTS": 150, "gTTS": 100, "Piper": 100}
    weather.LAST_RESULT["used"] = "Edge TTS"
    weather.LAST_RESULT["voice"] = "ru-RU-DmitryNeural"
    assert weather.voice_gain() == pytest.approx(5.07, abs=0.01)


def test_voice_target_is_raw_background_first4():
    assert weather.VOICE_TARGET_RMS_DBFS == -8.71
    assert weather.voice_calibration_db("Edge TTS", "ru-RU-DmitryNeural") == 10.57
    assert weather.voice_calibration_db("Piper", r"C:\x\voices\ru_RU-irina-medium.onnx") == 9.68
    assert weather.voice_calibration_db("gTTS") == 9.54
    # 200 % — это +6 дБ к цели, 50 % — −6 дБ; диапазон не расширяем.
    assert weather.clamp_volume(200) == 200
    assert weather.clamp_volume(300) == 200
    assert weather.clamp_volume(49) == 50


@pytest.mark.parametrize("used,percent,expected", [
    ("Edge TTS", 150, "5.07"),
    ("gTTS", 80, "2.40"),
    ("Piper", 100, "2.72"),
])
def test_mix_uses_engine_gain_and_limiter(monkeypatch, tmp_path, used, percent, expected):
    weather.SYNTH_VOLUME = {"Edge TTS": 100, "gTTS": 100, "Piper": 100}
    weather.SYNTH_VOLUME[used] = percent
    weather.LAST_RESULT["used"] = used

    bg = tmp_path / "bg.wav"
    bg.write_bytes(b"RIFF0000WAVE")
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF0000WAVE")
    out = tmp_path / "out.wav"
    monkeypatch.setattr(weather, "BG_FILE", str(bg))

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        with open(cmd[-1], "wb") as fh:
            fh.write(b"RIFF0000WAVE")
        return types.SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(weather.subprocess, "run", fake_run)
    weather.mix(str(voice), str(out))

    cmd = captured["cmd"]
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert ("[1:a]volume=%s" % expected) in fc
    assert "normalize=0" in fc, "без normalize=0 amix скрыто делит громкость на 2"
    assert "alimiter=limit=0.95:level=false:latency=true" in fc
    assert "[0:a]volume=0.35" in fc


def test_mix_refuses_when_background_missing(monkeypatch, tmp_path):
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF0000WAVE")
    monkeypatch.setattr(weather, "BG_FILE", str(tmp_path / "нет-фона.wav"))
    weather.LAST_RESULT["used"] = "Edge TTS"
    with pytest.raises(RuntimeError, match="Фон не найден"):
        weather.mix(str(voice), str(tmp_path / "out.wav"))


def test_mix_raises_on_ffmpeg_failure(monkeypatch, tmp_path):
    bg = tmp_path / "bg.wav"
    bg.write_bytes(b"RIFF0000WAVE")
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF0000WAVE")
    monkeypatch.setattr(weather, "BG_FILE", str(bg))
    weather.LAST_RESULT["used"] = "Edge TTS"

    def fake_run(cmd, **kwargs):
        return types.SimpleNamespace(returncode=1, stderr="boom", stdout="")

    monkeypatch.setattr(weather.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="свести голос с фоном"):
        weather.mix(str(voice), str(tmp_path / "out.wav"))


def test_verify_output_rejects_missing_and_short(tmp_path):
    with pytest.raises(RuntimeError, match="не создан"):
        weather.verify_output(str(tmp_path / "нет.wav"))
    short = tmp_path / "short.wav"
    short.write_bytes(b"RIFF0000WAVE")
    with pytest.raises(RuntimeError, match="слишком мал"):
        weather.verify_output(str(short))


def test_target_matches_raw_background_first4():
    """Заявленная цель −8,71 dBFS — это реальный RMS первых 4 с сырого фона."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "assets", "WEATHER_2023_IIII.wav")
    with wave.open(path, "rb") as w:
        ch, sw, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
        frames = w.readframes(sr * 4)
    assert sw == 2 and ch == 2
    data = array.array("h")
    data.frombytes(frames)
    # Как ffmpeg -ac 1: усредняем каналы, а не суммируем энергию обоих.
    mono = [(data[i] + data[i + 1]) / 2.0 for i in range(0, len(data), 2)]
    rms = math.sqrt(sum(v * v for v in mono) / len(mono)) / 32768.0
    db = 20.0 * math.log10(rms)
    assert db == pytest.approx(weather.VOICE_TARGET_RMS_DBFS, abs=0.05)


@pytest.mark.parametrize("engine,voice,raw_dbfs", [
    ("Edge TTS", "ru-RU-DmitryNeural", -19.28),
    ("Edge TTS", "ru-RU-SvetlanaNeural", -19.95),
    ("gTTS", "gTTS", -18.25),
    ("Piper", "ru_RU-denis-medium.onnx", -17.41),
    ("Piper", "ru_RU-dmitri-medium.onnx", -17.44),
    ("Piper", "ru_RU-ruslan-medium.onnx", -19.56),
    ("Piper", "ru_RU-irina-medium.onnx", -18.39),
])
def test_calibration_puts_each_voice_on_target(engine, voice, raw_dbfs):
    assert raw_dbfs + weather.voice_calibration_db(engine, voice) == pytest.approx(
        weather.VOICE_TARGET_RMS_DBFS, abs=0.02)
