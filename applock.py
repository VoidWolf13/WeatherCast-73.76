#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Межпроцессные файловые блокировки WeatherCast 73.76.

Один и тот же примитив используют:
  * `weather.run()` — на всё время создания эфирного файла;
  * `updater.py` — на время замены программных файлов и как проверка
    «идёт ли сейчас синтез»;
  * служебные файлы обновления (state/check/txn).

На POSIX — flock, на Windows — msvcrt.locking. Блокировка привязана к
открытому файлу, поэтому автоматически снимается при падении процесса;
сам файл-замок можно не удалять.
"""

import os
import time


class LockError(Exception):
    """Не удалось открыть/взять файл-замок."""


class FileLock:
    """Эксклюзивная блокировка на файле.

    acquire(blocking=False) — неблокирующая проверка; acquire(timeout=N) —
    ждать не дольше N секунд. Повторный acquire тем же объектом идемпотентен.
    """

    def __init__(self, path, poll=0.05):
        self.path = os.path.abspath(path)
        self.poll = poll
        self._fh = None
        self._held = False
        self.open_error = None

    # ------------------------------------------------------------ внутреннее
    def _open(self):
        try:
            fh = open(self.path, "a+b")
        except OSError as e:
            raise LockError("не удалось открыть замок %s: %s" % (self.path, e))
        if os.name == "nt":
            # msvcrt.locking блокирует байты от текущей позиции; файл должен
            # быть непустым, иначе блокировать нечего.
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
            except OSError:
                pass
        return fh

    @staticmethod
    def _try_lock(fh):
        if os.name == "nt":
            import msvcrt
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        else:
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False

    @staticmethod
    def _unlock(fh):
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # ------------------------------------------------------------ API
    @property
    def held(self):
        return self._held

    def acquire(self, blocking=True, timeout=None):
        """Взять замок. True — взяли; False — занят (или истёк timeout)."""
        if self._held:
            return True
        self.open_error = None
        try:
            fh = self._open()
        except LockError as e:
            self.open_error = e
            if not blocking:
                return False
            raise
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            if self._try_lock(fh):
                self._fh = fh
                self._held = True
                return True
            if not blocking:
                fh.close()
                return False
            if deadline is not None and time.monotonic() >= deadline:
                fh.close()
                return False
            time.sleep(self.poll)

    def release(self):
        if not self._held or self._fh is None:
            return
        fh = self._fh
        try:
            self._unlock(fh)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass
            self._fh = None
            self._held = False

    def __enter__(self):
        if not self.acquire(blocking=True):
            raise LockError("замок занят: %s" % self.path)
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def is_locked(path):
    """Занят ли замок другим владельцем (неблокирующая проверка).

    На время микросекундной проверки замок берётся и сразу отпускается:
    это не мешает синтезу (он подождёт), но даёт достоверный ответ.
    Ошибка открытия считается «занято»: безопаснее не начинать обновление.
    """
    lock = FileLock(path)
    try:
        if lock.acquire(blocking=False):
            lock.release()
            return False
    except LockError:
        return True
    return True
