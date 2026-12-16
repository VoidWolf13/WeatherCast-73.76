#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автообновление WeatherCast 73.76.

Модуль не зависит от Qt и от weather.py: его импортирует GUI, а тот же файл
собирается в отдельный маленький `WeatherCastUpdater.exe` (onefile).
Помощник (helper) запускается из временной копии, поэтому может заменить
программные файлы в рабочей папке, включая сам `WeatherCastUpdater.exe`.

Схема:
  1. `--check-stage`: GitHub API → сравнение semver → скачивание zip во
     временный `.update/<версия>.zip.part` → SHA-256/размер → безопасная
     распаковка в `.update/<версия>` → state.json.
  2. `--apply`: ждёт завершения старого процесса, берёт общий замок синтеза
     `.synthesis.lock`, переносит старые программные файлы в `.backup/...`,
     ставит новые из staging, запускает новую версию. При любой ошибке —
     откат и запуск старой. Пользовательские данные (config.json,
     runstate.json, weather.log, ПОГОДА.wav, update.log) не трогаются.
  3. Новая версия при старте пишет `.update/booted.json` — helper по нему
     убеждается, что она действительно запустилась.

Синтез (`weather.run()`), в свою очередь, держит тот же `.synthesis.lock`
на всё время создания файла. Поэтому helper не начнёт замену, пока идёт
синтез; новый синтез не стартует, пока идёт замена.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from urllib.parse import urlparse

import applock

APP_NAME = "WeatherCast 73.76"
REPO = "VoidWolf13/WeatherCast-73.76"
DEFAULT_API_URL = (
    "https://api.github.com/repos/VoidWolf13/WeatherCast-73.76/releases?per_page=30"
)
API_ENV = "WEATHERCAST_UPDATE_API"
USER_AGENT = "WeatherCast-73.76-updater"


def _ssl_context():
    """Контекст HTTPS с собственным набором корневых сертификатов.

    На Windows встроенный Python/PyInstaller не всегда видит корневой
    сертификат цепочки GitHub (Sectigo/USERTrust), и проверка падает с
    CERTIFICATE_VERIFY_FAILED. certifi лежит в helper-е и не зависит от
    системного хранилища; если его нет — используем системный контекст."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa
        return ssl.create_default_context()
ASSET_RE = re.compile(r"^WeatherCast-73\.76-(\d+\.\d+\.\d+)-win64\.zip$")
VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")

CHECK_INTERVAL_S = 6 * 3600
FAILED_RETRY_S = 24 * 3600
LOCK_WAIT_S = 900.0
PRE_LOCK_TIMEOUT_S = 5.0
# Реальный максимум helper-а после записи applying: 2×pre-lock (10) +
# wait_pid (60) + boot (30) + замена; 300 с — с запасом. Если helper убит,
# состояние applying старше TTL считается мусором и не блокирует повтор.
APPLY_TTL_S = 300.0
HEALTH_SETTLE_S = 2.0
BOOT_TIMEOUT_S = 30.0
SAFE_WINDOW_S = 600
HELPER_NAME = "WeatherCastUpdater.exe"
UPDATE_DIR = ".update"
BACKUP_DIR = ".backup"
STATE_NAME = "state.json"
TXN_NAME = "txn.json"
BOOT_NAME = "booted.json"
ZIP_PREFIX = "WeatherCast-73.76-"
ZIP_SUFFIX = "-win64.zip"
SYNTH_LOCK_NAME = ".synthesis.lock"
PROTECTED_NAMES = {
    "config.json", "runstate.json", "weather.log", "ПОГОДА.wav", "update.log",
    ".update", ".backup", ".synthesis.lock", ".gui.lock",
    ".runstate.json.lock", "runstate.json.lock", "config.json.lock",
}
MAX_ZIP_UNCOMPRESSED = 4 * 1024 ** 3
MAX_ZIP_MEMBERS = 100000


class UpdateError(Exception):
    """Ошибка обновления, пригодная для показа в журнале."""


# ================================================================ версии
def normalize_version(value):
    """'v0.28.0' → '0.28.0'; None, если это не трёхкомпонентная версия."""
    if not isinstance(value, str):
        return None
    m = VERSION_RE.fullmatch(value.strip())
    if not m:
        return None
    return "%d.%d.%d" % tuple(int(x) for x in m.groups())


def parse_version(value):
    v = normalize_version(value)
    if not v:
        return None
    return tuple(int(x) for x in v.split("."))


def is_newer(candidate, current):
    a, b = parse_version(candidate), parse_version(current)
    if a is None or b is None:
        return False
    return a > b


def _read_version_file(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            line = fh.readline().strip()
        return normalize_version(line)
    except Exception:  # noqa
        return None


# ================================================================ пути/время
def update_dir(base):
    return os.path.join(os.path.abspath(base), UPDATE_DIR)


def stage_dir(base, version):
    return os.path.join(update_dir(base), normalize_version(version) or str(version))


def state_path(base):
    return os.path.join(update_dir(base), STATE_NAME)


def txn_path(base):
    return os.path.join(update_dir(base), TXN_NAME)


def boot_path(base):
    return os.path.join(update_dir(base), BOOT_NAME)


def log_path(base):
    return os.path.join(os.path.abspath(base), "update.log")


def synthesis_lock_path(base):
    return os.path.join(os.path.abspath(base), SYNTH_LOCK_NAME)


def _ensure_update_dir(base):
    os.makedirs(update_dir(base), exist_ok=True)


def _now():
    return time.time()


def _fmt_time(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:  # noqa
        return "?"


def append_log(path, msg):
    if not path:
        return
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa
        pass


def _log_cb(path):
    def _log(msg):
        append_log(path, msg)
    return _log


# ================================================================ state.json
def _atomic_json(path, data):
    """Атомарная запись JSON (tmp + replace), с повтором на Windows."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".",
                                   suffix=".tmp", dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last = None
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                tmp = None
                return True
            except OSError as e:  # noqa
                last = e
                time.sleep(0.02 * (attempt + 1))
        raise last
    except Exception:  # noqa
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def _read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa
        return {}


