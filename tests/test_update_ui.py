# -*- coding: utf-8 -*-
"""GUI-часть автообновления: опрос state, безопасный перезапуск, настройки."""
import json
import os
import time

import pytest

pytest.importorskip("PySide6")

import weather  # noqa: E402
import weather_gui  # noqa: E402
import updater  # noqa: E402
import applock  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402


class FakeProc:
    def __init__(self):
        self.rc = None
        self.terminated = False

    def poll(self):
        return self.rc

    @property
    def returncode(self):
        return self.rc

    def terminate(self):
        self.terminated = True
        self.rc = -15


@pytest.fixture(autouse=True)
def _auto_on(monkeypatch, qapp):
    monkeypatch.delenv("WEATHERCAST_NO_AUTO_UPDATE", raising=False)


def _make_window(monkeypatch, tmp_path, cfg=None, auto=True):
    base = tmp_path / "app"
    base.mkdir()
    if cfg is None:
        cfg = {
            "out_file": str(tmp_path / "ПОГОДА.wav"),
            "auto_update": auto,
            "synth": [
                {"name": "Edge TTS", "enabled": True, "voice": "", "volume": 100},
                {"name": "gTTS", "enabled": False, "voice": "", "volume": 100},
                {"name": "Piper", "enabled": False, "voice": "", "volume": 100},
            ],
            "schedule": [],
        }
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(weather_gui, "CONFIG", str(config))
    monkeypatch.setattr(weather_gui, "BASE", str(base))
    monkeypatch.setattr(weather_gui, "QMessageBox", QMessageBox)
    w = weather_gui.Window()
    w.show()
    QApplication.processEvents()
    return w, base


def _cleanup(w):
    for t in (getattr(w, "_update_poll_timer", None),
              getattr(w, "_update_check_timer", None),
              getattr(w, "_update_apply_timer", None)):
        if t is not None:
            t.stop()
    w._update_apply_pending = False
    w._update_restarting = False
    w.hide()
    w.deleteLater()
    QApplication.processEvents()


def _stage_state(base, version="9.9.9", failed=False):
    stage = base / ".update" / version
    (stage / "_internal").mkdir(parents=True, exist_ok=True)
    (stage / "VERSION").write_text(version + "\nбета\n", encoding="utf-8")
    (stage / "WeatherCast-73.76.exe").write_bytes(b"x")
    changes = dict(
        last_check=time.time(), latest_version=version, available=True,
        staged_version=version, staged_at=time.time(), last_error="",
    )
    if failed:
        changes.update(failed_version=version, failed_at=time.time())
    updater.update_state(str(base), **changes)


