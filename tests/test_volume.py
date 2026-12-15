# -*- coding: utf-8 -*-
"""Громкость голоса по синтезаторам.

100 % — исходная громкость, которую отдаёт движок (без скрытых поправок),
50–200 % — диапазон. Проверяем: дефолты, чтение конфига, множитель для
сработавшего движка и страховочный лимитер в миксе.
"""
import types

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


@pytest.mark.parametrize("used,expected", [
    ("Edge TTS", 1.0),
    ("gTTS", 0.8),
    ("Piper", 1.4),
    ("неизвестный", 1.0),
])
def test_voice_gain_uses_engine_volume(used, expected):
    weather.SYNTH_VOLUME = {"Edge TTS": 100, "gTTS": 80, "Piper": 140}
    assert weather.voice_gain(used) == pytest.approx(expected)


def test_voice_gain_reads_last_result():
    weather.SYNTH_VOLUME = {"Edge TTS": 150, "gTTS": 100, "Piper": 100}
    weather.LAST_RESULT["used"] = "Edge TTS"
    assert weather.voice_gain() == pytest.approx(1.5)


@pytest.mark.parametrize("used,percent,expected", [
    ("Edge TTS", 150, "1.50"),
    ("gTTS", 80, "0.80"),
    ("Piper", 100, "1.00"),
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