def _sanitize_state(data):
    if not isinstance(data, dict):
        return {}
    out = dict(data)
    for key in ("last_check", "last_error_at", "staged_at", "failed_at",
                "applying_at", "installed_at"):
        if key in out:
            v = out.get(key)
            try:
                out[key] = float(v) if v is not None else 0.0
            except (TypeError, ValueError):
                out[key] = 0.0
    for key in ("latest_version", "staged_version", "failed_version",
                "installed_version", "applying", "last_error",
                "staged_sha256"):
        v = out.get(key)
        if v is not None and not isinstance(v, str):
            out[key] = ""
    if "available" in out and not isinstance(out["available"], bool):
        out["available"] = bool(out["available"])
    return out


def read_state(base):
    return _sanitize_state(_read_json(state_path(base)))


def _state_lock(base):
    _ensure_update_dir(base)
    return applock.FileLock(os.path.join(update_dir(base), "state.lock"))


def update_state(base, **changes):
    """Прочитать state под замком, изменить и атомарно записать."""
    _ensure_update_dir(base)
    lock = _state_lock(base)
    try:
        if not lock.acquire(blocking=True, timeout=10.0):
            return False
    except applock.LockError:
        return False
    try:
        state = read_state(base)
        state.update(changes)
        return _atomic_json(state_path(base), _sanitize_state(state))
    finally:
        lock.release()


def _safe_state(base, **changes):
    try:
        return update_state(base, **changes)
    except Exception:  # noqa
        return False


# ================================================================ GitHub API
def api_url():
    return os.environ.get(API_ENV) or DEFAULT_API_URL


def _allow_local_http():
    """http-ассеты допускаем только при подменённом API (тесты/локальный стенд)."""
    return bool(os.environ.get(API_ENV))


def _validate_asset_url(url):
    if not isinstance(url, str):
        raise UpdateError("нет ссылки на архив обновления")
    p = urlparse(url)
    if p.scheme == "https":
        return
    host = (p.hostname or "").lower()
    if _allow_local_http() and p.scheme == "http" and host in (
            "127.0.0.1", "localhost", "::1"):
        return
    raise UpdateError("ссылка на архив обновления не HTTPS: %s" % url)


def _fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=_ssl_context()) as r:
            raw = r.read()
        data = json.loads(raw.decode("utf-8"))
        return data
    except urllib.error.HTTPError as e:
        extra = ""
        try:
            body = e.read(300).decode("utf-8", "replace")
            if body:
                extra = ": " + body
        except Exception:  # noqa
            pass
        raise UpdateError("GitHub API вернул HTTP %s%s" % (e.code, extra))
    except Exception as e:  # noqa
        raise UpdateError("не удалось проверить обновления: %s" % e)


def fetch_latest_release():
    """Последний не-draft/не-prerelease релиз с максимальной semver.

    Возвращает словарь с версией, тегом и данными ассета. Если у релиза
    нет подходящего ассета/SHA-256, это не ошибка проверки: поле asset_error
    разберёт `check_and_stage` только тогда, когда версия новее текущей.
    """
    data = _fetch_json(api_url())
    if not isinstance(data, list):
        raise UpdateError("GitHub API вернул не список релизов")
    best = None
    for rel in data:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        v = normalize_version(rel.get("tag_name"))
        if not v:
            continue
        if best is None or is_newer(v, best["version"]):
            best = {
                "version": v,
                "tag": rel.get("tag_name") or v,
                "title": rel.get("name") or "",
                "html_url": rel.get("html_url") or "",
                "asset_name": "%s%s%s" % (ZIP_PREFIX, v, ZIP_SUFFIX),
                "url": None,
                "size": 0,
                "sha256": None,
                "asset_error": None,
                "_assets": rel.get("assets"),
            }
    if best is None:
        raise UpdateError("в GitHub нет опубликованных релизов")
    assets = best.pop("_assets", None)
    if not isinstance(assets, list) or not assets:
        best["asset_error"] = "в релизе v%s нет файлов" % best["version"]
        return best
    asset = None
    for a in assets:
        if isinstance(a, dict) and a.get("name") == best["asset_name"]:
            asset = a
            break
    if asset is None:
        best["asset_error"] = ("в релизе v%s нет файла %s"
                               % (best["version"], best["asset_name"]))
        return best
    digest = asset.get("digest")
    sha = ""
    if isinstance(digest, str) and digest.startswith("sha256:"):
        sha = digest[7:].strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        best["asset_error"] = ("у файла %s нет SHA-256 digest — "
                               "автоустановка отключена" % best["asset_name"])
        return best
    url = asset.get("browser_download_url")
    size = asset.get("size")
    try:
        size = int(size) if size else 0
    except (TypeError, ValueError):
        size = 0
    best.update({
        "url": url if isinstance(url, str) else "",
        "size": max(0, size),
        "sha256": sha,
    })
    if not best["url"]:
        best["asset_error"] = "у файла нет ссылки для скачивания"
    return best


# ================================================================ загрузка/распаковка
def _sha256_file(path, cb=None):
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
            if cb:
                cb(total)
    return h.hexdigest(), total


def _zip_parts(name):
    """Нормализовать имя элемента zip; вернуть части пути или None."""
    if not isinstance(name, str) or not name or "\x00" in name:
        return None
    s = name.replace("\\", "/")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return None
    parts = []
    for part in s.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return parts


def _zip_common_root(infos):
    """Если все файлы лежат в одной верхней папке — вернуть её имя."""
    common = None
    for info in infos:
        if info.is_dir():
            continue
        parts = _zip_parts(info.filename)
        if not parts or len(parts) < 2:
            return ""
        if common is None:
            common = parts[0]
        elif parts[0] != common:
            return ""
    return common or ""


