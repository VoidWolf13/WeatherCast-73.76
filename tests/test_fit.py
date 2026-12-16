# -*- coding: utf-8 -*-
"""Подгонка голоса под 30,5 с: второй синтез только при большом превышении.

Небольшой перебор (до +15 %) укладывается ускорением atempo — это не тратит
второй запрос к Edge/gTTS. Большой перебор по-прежнему сокращает текст и
синтезирует его заново.
"""
import types

import weather


def _setup(monkeypatch, tmp_path, durations):
    calls = []
    seq = iter(durations)

    def fake_synth(sentences, chain=None):
        calls.append(list(sentences))
        p = tmp_path / ("voice_%d.wav" % len(calls))
        p.write_bytes(b"RIFF0000WAVE")
        return str(p)

    def fake_run(cmd, **kwargs):
        with open(cmd[-1], "wb") as fh:
            fh.write(b"RIFF0000WAVE")
        return types.SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(weather, "synthesize", fake_synth)
    monkeypatch.setattr(weather, "duration", lambda path: next(seq))
    monkeypatch.setattr(weather.subprocess, "run", fake_run)
    return calls


def test_minor_overrun_uses_atempo_not_second_synthesis(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, [33.0, 30.0])
    pri = [(0, "Первая фраза."), (1, "Вторая фраза.")]
    out = weather.fit(pri, 30.5)
    assert len(calls) == 1, "второй синтез при +8 % не нужен"
    assert out.endswith("voice_fit.wav")


def test_large_overrun_shortens_and_resynthesizes(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, [42.6, 28.0])
    pri = [(0, "Первая фраза."), (1, "Вторая фраза."), (2, "Третья фраза.")]
    out = weather.fit(pri, 30.5)
    assert len(calls) == 2, "сильное превышение должно сокращать текст"
    assert len(calls[1]) < len(calls[0])
    assert out.endswith("voice_2.wav")
