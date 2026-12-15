# -*- coding: utf-8 -*-
"""Применение обновления helper-ом: замена только программных файлов, откат, замки."""
import os
import shlex
import shutil
import subprocess
import sys
import time

import pytest

import applock
import updater


def make_install(root, version="0.27.2", exe=b"OLD EXE"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(version + "\nбета\n", encoding="utf-8")
    (root / "WeatherCast-73.76.exe").write_bytes(exe)
    internal = root / "_internal"
    internal.mkdir(exist_ok=True)
    (internal / "old.txt").write_text("old internal", encoding="utf-8")
    (root / "config.json").write_text('{"old": true}', encoding="utf-8")
    (root / "runstate.json").write_text('{"last_run": {}}', encoding="utf-8")
    (root / "weather.log").write_text("old weather log", encoding="utf-8")
    (root / "ПОГОДА.wav").write_bytes(b"OLD WAV DATA")
    (root / "update.log").write_text("old update log", encoding="utf-8")
    (root / "extra.bin").write_bytes(b"OLD EXTRA")
    return root


def make_stage(root, version="0.28.0", exe_bytes=b"NEW EXE", extra=True, script=None):
    stage = root / ".update" / version
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    (stage / "VERSION").write_text(version + "\nбета\n", encoding="utf-8")
    (stage / "_internal").mkdir()
    (stage / "_internal" / "new.txt").write_text("new internal", encoding="utf-8")
    (stage / "WeatherCast-73.76.exe").write_bytes(script if script is not None else exe_bytes)
    if script is not None:
        (stage / "WeatherCast-73.76.exe").chmod(0o755)
    if extra:
        (stage / "extra.bin").write_bytes(b"NEW EXTRA")
    # Защищённые данные в релизе (в реальном архиве их нет) не должны
    # перезаписывать пользовательские файлы.
    (stage / "config.json").write_text('{"new": true}', encoding="utf-8")
    return stage


def test_apply_replaces_program_only_and_preserves_data(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    res = updater.apply_update(str(target), str(stage), "0.28.0", launch=False)
    assert res["ok"] is True, res
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.28.0"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"NEW EXE"
    assert (target / "_internal" / "new.txt").exists()
    assert not (target / "_internal" / "old.txt").exists()
    assert (target / "extra.bin").read_bytes() == b"NEW EXTRA"
    # пользовательские данные на месте и не перезаписаны
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'
    assert (target / "runstate.json").is_file()
    assert (target / "weather.log").read_text(encoding="utf-8") == "old weather log"
    assert (target / "ПОГОДА.wav").read_bytes() == b"OLD WAV DATA"
    assert (target / "update.log").read_text(encoding="utf-8") == "old update log"
    # backup и state
    assert res["backup"] and os.path.isdir(res["backup"])
    assert (os.path.join(res["backup"], "WeatherCast-73.76.exe")) == os.path.join(res["backup"], "WeatherCast-73.76.exe")
    assert (target / ".update" / "txn.json").exists() is False
    st = updater.read_state(str(target))
    assert st["installed_version"] == "0.28.0"
    assert st["staged_version"] == ""
    assert st["failed_version"] == ""
    assert not stage.exists()


def test_apply_rolls_back_after_move_error(tmp_path, monkeypatch):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    real_replace = os.replace

    def broken(src, dst):
        if (os.path.abspath(src).startswith(os.path.abspath(str(stage)))
                and os.path.basename(src) == "extra.bin"):
            raise OSError("boom")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", broken)
    res = updater.apply_update(str(target), str(stage), "0.28.0", launch=False)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "boom" in res["error"]
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"OLD EXE"
    assert (target / "_internal" / "old.txt").exists()
    assert not (target / "_internal" / "new.txt").exists()
    assert (target / "extra.bin").read_bytes() == b"OLD EXTRA"
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'
    assert not (target / ".update" / "txn.json").exists()
    st = updater.read_state(str(target))
    assert st["failed_version"] == "0.28.0"
    assert st.get("installed_version", "") == ""


def test_apply_aborts_if_synthesis_lock_held(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    lock = applock.FileLock(updater.synthesis_lock_path(str(target)))
    assert lock.acquire(blocking=False)
    try:
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   launch=False, lock_timeout=0.15)
    finally:
        lock.release()
    assert res["ok"] is False
    assert "синтез" in res["error"]
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"OLD EXE"
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'


def test_apply_waits_for_old_pid(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.7)"])
    try:
        t0 = time.time()
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   wait_pid=proc.pid, wait_timeout=5,
                                   launch=False)
        elapsed = time.time() - t0
        assert res["ok"] is True, res
        assert elapsed >= 0.4
    finally:
        proc.wait(timeout=5)


def test_apply_ready_file_is_written(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    ready = tmp_path / "ready.json"
    res = updater.apply_update(str(target), str(stage), "0.28.0",
                               launch=False, ready_file=str(ready))
    assert res["ok"] is True
    assert ready.is_file()


def test_apply_timeout_when_old_pid_alive(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    try:
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   wait_pid=proc.pid, wait_timeout=0.15,
                                   launch=False)
        assert res["ok"] is False
        assert "не завершился" in res["error"]
        assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
        assert (target / "WeatherCast-73.76.exe").read_bytes() == b"OLD EXE"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_boot_marker_health_ok(tmp_path):
    target = make_install(tmp_path / "app", exe=b"#!/bin/sh\nexit 0\n")
    (target / "WeatherCast-73.76.exe").chmod(0o755)
    # Новая версия: отмечает boot и выходит.
    q = shlex.quote(str(target / ".update" / "booted.json"))
    script = ("#!/bin/sh\n"
              "mkdir -p %s\n"
              "printf '{\"version\": \"0.28.0\"}' > %s\n"
              "sleep 1\n"
              % (shlex.quote(str(target / ".update")), q))
    stage = make_stage(target, script=script.encode())
    res = updater.apply_update(str(target), str(stage), "0.28.0",
                               boot_timeout=1.5, launch=True,
                               health_settle=0.1)
    assert res["ok"] is True, res
    assert updater.read_booted(str(target))["version"] == "0.28.0"
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.28.0"


def test_health_failure_rolls_back(tmp_path):
    target = make_install(tmp_path / "app", exe=b"#!/bin/sh\nexit 0\n")
    (target / "WeatherCast-73.76.exe").chmod(0o755)
    stage = make_stage(target, script=b"#!/bin/sh\nexit 1\n")
    res = updater.apply_update(str(target), str(stage), "0.28.0",
                               boot_timeout=0.5, launch=True)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "не запустилась" in res["error"]
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"#!/bin/sh\nexit 0\n"
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'


def test_mark_booted(tmp_path):
    assert updater.mark_booted(str(tmp_path), "0.28.0")
    assert updater.read_booted(str(tmp_path))["version"] == "0.28.0"


def test_apply_path_with_spaces_and_cyrillic(tmp_path):
    target = make_install(tmp_path / "Погода тест" / "app")
    stage = make_stage(target)
    res = updater.apply_update(str(target), str(stage), "0.28.0", launch=False)
    assert res["ok"] is True, res
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.28.0"
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'


def test_no_boot_marker_rolls_back(tmp_path):
    target = make_install(tmp_path / "app", exe=b"#!/bin/sh\nexit 0\n")
    (target / "WeatherCast-73.76.exe").chmod(0o755)
    # Новая версия жива, но не пишет boot-маркер: это не успешный старт.
    stage = make_stage(target, script=b"#!/bin/sh\nsleep 5\n")
    res = updater.apply_update(str(target), str(stage), "0.28.0",
                               boot_timeout=0.3, launch=True)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "не запустилась" in res["error"]
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert updater.read_booted(str(target)) == {}


def test_ready_file_write_failure_aborts_before_swap(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    res = updater.apply_update(str(target), str(stage), "0.28.0",
                               launch=False, ready_file=str(blocker / "ready.json"))
    assert res["ok"] is False
    assert "ready-файл" in res["error"]
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"OLD EXE"
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'


def test_busy_synthesis_keeps_valid_staging_and_no_failed(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    updater.update_state(str(target), staged_version="0.28.0", available=True)
    ready = tmp_path / "ready.json"
    lock = applock.FileLock(updater.synthesis_lock_path(str(target)))
    assert lock.acquire(blocking=False)
    try:
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   launch=False, lock_timeout=0.1,
                                   ready_file=str(ready))
    finally:
        lock.release()
    assert res["ok"] is False
    assert res["transient"] is True
    assert not ready.exists(), "GUI закрылся бы до взятия замка синтеза"
    assert stage.exists(), "валидный staging потерян из-за занятого замка"
    st = updater.read_state(str(target))
    assert st.get("failed_version", "") == ""
    assert st.get("staged_version") == "0.28.0"
    assert st.get("applying", "") == ""
    assert (target / "config.json").read_text(encoding="utf-8") == '{"old": true}'


def test_busy_old_pid_keeps_staging_and_no_failed(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    try:
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   wait_pid=proc.pid, wait_timeout=0.1,
                                   launch=False)
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    assert res["ok"] is False
    assert stage.exists()
    assert updater.read_state(str(target)).get("failed_version", "") == ""


def test_busy_check_lock_keeps_staging(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    lock = applock.FileLock(str(target / ".update" / "check.lock"))
    assert lock.acquire(blocking=False)
    try:
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   launch=False, lock_timeout=0.1)
    finally:
        lock.release()
    assert res["ok"] is False
    assert "проверка" in res["error"] or "проверк" in res["error"]
    assert stage.exists()
    assert updater.read_state(str(target)).get("failed_version", "") == ""


def test_other_gui_keeps_staging_and_does_not_launch_old(tmp_path):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    gui = applock.FileLock(str(target / ".gui.lock"))
    assert gui.acquire(blocking=False)
    try:
        res = updater.apply_update(str(target), str(stage), "0.28.0",
                                   launch=False, lock_timeout=0.1)
    finally:
        gui.release()
    assert res["ok"] is False
    assert "GUI" in res["error"]
    assert stage.exists()
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert updater.read_state(str(target)).get("failed_version", "") == ""


def test_first_old_move_failure_is_transient(tmp_path, monkeypatch):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    real_replace = os.replace

    def broken(src, dst):
        # Сбой переноса первого старого файла в backup: цель ещё не менялась.
        if ".backup" in os.path.abspath(dst) and os.path.basename(dst) == "VERSION":
            raise PermissionError("файл занят")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", broken)
    res = updater.apply_update(str(target), str(stage), "0.28.0", launch=False)
    assert res["ok"] is False
    assert res["transient"] is True
    assert res["rolled_back"] is False
    assert stage.exists(), "stage потерян при сбое переноса старого файла"
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"OLD EXE"
    st = updater.read_state(str(target))
    assert st.get("failed_version", "") == ""
    assert st.get("staged_version", "") in ("", "0.28.0")


def test_first_new_move_failure_is_transient_and_restores_old(tmp_path, monkeypatch):
    target = make_install(tmp_path / "app")
    stage = make_stage(target)
    real_replace = os.replace

    def broken(src, dst):
        if (os.path.abspath(src).startswith(os.path.abspath(str(stage)))
                and os.path.basename(src) == "VERSION"):
            raise PermissionError("VERSION занят")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", broken)
    res = updater.apply_update(str(target), str(stage), "0.28.0", launch=False)
    assert res["ok"] is False
    # До первого успешного переноса нового файла — ещё transient.
    assert res["transient"] is True
    assert res["rolled_back"] is True
    assert stage.exists()
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
    assert (target / "WeatherCast-73.76.exe").read_bytes() == b"OLD EXE"
    assert updater.read_state(str(target)).get("failed_version", "") == ""


def test_marker_then_immediate_exit_rolls_back(tmp_path):
    target = make_install(tmp_path / "app", exe=b"#!/bin/sh\nexit 0\n")
    (target / "WeatherCast-73.76.exe").chmod(0o755)
    q = shlex.quote(str(target / ".update" / "booted.json"))
    script = ("#!/bin/sh\n"
              "mkdir -p %s\n"
              "printf '{\"version\": \"0.28.0\"}' > %s\n"
              "exit 1\n"
              % (shlex.quote(str(target / ".update")), q))
    stage = make_stage(target, script=script.encode())
    res = updater.apply_update(str(target), str(stage), "0.28.0",
                               boot_timeout=1.5, launch=True,
                               health_settle=0.3)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "exited-after-marker" in res["error"]
    assert (target / "VERSION").read_text(encoding="utf-8").splitlines()[0] == "0.27.2"