def _extract_zip(zip_path, dest, expected_version):
    """Безопасно распаковать zip и проверить VERSION/состав релиза."""
    if os.path.exists(dest):
        shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if not infos:
                raise UpdateError("архив обновления пуст")
            if len(infos) > MAX_ZIP_MEMBERS:
                raise UpdateError("в архиве слишком много файлов")
            total = 0
            seen = set()
            safe = []
            for info in infos:
                parts = _zip_parts(info.filename)
                if parts is None:
                    raise UpdateError("небезопасный путь в архиве: %r" % info.filename)
                if not parts:
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise UpdateError("симлинки в архиве запрещены")
                if info.file_size < 0:
                    raise UpdateError("некорректный размер в архиве")
                total += info.file_size
                if total > MAX_ZIP_UNCOMPRESSED:
                    raise UpdateError("архив слишком большой после распаковки")
                norm = "/".join(parts)
                if norm in seen:
                    raise UpdateError("дублирующийся путь в архиве: %s" % norm)
                seen.add(norm)
                safe.append((info, parts))
            root = _zip_common_root(infos)
            root_parts = len(root.split("/")) if root else 0
            os.makedirs(dest, exist_ok=True)
            for info, parts in safe:
                if root_parts:
                    parts = parts[root_parts:]
                    if not parts:
                        continue
                target = os.path.join(dest, *parts)
                if os.path.commonpath([os.path.abspath(dest),
                                       os.path.abspath(target)]) != os.path.abspath(dest):
                    raise UpdateError("небезопасный путь в архиве: %r" % info.filename)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
                if os.name != "nt":
                    mode = (info.external_attr >> 16) & 0o777
                    if mode:
                        try:
                            os.chmod(target, mode)
                        except OSError:
                            pass
    except UpdateError:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    except Exception as e:  # noqa
        shutil.rmtree(dest, ignore_errors=True)
        raise UpdateError("не удалось распаковать архив: %s" % e)
    ver = _read_version_file(os.path.join(dest, "VERSION"))
    if ver != expected_version:
        shutil.rmtree(dest, ignore_errors=True)
        raise UpdateError("VERSION в архиве %r не совпадает с ожидаемой %s"
                          % (ver, expected_version))
    if not os.path.isfile(os.path.join(dest, "WeatherCast-73.76.exe")):
        shutil.rmtree(dest, ignore_errors=True)
        raise UpdateError("в архиве нет WeatherCast-73.76.exe")
    if not os.path.isdir(os.path.join(dest, "_internal")):
        shutil.rmtree(dest, ignore_errors=True)
        raise UpdateError("в архиве нет каталога _internal")
    if os.name != "nt":
        # Исполняемый бит в zip с Windows может отсутствовать; helper должен
        # уметь запустить новую версию и на POSIX-стенде.
        for name in ("WeatherCast-73.76.exe", HELPER_NAME):
            p = os.path.join(dest, name)
            if os.path.isfile(p):
                try:
                    os.chmod(p, 0o755)
                except OSError:
                    pass
    return dest


def valid_stage(stage, version):
    version = normalize_version(version)
    if not version:
        return False
    stage = os.path.abspath(stage)
    return (os.path.isdir(stage)
            and _read_version_file(os.path.join(stage, "VERSION")) == version
            and os.path.isfile(os.path.join(stage, "WeatherCast-73.76.exe"))
            and os.path.isdir(os.path.join(stage, "_internal")))


