# -*- coding: utf-8 -*-
"""Безопасность окна: закрытие/отмена, внешний runstate, битый config, fallback."""
import datetime
import json
import os
import time

import pytest

pytest.importorskip("PySide6")

import weather  # noqa: E402
import weather_gui  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_cancel():
    weather.reset_cancel()
    yield
    weather.reset_cancel()


def _fake_mb(question=None):
    class FakeMB:
        Yes = QMessageBox.Yes
        No = QMessageBox.No
        Ok = QMessageBox.Ok
        @staticmethod
        def question(*a, **k):
            return question(*a, **k) if question else QMessageBox.Yes
        @staticmethod
        def warning(*a, **k):
            return QMessageBox.Ok
        @staticmethod
        def information(*a, **k):
            return QMessageBox.Ok
    return FakeMB


def _make_window(monkeypatch, tmp_path, *, config=None, question=None):
    cfg = tmp_path / "config.json"
    if config is None:
        config = {
            "out_file": str(tmp_path / "ПОГОДА.wav"),
            "synth": [
                {"name": "Edge TTS", "enabled": True,
                 "voice": "ru-RU-DmitryNeural", "volume": 100},
                {"name": "gTTS", "enabled": True, "voice": "", "volume": 100},
                {"name": "Piper", "enabled": True, "voice": "", "volume": 100},
            ],
            "schedule": [],
        }
    cfg.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(weather_gui, "CONFIG", str(cfg))
    monkeypatch.setattr(weather, "RUNSTATE", str(tmp_path / "runstate.json"))
    monkeypatch.setattr(weather, "LOG_FILE", str(tmp_path / "weather.log"))
    monkeypatch.setattr(weather_gui, "QMessageBox", _fake_mb(question))
    w = weather_gui.Window()
    w.show()
    QApplication.processEvents()
    return w


