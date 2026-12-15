# -*- coding: utf-8 -*-
"""Межпроцессный замок: синтез и обновление не должны идти одновременно."""
import subprocess
import sys
import time

import applock


def test_filelock_blocks_second_owner(tmp_path):
    p = str(tmp_path / "x.lock")
    a = applock.FileLock(p)
    b = applock.FileLock(p)
    assert a.acquire(blocking=False)
    assert a.held
    assert not b.acquire(blocking=False)
    assert applock.is_locked(p)
    a.release()
    assert not a.held
    assert not applock.is_locked(p)
    assert b.acquire(blocking=False)
    b.release()


def test_filelock_timeout(tmp_path):
    p = str(tmp_path / "x.lock")
    a = applock.FileLock(p)
    b = applock.FileLock(p)
    assert a.acquire()
    t0 = time.time()
    assert not b.acquire(blocking=True, timeout=0.15)
    assert time.time() - t0 >= 0.1
    a.release()


def test_filelock_cross_process(tmp_path):
    p = str(tmp_path / "x.lock")
    a = applock.FileLock(p)
    assert a.acquire()
    code = (
        "import sys; sys.path.insert(0, %r); import applock; "
        "l=applock.FileLock(%r); print('busy' if not l.acquire(blocking=False) else 'got')"
        % (str(__import__("pathlib").Path(__file__).resolve().parents[1]), p)
    )
    out = subprocess.check_output([sys.executable, "-c", code], text=True).strip()
    assert out == "busy"
    a.release()
    out = subprocess.check_output([sys.executable, "-c", code], text=True).strip()
    assert out == "got"


def test_weather_run_holds_and_waits_for_synthesis_lock(tmp_path, monkeypatch):
    import threading
    import weather

    lock_path = str(tmp_path / ".synthesis.lock")
    monkeypatch.setattr(weather, "SYNTH_LOCK", lock_path)
    seen = []
    done = []

    def fake_impl(out_file=None, chain=None):
        seen.append(applock.is_locked(lock_path))
        return "ok"

    monkeypatch.setattr(weather, "_run_impl", fake_impl)
    assert weather.run() == "ok"
    assert seen == [True]
    assert not applock.is_locked(lock_path)

    # Занятый замок: run() ждёт освобождения, а не стартует синтез.
    lock = applock.FileLock(lock_path)
    assert lock.acquire(blocking=False)
    seen.clear()
    t = threading.Thread(target=lambda: done.append(weather.run()))
    t.start()
    time.sleep(0.2)
    assert not seen, "run() начался при занятом замке"
    lock.release()
    t.join(timeout=5)
    assert not t.is_alive()
    assert seen == [True]
    assert done == ["ok"]


def test_filelock_exposes_open_error(tmp_path):
    import os
    import pytest
    if os.name == "nt":
        pytest.skip("chmod 500 на Windows не запрещает запись")
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(0o500)
    try:
        lock = applock.FileLock(str(d / "x.lock"))
        assert lock.acquire(blocking=False) is False
        assert lock.open_error is not None
    finally:
        d.chmod(0o700)