def download_and_stage(base, release, log=None, attempts=2):
    """Скачать архив, проверить SHA-256/размер, безопасно распаковать в stage."""
    log = log or (lambda _m: None)
    version = normalize_version(release.get("version"))
    if not version:
        raise UpdateError("некорректная версия релиза")
    if release.get("asset_error"):
        raise UpdateError(release["asset_error"])
    url = release.get("url")
    _validate_asset_url(url)
    expected_sha = release.get("sha256") or ""
    expected_size = int(release.get("size") or 0)
    _ensure_update_dir(base)
    ud = update_dir(base)
    zip_path = os.path.join(ud, "update-%s.zip.part" % version)
    extract_dir = os.path.join(ud, version + ".extract")
    stage = stage_dir(base, version)
    if os.path.exists(stage):
        shutil.rmtree(stage, ignore_errors=True)
    if os.path.exists(extract_dir):
        shutil.rmtree(extract_dir, ignore_errors=True)
    if expected_size:
        try:
            free = shutil.disk_usage(ud).free
            # zip + распакованная версия + запас; старые файлы при замене
            # не копируются, а переносятся, но запас на всякий случай нужен.
            need = int(expected_size * 3.0)
            if free < need:
                raise UpdateError(
                    "недостаточно места для обновления: свободно %.0f МБ, "
                    "нужно около %.0f МБ" % (free / 1048576.0, need / 1048576.0))
        except OSError:
            pass
    last_err = None
    for attempt in range(max(1, attempts)):
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/octet-stream",
            })
            log("Загружаю обновление %s (%.1f МБ)…"
                % (version, (expected_size or 0) / 1024.0 / 1024.0))
            h = hashlib.sha256()
            total = 0
            with urllib.request.urlopen(req, timeout=60,
                                        context=_ssl_context()) as r, \
                    open(zip_path, "wb") as fh:
                while True:
                    chunk = r.read(1024 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    h.update(chunk)
                    total += len(chunk)
            if expected_size and total != expected_size:
                raise UpdateError("размер архива %d вместо %d байт"
                                  % (total, expected_size))
            if h.hexdigest() != expected_sha:
                raise UpdateError("SHA-256 архива не совпадает с данными GitHub")
            _extract_zip(zip_path, extract_dir, version)
            if os.path.exists(stage):
                shutil.rmtree(stage, ignore_errors=True)
            os.replace(extract_dir, stage)
            if not valid_stage(stage, version):
                raise UpdateError("распакованное обновление не прошло проверку")
            try:
                os.remove(zip_path)
            except OSError:
                pass
            log("Обновление %s загружено и проверено" % version)
            return stage
        except Exception as e:  # noqa
            last_err = e
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
            if attempt + 1 < max(1, attempts):
                log("Повтор загрузки после ошибки: %s" % e)
                time.sleep(2)
    shutil.rmtree(extract_dir, ignore_errors=True)
    raise UpdateError(str(last_err) if last_err else "не удалось скачать обновление")


# ================================================================ очистка
def cleanup_old_stages(base, keep=None):
    """Убрать старые staging-каталоги, не трогая активные.

    Активные — это keep, state.staged_version и state.applying: apply может
    ждать замок синтеза, а check в это время не должен удалить его staging.
    """
    ud = update_dir(base)
    preserve = set()
    for v in (keep, read_state(base).get("staged_version"),
              read_state(base).get("applying")):
        nv = normalize_version(v)
        if nv:
            preserve.add(nv)
    try:
        names = os.listdir(ud)
    except OSError:
        return
    for name in names:
        p = os.path.join(ud, name)
        if name.endswith(".zip.part"):
            try:
                os.remove(p)
            except OSError:
                pass
            continue
        if name.endswith(".extract") or re.fullmatch(r"\d+\.\d+\.\d+", name):
            if name in preserve:
                continue
            shutil.rmtree(p, ignore_errors=True)


def cleanup_old_backups(base, keep=1):
    """Оставить только последние keep каталогов .backup (остальные удалить)."""
    bd = os.path.join(os.path.abspath(base), BACKUP_DIR)
    try:
        names = [n for n in os.listdir(bd)
                 if os.path.isdir(os.path.join(bd, n))]
    except OSError:
        return
    dirs = []
    for n in names:
        try:
            dirs.append((os.path.getmtime(os.path.join(bd, n)), n))
        except OSError:
            pass
    dirs.sort(reverse=True)
    for _, n in dirs[max(0, int(keep)):]:
        shutil.rmtree(os.path.join(bd, n), ignore_errors=True)


# ================================================================ проверка
def _check_lock(base):
    _ensure_update_dir(base)
    return applock.FileLock(os.path.join(update_dir(base), "check.lock"))


def failed_recent(state, version, now=None):
    """Недавняя неудачная установка этой версии (автоповтор откладывается)."""
    if state.get("failed_version") != version:
        return False
    now = time.time() if now is None else now
    ts = float(state.get("failed_at") or 0)
    return ts > 0 and now - ts < FAILED_RETRY_S


# внутреннее имя для обратной совместимости
_failed_recent = failed_recent


def synthesis_busy(base):
    """Идёт ли синтез (GUI/CLI) или замена файлов — по общему замку."""
    return applock.is_locked(synthesis_lock_path(base))


def current_version(base):
    """Версия, записанная в VERSION рядом с программой (или '')."""
    return _read_version_file(os.path.join(os.path.abspath(base), "VERSION")) or ""


def check_busy(base):
    """Идёт ли check/загрузка обновления (по .update/check.lock)."""
    p = os.path.join(update_dir(base), "check.lock")
    if not os.path.exists(p):
        return False
    return applock.is_locked(p)


def location_problem(base):
    """Почему папка не подходит для автообновления ('' — подходит).

    На Windows отсекаем UNC/сетевые диски: межпроцессные блокировки и
    атомарная замена на SMB ненадёжны. На остальных ОС проверка не нужна.
    """
    if os.name != "nt":
        return ""
    b = os.path.abspath(base)
    if b.startswith("\\\\"):
        return "сетевая папка (UNC)"
    drive = os.path.splitdrive(b)[0]
    if not drive:
        return ""
    try:
        import ctypes
        t = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")
        if t == 4:
            return "сетевой диск"
        if t == 5:
            return "CD-ROM"
    except Exception:  # noqa
        pass
    return ""


def kill_process_tree(proc, timeout=5.0):
    """Остановить helper вместе с дочерним процессом PyInstaller onefile.

    На Windows onefile-помощник — это bootloader-родитель + Python-ребёнок;
    terminate() родителя может оставить ребёнка, который продолжит замену.
    Поэтому Windows — taskkill /T, POSIX — killpg (helper запускается в своей
    сессии). Для обычного Popen без pid — fallback terminate().
    """
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and pid:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                           timeout=timeout)
        except Exception:  # noqa
            try:
                proc.terminate()
            except Exception:  # noqa
                pass
    else:
        try:
            if pid:
                import signal
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except OSError:
                    proc.terminate()
            else:
                proc.terminate()
        except Exception:  # noqa
            pass
    try:
        proc.wait(timeout=timeout)
    except Exception:  # noqa
        if os.name != "nt" and pid:
            try:
                import signal
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:  # noqa
                pass
        else:
            try:
                proc.kill()
            except Exception:  # noqa
                pass
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa
            pass