def _wait(pred, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _cleanup(w):
    if w.worker is not None and w.worker.isRunning():
        weather.request_cancel()
        w.worker.wait(2000)
    w.deleteLater()
    QApplication.processEvents()


def test_close_while_running_does_not_abort(qapp, monkeypatch, tmp_path):
    w = _make_window(monkeypatch, tmp_path)

    def slow_run(out_file=None, chain=None):
        end = time.time() + 5
        while time.time() < end:
            if weather.CANCEL["flag"]:
                raise weather.Cancelled("Прервано оператором")
            time.sleep(0.01)
        return out_file

    monkeypatch.setattr(weather, "run", slow_run)
    assert w.run_now()
    assert _wait(lambda: w.worker is not None and w.worker.isRunning())
    w.close()
    assert _wait(lambda: (not w.isVisible()) and
                 (w.worker is None or not w.worker.isRunning()))
    assert not w.isVisible()
    assert w.worker is None or not w.worker.isRunning()
    lr = weather.read_runstate().get("last_run") or {}
    assert lr.get("ok") is False and "Прервано" in lr.get("err", "")
    _cleanup(w)


def test_cancel_confirmation_race_keeps_success(qapp, monkeypatch, tmp_path):
    out = tmp_path / "ПОГОДА.wav"

    def slow_yes(*a, **k):
        # Пока пользователь думает над «Прервать?», синтез успевает завершиться.
        end = time.time() + 0.5
        while time.time() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        return QMessageBox.Yes

    w = _make_window(monkeypatch, tmp_path, question=slow_yes)

    def run_success(out_file=None, chain=None):
        time.sleep(0.15)
        with open(out_file, "wb") as fh:
            fh.write(b"RIFF0000WAVE")
        weather.LAST_RESULT.clear()
        weather.LAST_RESULT.update({"used": "Edge TTS", "skipped": [], "total": 3,
                                    "voice_dur": 28.0, "budget": 30.5})
        return out_file

    monkeypatch.setattr(weather, "run", run_success)
    assert w.run_now()
    assert _wait(lambda: w.worker is not None and w.worker.isRunning())
    w.cancel_run()
    QApplication.processEvents()
    assert out.exists()
    assert weather.read_runstate()["last_run"]["ok"] is True
    assert w.status_text.text() == "Готово"
    _cleanup(w)


def test_external_runstate_refreshes_status(qapp, monkeypatch, tmp_path):
    w = _make_window(monkeypatch, tmp_path)
    out = tmp_path / "ПОГОДА.wav"
    out.write_bytes(b"RIFF0000WAVE")
    weather.LAST_RESULT.clear()
    weather.LAST_RESULT.update({"used": "Edge TTS", "skipped": [], "total": 3,
                                "voice_dur": 28.0, "budget": 30.5})
    weather.record_run(True, str(out))
    w.check_schedule()
    QApplication.processEvents()
    assert w.card_last["value"].text() != "—"
    assert w.status_text.text() == "Готово"
    _cleanup(w)


def test_yesterday_slot_result_is_not_shown_as_today(qapp, monkeypatch, tmp_path):
    schedule = [{"time": "09:00", "enabled": True}]
    w = _make_window(monkeypatch, tmp_path,
                     config={"out_file": str(tmp_path / "ПОГОДА.wav"),
                             "synth": [], "schedule": schedule})
    row = w._sched_row(0)
    now = datetime.datetime.now()
    yesterday = (now.date() - datetime.timedelta(days=1)).isoformat()
    weather.write_runstate({"slot_results": {
        "09:00": {"ts": yesterday + "T09:00:00", "ok": True,
                  "skipped": [], "total": 3}}})
    slot_dt = now.replace(hour=9, minute=0, second=0, microsecond=0)
    kind, text = w._slot_outcome_text(row, now, slot_dt, slot_dt <= now)
    assert kind != "success"
    assert not text.startswith("ок")
    _cleanup(w)


@pytest.mark.parametrize("bad", [
    {"synth": "не список"},
    {"synth": None},
    {"synth": [None, 42]},
    {"synth": [{"enabled": True}]},
    {"out_file": 123},
    {"schedule": 5},
])
def test_malformed_config_does_not_crash_window(qapp, monkeypatch, tmp_path, bad):
    w = _make_window(monkeypatch, tmp_path, config=bad)
    assert len(w.rows) == 3
    _cleanup(w)


def test_play_uses_actual_fallback_path(qapp, monkeypatch, tmp_path):
    w = _make_window(monkeypatch, tmp_path)
    actual = tmp_path / "ПОГОДА.wav"
    w.out_edit.setText(str(tmp_path / "нет-каталога" / "ПОГОДА.wav"))

    def fake_run(out_file=None, chain=None):
        actual.write_bytes(b"RIFF0000WAVE")
        weather.LAST_RESULT.clear()
        weather.LAST_RESULT.update({"used": "Edge TTS", "skipped": [], "total": 3})
        return str(actual)

    opened = []
    class FakeDesktop:
        @staticmethod
        def openUrl(url):
            opened.append(url.toLocalFile())
            return True

    info = []
    monkeypatch.setattr(weather_gui, "QDesktopServices", FakeDesktop)
    weather_gui.QMessageBox.information = staticmethod(
        lambda *a, **k: info.append(a))
    monkeypatch.setattr(weather, "run", fake_run)
    assert w.run_now()
    assert _wait(lambda: w.worker is not None and not w.worker.isRunning())
    QApplication.processEvents()
    w.play_file()
    assert opened == [str(actual)]
    assert info == []
    _cleanup(w)


def test_play_uses_winsound_on_windows(qapp, monkeypatch, tmp_path):
    w = _make_window(monkeypatch, tmp_path)
    actual = tmp_path / "ПОГОДА.wav"
    actual.write_bytes(b"RIFF0000WAVE")
    w.out_edit.setText(str(actual))

    calls = []
    class FakeWinSound:
        SND_FILENAME = 1
        SND_ASYNC = 2
        SND_NODEFAULT = 4
        @staticmethod
        def PlaySound(path, flags):
            calls.append((path, flags))

    opened = []
    class FakeDesktop:
        @staticmethod
        def openUrl(url):
            opened.append(url.toLocalFile())
            return True

    monkeypatch.setattr(weather_gui, "winsound", FakeWinSound)
    monkeypatch.setattr(weather_gui, "QDesktopServices", FakeDesktop)
    w.play_file()
    # На Windows не открываем внешний плеер (в ВМ это была Яндекс.Музыка),
    # а играем WAV через системный winmm.
    assert calls == [(str(actual), 7)]
    assert opened == []
    _cleanup(w)


def test_external_error_is_visible_in_status(qapp, monkeypatch, tmp_path):
    w = _make_window(monkeypatch, tmp_path)
    weather.record_run(False, None, "сеть легла")
    w.check_schedule()
    QApplication.processEvents()
    assert "сеть легла" in w.status_text.text()
    assert "сеть легла" in w.status_text.toolTip()
    _cleanup(w)


def test_schedule_catches_up_within_grace(qapp, monkeypatch, tmp_path):
    real_datetime = datetime.datetime
    fixed = real_datetime(2026, 12, 15, 9, 1, 30)

    class FakeDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    # 09:00 уже прошло на 90 с; это в пределах окна догоняния 120 с.
    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    w = _make_window(monkeypatch, tmp_path,
                     config={"out_file": str(tmp_path / "ПОГОДА.wav"),
                             "synth": [
                                 {"name": "Edge TTS", "enabled": True,
                                  "voice": "ru-RU-DmitryNeural", "volume": 100},
                             ],
                             "schedule": [{"time": "09:00", "enabled": True}]})
    calls = []

    def fake_run(out_file=None, chain=None):
        calls.append(chain)
        with open(out_file, "wb") as fh:
            fh.write(b"RIFF0000WAVE")
        weather.LAST_RESULT.update({"used": "Edge TTS", "skipped": [], "total": 1})
        return out_file

    monkeypatch.setattr(weather, "run", fake_run)
    w.check_schedule()
    assert _wait(lambda: bool(calls) and
                 (w.worker is None or not w.worker.isRunning()))
    st = weather.read_runstate()
    assert calls
    assert "2026-12-15 09:00" in st.get("fired", {})
    _cleanup(w)


def test_config_schedule_is_normalized(qapp, monkeypatch, tmp_path):
    w = _make_window(monkeypatch, tmp_path,
                     config={"out_file": str(tmp_path / "ПОГОДА.wav"),
                             "synth": [],
                             "schedule": [{"time": " 09:00 ", "enabled": 1},
                                          {"time": "09:00", "enabled": True}]})
    assert w.sched.count() == 1
    row = w._sched_row(0)
    assert row.time_str == "09:00"
    assert row.enabled() is True
    _cleanup(w)