def test_header_controls_and_persist(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    try:
        assert w.chk_auto.isChecked()
        assert w.btn_update.text() == "Проверить обновления"
        assert w.btn_update.objectName() == "update"
        w.chk_auto.setChecked(False)
        w.save_cfg()
        cfg = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
        assert cfg["auto_update"] is False
        w.chk_auto.setChecked(True)
        w.save_cfg()
        cfg = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
        assert cfg["auto_update"] is True
    finally:
        _cleanup(w)


def test_manual_check_launches_helper(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    calls = []

    class P:
        def poll(self):
            return None

    monkeypatch.setattr(updater, "prepare_helper",
                        lambda b: (["helper"], str(tmp_path / "h1")))
    monkeypatch.setattr(updater, "start_helper",
                        lambda cmd, td, args=None, no_window=True: calls.append(args) or P())
    try:
        w._on_update_clicked()
        assert calls and calls[0][0] == "--check-stage"
        assert "--force" in calls[0]
        assert w._update_check_proc is not None
        assert w._manual_update_requested is True
        assert "Проверяю обновления" in w.log.toPlainText()
    finally:
        _cleanup(w)


def test_staged_not_applied_while_synthesis_flag(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    started = []
    monkeypatch.setattr(w, "_start_update_apply",
                        lambda *a, **k: started.append(a) or True)
    w._progress_live = True
    try:
        w._poll_update()
        assert not started
        assert not w._update_apply_pending
        assert "позже" in w.log.toPlainText()
        assert "идёт синтез" in w.log.toPlainText()
    finally:
        w._progress_live = False
        _cleanup(w)


def test_staged_not_applied_while_synthesis_lock_held(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    started = []
    monkeypatch.setattr(w, "_start_update_apply",
                        lambda *a, **k: started.append(a) or True)
    lock = applock.FileLock(updater.synthesis_lock_path(str(base)))
    assert lock.acquire(blocking=False)
    try:
        w._poll_update()
        assert not started
        assert "другом процессе" in w.log.toPlainText()
    finally:
        lock.release()
        _cleanup(w)


def test_staged_not_applied_near_slot(monkeypatch, tmp_path):
    now = __import__("datetime").datetime.now()
    slot = (now + __import__("datetime").timedelta(minutes=3)).strftime("%H:%M")
    cfg = {
        "out_file": str(tmp_path / "ПОГОДА.wav"), "auto_update": True,
        "synth": [
            {"name": "Edge TTS", "enabled": True, "voice": "", "volume": 100},
            {"name": "gTTS", "enabled": False, "voice": "", "volume": 100},
            {"name": "Piper", "enabled": False, "voice": "", "volume": 100},
        ],
        "schedule": [{"time": slot, "enabled": True}],
    }
    w, base = _make_window(monkeypatch, tmp_path, cfg=cfg)
    _stage_state(base)
    started = []
    monkeypatch.setattr(w, "_start_update_apply",
                        lambda *a, **k: started.append(a) or True)
    try:
        w._poll_update()
        assert not started
        assert "скоро слот" in w.log.toPlainText()
    finally:
        _cleanup(w)


def test_auto_apply_starts_when_safe(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    calls = []

    class P:
        def poll(self):
            return None

    monkeypatch.setattr(updater, "prepare_helper",
                        lambda b: (["helper"], str(tmp_path / "h2")))
    monkeypatch.setattr(updater, "start_helper",
                        lambda cmd, td, args=None, no_window=True: calls.append(args) or P())
    try:
        w._poll_update()
        assert calls and calls[0][0] == "--apply"
        assert w._update_apply_pending is True
        assert w._update_apply_timer.isActive()
        assert "--wait-pid" in calls[0]
        assert str(os.getpid()) in calls[0]
    finally:
        _cleanup(w)


def test_failed_recent_does_not_auto_retry(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base, failed=True)
    started = []
    monkeypatch.setattr(w, "_start_update_apply",
                        lambda *a, **k: started.append(a) or True)
    try:
        w._poll_update()
        assert not started
        assert w.btn_update.text().startswith("Повторить")
    finally:
        _cleanup(w)


def test_apply_not_ready_aborts(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    proc = FakeProc()
    proc.rc = 3
    w._update_proc = proc
    w._update_temp = str(tmp_path)
    w._update_ready = str(tmp_path / "ready.json")
    w._update_apply_pending = True
    w._update_apply_version = "9.9.9"
    w._update_apply_timer.start()
    try:
        w._poll_update_apply()
        assert w._update_apply_pending is False
        assert "не установлено" in w.log.toPlainText()
        st = updater.read_state(str(base))
        assert st.get("failed_version") == "9.9.9"
        # Автоповтор после аварийного выхода helper-а не начинается.
        w._update_apply_backoff_until = 0.0
        w._poll_update()
        assert w._update_apply_pending is False
    finally:
        _cleanup(w)


def test_ready_causes_restart_close(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    ready = tmp_path / "ready.json"
    ready.write_text("{}", encoding="utf-8")
    proc = FakeProc()
    w._update_proc = proc
    w._update_temp = str(tmp_path)
    w._update_ready = str(ready)
    w._update_apply_pending = True
    w._update_apply_version = "9.9.9"
    w._update_apply_timer.start()
    # Никакого диалога при закрытии: окно должно закрыться само.
    monkeypatch.setattr(weather_gui, "QMessageBox", None)
    w._poll_update_apply()
    assert w._update_restarting is True
    QApplication.processEvents()
    assert not w.isVisible()
    _cleanup(w)


def test_close_with_restarting_has_no_questions(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    w._update_restarting = True
    monkeypatch.setattr(weather_gui, "QMessageBox", None)
    w.show()
    w.close()
    QApplication.processEvents()
    assert not w.isVisible()
    _cleanup(w)


def test_second_gui_instance_is_rejected(monkeypatch, tmp_path):
    import subprocess
    import sys
    lock = applock.FileLock(weather_gui.GUI_LOCK)
    assert lock.acquire(blocking=False)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               WEATHERCAST_NO_AUTO_UPDATE="1")
    code = (
        "import sys, weather_gui; "
        "weather_gui.QMessageBox.information = staticmethod("
        "lambda *a, **k: print('ALREADY')); "
        "sys.exit(weather_gui.main())"
    )
    try:
        r = subprocess.run([sys.executable, "-c", code],
                           cwd=str(__import__("pathlib").Path(weather_gui.__file__).parent),
                           env=env, capture_output=True, text=True, timeout=30)
    finally:
        lock.release()
    assert r.returncode == 1, r.stderr
    assert "ALREADY" in r.stdout


def test_close_before_ready_aborts_pending_helper(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    proc = FakeProc()
    w._update_proc = proc
    w._update_temp = str(tmp_path)
    w._update_ready = str(tmp_path / "no-ready.json")
    w._update_apply_pending = True
    w._update_apply_version = "9.9.9"
    w._update_apply_timer.start()
    w.close()
    QApplication.processEvents()
    assert proc.terminated is True
    assert w._update_apply_pending is False
    assert not w.isVisible()
    st = updater.read_state(str(base))
    assert st.get("failed_version", "") == ""
    assert "окно закрыто" in w.log.toPlainText()
    _cleanup(w)


def test_auto_check_not_launched_when_base_readonly(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    monkeypatch.setattr(weather, "_dir_writable", lambda d: False)
    calls = []
    monkeypatch.setattr(updater, "prepare_helper",
                        lambda b: calls.append(b) or (["h"], str(tmp_path)))
    try:
        assert w._launch_update_check(force=True) is False
        assert not calls
        assert "нет прав на запись" in w.log.toPlainText()
        w._on_update_clicked()
        assert not calls
        assert w.log.toPlainText().count("нет прав на запись") == 1
    finally:
        _cleanup(w)


def test_applying_state_ttl_blocks_second_helper(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    calls = []
    monkeypatch.setattr(updater, "prepare_helper",
                        lambda b: calls.append(b) or (["h"], str(tmp_path / "h")))
    monkeypatch.setattr(updater, "start_helper",
                        lambda *a, **k: calls.append("start") or FakeProc())
    # helper легально ждёт synthesis lock до 900 с + boot 30 с
    updater.update_state(str(base), applying="9.9.9",
                         applying_at=time.time() - 120)
    try:
        w._poll_update()
        assert not calls, "запущен второй helper при живом applying"
        w._on_update_clicked()
        assert not calls, "ручная кнопка запустила второй helper"
        assert "уже устанавливается" in w.log.toPlainText()
    finally:
        _cleanup(w)


def test_prepare_helper_failure_marks_failed_and_stops_retry(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    calls = []
    monkeypatch.setattr(updater, "prepare_helper",
                        lambda b: calls.append(b) or (_ for _ in ()).throw(
                            updater.UpdateError("нет помощника")))
    try:
        w._poll_update()
        assert len(calls) == 1
        st = updater.read_state(str(base))
        assert st.get("failed_version") == "9.9.9"
        assert "нет помощника" in st.get("last_error", "")
        # после сброса 60-секундного backoff автоповтор не идёт
        w._update_apply_backoff_until = 0.0
        w._poll_update()
        assert len(calls) == 1
    finally:
        _cleanup(w)


def test_transient_helper_exit_keeps_stage_and_no_failed(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    proc = FakeProc()
    proc.rc = 2
    w._update_proc = proc
    w._update_temp = str(tmp_path)
    w._update_ready = str(tmp_path / "missing-ready.json")
    w._update_apply_pending = True
    w._update_apply_version = "9.9.9"
    w._update_apply_timer.start()
    try:
        w._poll_update_apply()
        assert w._update_apply_pending is False
        assert "не установлено" in w.log.toPlainText()
        st = updater.read_state(str(base))
        assert st.get("failed_version", "") == ""
        assert (base / ".update" / "9.9.9" / "VERSION").exists()
    finally:
        _cleanup(w)


def test_stale_applying_state_does_not_block_retry(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    _stage_state(base)
    updater.update_state(str(base), applying="9.9.9",
                         applying_at=time.time() - (updater.APPLY_TTL_S + 10))
    calls = []

    class P:
        def poll(self):
            return None

    monkeypatch.setattr(updater, "prepare_helper",
                        lambda b: (["h"], str(tmp_path / "h")))
    monkeypatch.setattr(updater, "start_helper",
                        lambda *a, **k: calls.append("start") or P())
    try:
        assert w._applying_fresh(updater.read_state(str(base))) is False
        w._poll_update()
        assert calls == ["start"]
    finally:
        _cleanup(w)


def test_manual_check_applies_even_when_auto_update_off(monkeypatch, tmp_path):
    """Кнопка «Проверить обновления» доводит установку до конца при авто=выкл."""
    w, base = _make_window(monkeypatch, tmp_path, auto=False)
    _stage_state(base)
    started = []
    monkeypatch.setattr(w, "_start_update_apply",
                        lambda *a, **k: started.append((a, k)) or True)
    w._manual_update_requested = True
    try:
        w._poll_update()
        assert started, "ручная кнопка должна запускать установку"
        assert started[0][0][0] == "9.9.9"
        assert started[0][1].get("manual") is True
        assert w._manual_update_requested is False
    finally:
        _cleanup(w)


def test_manual_check_without_update_clears_pending(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path, auto=False)
    w._manual_update_requested = True
    w._update_check_proc = None
    try:
        w._poll_update()
        assert w._manual_update_requested is False
    finally:
        _cleanup(w)


def test_poll_update_shows_no_updates_result(monkeypatch, tmp_path):
    """После проверки без обновления видно и в строке статуса, и в журнале."""
    w, base = _make_window(monkeypatch, tmp_path)
    updater.update_state(
        str(base), last_check=time.time(),
        latest_version=weather.VERSION, staged_version="", last_error="")
    try:
        w._poll_update()
        text = w.update_note.text()
        assert "Обновлений нет" in text
        assert "проверено в" in text
        assert w.update_note.isVisible()
        assert "обновлений нет" in w.log.toPlainText().lower()
    finally:
        _cleanup(w)


def test_poll_update_shows_error_result(monkeypatch, tmp_path):
    w, base = _make_window(monkeypatch, tmp_path)
    updater.update_state(
        str(base), last_check=time.time(), latest_version="",
        staged_version="", last_error="сеть недоступна")
    try:
        w._poll_update()
        assert "Ошибка проверки" in w.update_note.text()
        assert "сеть недоступна" in w.update_note.text()
        assert w.update_note.property("state") == "error"
    finally:
        _cleanup(w)