def check_and_stage(base, current_version, force=False, log=None,
                    interval=CHECK_INTERVAL_S):
    """Проверить GitHub и скачать подходящий релиз в staging.

    Возвращает dict; ok=False при ошибке, busy=True если проверка уже идёт.
    last_check выставляется и при ошибке, чтобы не долбить API каждую минуту;
    ручная проверка передаёт force=True.
    """
    log = log or (lambda _m: None)
    base = os.path.abspath(base)
    if location_problem(base):
        return {"ok": False,
                "error": "автообновление недоступно: %s" % location_problem(base)}
    try:
        _ensure_update_dir(base)
        lock = _check_lock(base)
        if not lock.acquire(blocking=False):
            if getattr(lock, "open_error", None) is not None:
                return {"ok": False,
                        "error": "не удалось открыть замок проверки: %s"
                                 % lock.open_error}
            return {"ok": True, "busy": True}
    except Exception as e:  # noqa
        return {"ok": False,
                "error": "не удалось подготовить каталог обновления: %s" % e}
    try:
        state = read_state(base)
        now = time.time()
        # Зависший applying от убитого helper-а не должен блокировать
        # проверку/повтор дольше реального максимума helper-а.
        try:
            applying_at = float(state.get("applying_at") or 0)
        except (TypeError, ValueError):
            applying_at = 0.0
        if state.get("applying") and (not applying_at
                                      or now - applying_at >= APPLY_TTL_S):
            _safe_state(base, applying="", applying_at=0.0)
            state = read_state(base)
        if not force and state.get("last_check"):
            try:
                if now - float(state["last_check"]) < interval:
                    return {"ok": True, "skipped": "interval",
                            "latest": state.get("latest_version") or ""}
            except (TypeError, ValueError):
                pass
        cur = normalize_version(current_version)
        if not cur:
            err = "не удалось определить текущую версию: %r" % (current_version,)
            _safe_state(base, last_check=now, last_error=err, last_error_at=now)
            return {"ok": False, "error": err}
        try:
            latest = fetch_latest_release()
        except Exception as e:  # noqa
            err = str(e)
            _safe_state(base, last_check=now, last_error=err, last_error_at=now)
            log("Проверка обновлений не удалась: %s" % err)
            return {"ok": False, "error": err}
        lv = latest["version"]
        if not is_newer(lv, cur):
            _safe_state(base, last_check=now, latest_version=lv,
                        available=False, last_error=None, last_error_at=0.0,
                        staged_version="", staged_at=0.0, staged_sha256="")
            cleanup_old_stages(base, keep=None)
            log("Установлена последняя версия: %s (последний релиз %s)" % (cur, lv))
            return {"ok": True, "up_to_date": True, "latest": lv}
        if latest.get("asset_error"):
            err = latest["asset_error"]
            _safe_state(base, last_check=now, latest_version=lv,
                        available=True, last_error=err, last_error_at=now)
            log("Обновление %s недоступно: %s" % (lv, err))
            return {"ok": False, "error": err, "version": lv}
        if state.get("staged_version") == lv and valid_stage(stage_dir(base, lv), lv):
            _safe_state(base, last_check=now, latest_version=lv, available=True,
                        last_error=None, last_error_at=0.0)
            log("Обновление %s уже подготовлено" % lv)
            return {"ok": True, "version": lv, "staged": True}
        if _failed_recent(state, lv, now) and not force:
            msg = ("версия %s уже не установилась; повтор через 24 часа "
                   "или вручную" % lv)
            _safe_state(base, last_check=now, latest_version=lv, available=True,
                        last_error=msg, last_error_at=now)
            log(msg)
            return {"ok": True, "version": lv, "failed_recent": True}
        try:
            stage = download_and_stage(base, latest, log=log)
        except Exception as e:  # noqa
            err = str(e)
            _safe_state(base, last_check=now, latest_version=lv, available=True,
                        last_error=err, last_error_at=now,
                        staged_version=None, staged_at=0.0, staged_sha256="")
            log("Не удалось загрузить обновление %s: %s" % (lv, err))
            return {"ok": False, "error": err, "version": lv}
        _safe_state(base, last_check=now, latest_version=lv, available=True,
                    staged_version=lv, staged_at=time.time(),
                    staged_sha256=latest.get("sha256") or "",
                    last_error=None, last_error_at=0.0)
        # Старые версии staging больше не нужны; текущая остаётся до apply.
        cleanup_old_stages(base, keep=lv)
        return {"ok": True, "version": lv, "staged": True}
    finally:
        lock.release()


# ================================================================ helper apply
def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not h:
            return False
        try:
            return kernel32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # На Linux завершившийся, но не пожданный процесс остаётся зомби:
    # os.kill(pid, 0) продолжает быть успешным. Для helper-а это значило бы
    # «старый GUI ещё жив» до таймаута. Смотрим состояние в /proc.
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii") as fh:
            fields = fh.read().split()
        if len(fields) > 2 and fields[2] == "Z":
            return False
    except OSError:
        pass
    return True


def _wait_pid_exit(pid, timeout):
    end = time.time() + max(0.0, float(timeout))
    while time.time() < end:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _launch_exe(exe, cwd):
    exe = os.path.abspath(exe)
    if not os.path.isfile(exe):
        raise UpdateError("не найден запускаемый файл: %s" % exe)
    flags = 0
    extra = {}
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        extra["start_new_session"] = True
    return subprocess.Popen([exe], cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            close_fds=True, creationflags=flags, **extra)


def mark_booted(base, version):
    """Отметка новой версии: helper ждёт её после запуска."""
    try:
        _ensure_update_dir(base)
        return _atomic_json(boot_path(base), {
            "version": normalize_version(version) or str(version),
            "pid": os.getpid(),
            "ts": time.time(),
        })
    except Exception:  # noqa
        return False


def read_booted(base):
    d = _read_json(boot_path(base))
    if not isinstance(d, dict):
        return {}
    v = normalize_version(d.get("version"))
    return {"version": v} if v else {}


def _remove_path(p):
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p, ignore_errors=True)
    else:
        try:
            os.remove(p)
        except OSError:
            pass


def _is_protected(name):
    return name.casefold() in {x.casefold() for x in PROTECTED_NAMES}


def _entries_to_swap(stage):
    names = []
    for name in sorted(os.listdir(stage)):
        if name in (".", "..") or _is_protected(name):
            continue
        names.append(name)
    return names


def _rollback(target, backup, moved_old, moved_new):
    """Вернуть старые программные файлы; вернуть список ошибок."""
    errors = []
    for name in reversed(moved_new):
        p = os.path.join(target, name)
        try:
            if os.path.lexists(p):
                _remove_path(p)
        except Exception as e:  # noqa
            errors.append("удалить %s: %s" % (name, e))
    for name in reversed(moved_old):
        src = os.path.join(backup, name)
        dst = os.path.join(target, name)
        try:
            if os.path.lexists(src):
                if os.path.lexists(dst):
                    _remove_path(dst)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.replace(src, dst)
        except Exception as e:  # noqa
            errors.append("вернуть %s: %s" % (name, e))
    return errors


def _boot_wait(proc, base, new_version, timeout):
    """True — новая версия стартовала; False — упала/не запустилась."""
    end = time.time() + max(0.5, float(timeout))
    while time.time() < end:
        b = read_booted(base)
        if b.get("version") == new_version:
            return True, "booted"
        if proc is not None and proc.poll() is not None:
            b = read_booted(base)
            if b.get("version") == new_version:
                return True, "booted"
            return False, "exited"
        time.sleep(0.2)
    if read_booted(base).get("version") == new_version:
        return True, "booted"
    if proc is not None and proc.poll() is not None:
        return False, "exited"
    # Процесс жив, но boot-маркера нет: это не доказательство успеха.
    # apply_update остановит такой процесс и откатит версию.
    return False, "alive-without-marker"


def apply_update(target, stage, new_version, old_version=None, wait_pid=None,
                 wait_timeout=60.0, ready_file=None, log_path=None,
                 lock_timeout=LOCK_WAIT_S, boot_timeout=BOOT_TIMEOUT_S,
                 launch=True, health_settle=HEALTH_SETTLE_S):
    """Заменить программные файлы staging-версией. Возвращает dict.

    Пользовательские данные не входят в staging и не перемещаются.
    Ошибка ДО начала замены (занят синтез/check, старый PID не вышел, другой
    GUI, ошибка backup, staging изменился) не считается провалом версии:
    валидный staging сохраняется, failed_version не ставится, а старая версия
    при необходимости перезапускается. Ошибка ПОСЛЕ начала замены (включая
    health-check) — откат, пометка failed_version и очистка staging.
    """
    target = os.path.abspath(target)
    stage = os.path.abspath(stage)
    new_version = normalize_version(new_version) or str(new_version)
    log = _log_cb(log_path)
    old_version = normalize_version(old_version) or \
        _read_version_file(os.path.join(target, "VERSION")) or "unknown"
    result = {"ok": False, "version": new_version, "old_version": old_version,
              "rolled_back": False, "error": None, "backup": None,
              "transient": False}
    synth_lock = applock.FileLock(synthesis_lock_path(target))
    check_lock = None
    gui_lock = applock.FileLock(os.path.join(target, ".gui.lock"))
    synth_held = check_held = gui_held = False
    old_exited = wait_pid is None
    moved_old, moved_new = [], []
    backup = None
    txn_written = False
    swap_started = False
    dirty = False
    gui_busy = False

    def release_locks():
        nonlocal synth_held, check_held, gui_held
        if gui_held:
            gui_lock.release()
            gui_held = False
        if synth_held:
            synth_lock.release()
            synth_held = False
        if check_held and check_lock is not None:
            check_lock.release()
            check_held = False

    def fail(msg, launch_old=True):
        result["error"] = msg
        log("Ошибка обновления: %s" % msg)
        if dirty:
            errs = _rollback(target, backup, moved_old, moved_new)
            if errs:
                result["rolled_back"] = False
                result["error"] = msg + "; откат неполный: " + "; ".join(errs)
                log("ОТКАТ НЕПОЛНЫЙ: %s" % "; ".join(errs))
            else:
                result["rolled_back"] = True
                log("Откат на версию %s выполнен" % old_version)
        if (not dirty or result.get("rolled_back")) and txn_written:
            try:
                os.remove(txn_path(target))
            except OSError:
                pass
        # Ошибка до переноса первого нового файла — транзиентная: старые
        # файлы либо не тронуты, либо возвращены; staging сохраняем, failed
        # не ставим. После переноса первого нового файла версия считается
        # неудачной (swap_started).
        result["transient"] = bool(not swap_started
                                   and (not dirty or result.get("rolled_back")))
        stage_ok = valid_stage(stage, new_version)
        cleanup_stage = bool(swap_started or not stage_ok)
        if cleanup_stage:
            try:
                if os.path.isdir(stage) and os.path.commonpath(
                        [stage, update_dir(target)]) == update_dir(target):
                    shutil.rmtree(stage, ignore_errors=True)
            except Exception:  # noqa
                pass
        if os.path.isdir(target):
            changes = {
                "applying": "", "applying_at": 0.0,
                "last_error": result["error"], "last_error_at": time.time(),
            }
            if swap_started:
                changes.update(
                    failed_version=new_version, failed_at=time.time(),
                    staged_version="", staged_at=0.0, staged_sha256="",
                )
            elif not stage_ok:
                changes.update(staged_version="", staged_at=0.0,
                               staged_sha256="")
            # state пишем ДО снятия замков: check/cleanup не должны увидеть
            # промежуточное applying без причины.
            _safe_state(target, **changes)
        release_locks()
        # Старую версию запускаем только если файлы точно старые: при
        # неудачном откате лучше не запускать полузаменённый комплект.
        # При чужом GUI (gui_busy) старую версию не дублируем.
        if (launch and old_exited and launch_old
                and (not dirty or result.get("rolled_back"))):
            # Если пользователь успел запустить GUI, пока мы ждали замок,
            # не открываем второй экземпляр старой версии.
            probe = applock.FileLock(os.path.join(target, ".gui.lock"))
            can_launch = False
            try:
                if probe.acquire(blocking=False):
                    can_launch = True
                    probe.release()
                elif probe.open_error is not None:
                    # Замок не читается — это не доказательство чужого GUI;
                    # лучше вернуть окно, чем оставить пользователя без него.
                    can_launch = True
            except Exception:  # noqa
                can_launch = False
            if not can_launch:
                log("Другой экземпляр GUI уже запущен; старую версию не запускаю")
            else:
                exe = os.path.join(target, "WeatherCast-73.76.exe")
                if os.path.isfile(exe):
                    try:
                        _launch_exe(exe, target)
                    except Exception as e:  # noqa
                        log("Не удалось перезапустить старую версию: %s" % e)
        return result

    try:
        if not os.path.isdir(target):
            raise UpdateError("каталог программы не найден: %s" % target)
        if not valid_stage(stage, new_version):
            raise UpdateError("подготовленное обновление неполное или повреждено")
        try:
            check_lock = _check_lock(target)
        except Exception as e:  # noqa
            raise UpdateError("не удалось открыть замок проверки: %s" % e)
        _safe_state(target, applying=new_version, applying_at=time.time())
        pre_timeout = min(float(lock_timeout), PRE_LOCK_TIMEOUT_S)
        # 1) Не даём check/cleanup работать параллельно с apply. Замки берём
        # ДО ready-файла: GUI остаётся открытым, пока helper ждёт check/синтез;
        # если занято дольше pre_timeout — helper выходит с кодом 2, а GUI
        # продолжает работу (и слот не пропадает). После ready ждать долго
        # уже нечего, кроме завершения старого PID.
        if not check_lock.acquire(blocking=True, timeout=pre_timeout):
            raise UpdateError("идёт проверка/загрузка обновления; "
                              "установка отложена")
        check_held = True
        # 2) Ждём завершения синтеза (CLI/планировщик).
        if not synth_lock.acquire(blocking=True, timeout=pre_timeout):
            raise UpdateError("идёт синтез; установка отложена")
        synth_held = True
        # GUI ждёт ready-файл и только потом закрывается; до этого момента
        # мы не имеем права менять файлы.
        if ready_file:
            try:
                ok_ready = _atomic_json(ready_file, {"pid": os.getpid(),
                                                     "ts": time.time()})
            except Exception as e:  # noqa
                raise UpdateError("не удалось записать ready-файл помощника: %s"
                                  % e)
            if not ok_ready:
                raise UpdateError("не удалось записать ready-файл помощника")
        if wait_pid is not None and not _wait_pid_exit(wait_pid, wait_timeout):
            raise UpdateError("старый процесс %s не завершился за %.0f с"
                              % (wait_pid, wait_timeout))
        old_exited = True
        # 3) Не меняем файлы под другим окном GUI. Его замок живёт в
        # WRITE_DIR; при writable-цели это .gui.lock в корне установки.
        if not gui_lock.acquire(blocking=False):
            if getattr(gui_lock, "open_error", None) is not None:
                raise UpdateError("не удалось открыть GUI-замок: %s"
                                  % gui_lock.open_error)
            gui_busy = True
            raise UpdateError("другой экземпляр GUI уже запущен; "
                              "установка отложена")
        gui_held = True
        if not valid_stage(stage, new_version):
            raise UpdateError("staging изменился до начала замены")
        entries = _entries_to_swap(stage)
        if not entries:
            raise UpdateError("в staging нет программных файлов")
        if "WeatherCast-73.76.exe" not in entries or "_internal" not in entries:
            raise UpdateError("в staging нет exe/_internal")
        base_backup = os.path.join(target, BACKUP_DIR)
        os.makedirs(base_backup, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = os.path.join(base_backup, "%s-%s" % (old_version, stamp))
        n = 1
        while os.path.exists(backup):
            backup = os.path.join(base_backup, "%s-%s-%d" % (old_version, stamp, n))
            n += 1
        os.makedirs(backup, exist_ok=True)
        result["backup"] = backup
        _atomic_json(txn_path(target), {
            "phase": "swapping", "target": target, "stage": stage,
            "backup": backup, "new_version": new_version,
            "old_version": old_version, "entries": entries,
            "started": time.time(),
        })
        txn_written = True
        log("Заменяю программные файлы: %s → %s" % (old_version, new_version))
        for name in entries:
            dst = os.path.join(target, name)
            if os.path.lexists(dst):
                os.replace(dst, os.path.join(backup, name))
                moved_old.append(name)
                dirty = True
        for name in entries:
            src = os.path.join(stage, name)
            dst = os.path.join(target, name)
            if not os.path.exists(src):
                raise UpdateError("исчез файл staging: %s" % name)
            if os.path.lexists(dst):
                raise UpdateError("место назначения занято: %s" % dst)
            os.replace(src, dst)
            moved_new.append(name)
            swap_started = True
        if not (_read_version_file(os.path.join(target, "VERSION")) == new_version
                and os.path.isfile(os.path.join(target, "WeatherCast-73.76.exe"))
                and os.path.isdir(os.path.join(target, "_internal"))):
            raise UpdateError("после замены не сходится версия/состав файлов")
        # Запуск новой версии и health-check. Boot-маркер старого запуска
        # удаляем, иначе helper принял бы его за успешный старт новой.
        try:
            if os.path.exists(boot_path(target)):
                os.remove(boot_path(target))
        except OSError:
            pass
        proc = None
        if launch:
            # Новый GUI должен суметь взять .gui.lock, поэтому отпускаем его
            # непосредственно перед запуском (замена уже завершена).
            if gui_held:
                gui_lock.release()
                gui_held = False
            proc = _launch_exe(os.path.join(target, "WeatherCast-73.76.exe"), target)
            ok_boot, why = _boot_wait(proc, target, new_version, boot_timeout)
            log("Health-check новой версии: %s" % why)
            if ok_boot and proc is not None and health_settle > 0:
                # Маркер пишется в main() до app.exec(); проверяем, что GUI
                # не упал сразу после старта (а не только что маркер появился).
                try:
                    proc.wait(timeout=health_settle)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    ok_boot = False
                    why = "exited-after-marker"
            if not ok_boot:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=10)
                    except Exception:  # noqa
                        try:
                            proc.kill()
                            proc.wait(timeout=5)
                        except Exception:  # noqa
                            pass
                    log("Процесс новой версии остановлен после неудачного health-check")
                raise UpdateError("новая версия не запустилась (%s)" % why)
        try:
            if txn_written and os.path.exists(txn_path(target)):
                os.remove(txn_path(target))
        except OSError:
            pass
        if os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)
        result.update(ok=True, error=None)
        _safe_state(
            target, applying="", applying_at=0.0,
            staged_version="", staged_at=0.0, staged_sha256="",
            available=False, installed_version=new_version,
            installed_at=time.time(), last_error="", last_error_at=0.0,
            failed_version="", failed_at=0.0,
        )
        cleanup_old_backups(target, keep=1)
        log("Обновление %s установлено, новая версия запущена" % new_version)
        return result
    except Exception as e:  # noqa
        return fail(str(e), launch_old=not gui_busy)
    finally:
        release_locks()


# ================================================================ запуск helper-а
def _helper_source(base):
    """Откуда брать helper: exe в готовой сборке или updater.py в исходниках."""
    if getattr(sys, "frozen", False):
        p = os.path.join(os.path.abspath(base), HELPER_NAME)
        return p if os.path.isfile(p) else None
    p = os.path.join(os.path.abspath(base), "updater.py")
    return p if os.path.isfile(p) else None


def prepare_helper(base):
    """Скопировать helper во временный каталог; вернуть (cmd, tempdir).

    Копия нужна, чтобы helper не был заперт внутри заменяемой папки и мог
    обновить в том числе сам WeatherCastUpdater.exe.
    """
    src = _helper_source(base)
    if not src:
        raise UpdateError("не найден помощник обновления (%s)" % HELPER_NAME)
    td = tempfile.mkdtemp(prefix="WeatherCastUpdater-")
    try:
        if src.lower().endswith(".exe"):
            dst = os.path.join(td, "WeatherCastUpdater.exe")
            shutil.copy2(src, dst)
            cmd = [dst]
        else:
            dst = os.path.join(td, "updater.py")
            shutil.copy2(src, dst)
            for extra in ("applock.py",):
                ep = os.path.join(os.path.abspath(base), extra)
                if os.path.isfile(ep):
                    shutil.copy2(ep, os.path.join(td, extra))
            cmd = [sys.executable, dst]
        return cmd, td
    except Exception:
        shutil.rmtree(td, ignore_errors=True)
        raise


def start_helper(cmd, temp_dir, args=None, no_window=True):
    """Запустить helper отсоединённо; вернуть Popen."""
    full = list(cmd) + list(args or [])
    flags = 0
    if os.name == "nt" and no_window:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    extra = {}
    if os.name != "nt":
        extra["start_new_session"] = True
    try:
        return subprocess.Popen(full, cwd=temp_dir,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                close_fds=True, creationflags=flags, **extra)
    except Exception as e:  # noqa
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise UpdateError("не удалось запустить помощник обновления: %s" % e)


def cleanup_helper_temp(max_age=86400.0, exclude=None):
    """Убрать старые временные копии helper-а (запускаются раз в проверку)."""
    root = tempfile.gettempdir()
    now = time.time()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not name.startswith("WeatherCastUpdater-"):
            continue
        p = os.path.join(root, name)
        if exclude and os.path.abspath(p) == os.path.abspath(exclude):
            continue
        try:
            if now - os.path.getmtime(p) < max_age:
                continue
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


# ================================================================ CLI helper-а
def _current_version(target):
    return _read_version_file(os.path.join(target, "VERSION")) or ""


def main(argv=None):
    ap = argparse.ArgumentParser(prog="WeatherCastUpdater")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-stage", action="store_true",
                      help="проверить GitHub и подготовить обновление в .update")
    mode.add_argument("--apply", action="store_true",
                      help="заменить программные файлы подготовленным обновлением")
    ap.add_argument("--target", required=True, help="каталог установленной программы")
    ap.add_argument("--current-version", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--stage", default="")
    ap.add_argument("--new-version", default="")
    ap.add_argument("--old-version", default="")
    ap.add_argument("--wait-pid", type=int, default=None)
    ap.add_argument("--ready-file", default="")
    ap.add_argument("--log", default="")
    ap.add_argument("--boot-timeout", type=float, default=BOOT_TIMEOUT_S)
    ap.add_argument("--wait-timeout", type=float, default=60.0)
    ap.add_argument("--lock-timeout", type=float, default=LOCK_WAIT_S)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    target = os.path.abspath(args.target)
    lp = args.log or log_path(target)
    cleanup_helper_temp(exclude=os.path.dirname(os.path.abspath(sys.argv[0])))
    if args.check_stage:
        current = args.current_version or _current_version(target)
        res = check_and_stage(target, current, force=args.force, log=_log_cb(lp))
    else:
        if not args.stage or not args.new_version:
            res = {"ok": False, "error": "--apply требует --stage и --new-version"}
        else:
            res = apply_update(
                target, args.stage, args.new_version,
                old_version=args.old_version or None,
                wait_pid=args.wait_pid, wait_timeout=args.wait_timeout,
                ready_file=args.ready_file or None, log_path=lp,
                lock_timeout=args.lock_timeout,
                boot_timeout=args.boot_timeout,
            )
    if args.json:
        try:
            print(json.dumps(res, ensure_ascii=False))
        except Exception:  # noqa
            pass
    if res.get("ok"):
        return 0
    return 2 if res.get("transient") else 1


if __name__ == "__main__":
    sys.exit(main())
