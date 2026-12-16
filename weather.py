#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WeatherCast 73.76 — прогноз погоды для радиоэфира (Ростов-на-Дону, «Радио 7»).
Автор: AVAIM0013 (псевдоним).

Портативный: все пути считаются от каталога самого файла. Где запустил —
там и работает, никаких абсолютных путей и внешних конфигов.

Правила проекта (см. docs/RULES.md):
  • синтез речи, порядок выбора генератора задаёт интерфейс/конфиг:
      1. Edge TTS (Microsoft) — приоритетный; выбранный голос, без скрытой
         подмены другим голосом;
      2. gTTS (Google Translate) — резерв;
      3. Piper — офлайн-резерв.
    Если предыдущий недоступен — берётся следующий.
  • надёжность: любой сбой одного движка не должен валить эфир;
  • после изменений пересобирать exe под Windows.

Аудио (см. docs/RULES.md):
  фон WEATHER_2023_IIII.wav (35 с) + голос с задержкой 4 с; громкость голоса
  задаётся процентом синтезатора (100 % — целевой RMS первых 4 с сырого фона,
  см. VOICE_TARGET_RMS_DBFS и VOICE_CALIBRATION_DB), результат — ПОГОДА.wav
  рядом со скриптом.
"""

import os
import sys
import json
import re
import time
import threading
import argparse
import asyncio
import subprocess
import tempfile
import shutil
import urllib.request
import urllib.parse
import datetime
from contextlib import contextmanager

import applock

# Консольные подпроцессы (ffmpeg/ffprobe/piper) в GUI-сборке под Windows
# создают мелькающие окна cmd — CREATE_NO_WINDOW их прячет. На Linux флаг = 0.
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Хук для трансляции журнала в интерфейс (weather_gui.py подписывается сюда).
LOG_HOOK = None

# Хук обратной связи для прогресс-бара: что ядро делает прямо сейчас
# (этап конвейера, попытка Edge TTS, переход к резерву). Отдельно от журнала:
# в окно уходит короткая строка без времени, а в лог — подробности.
PROGRESS_HOOK = None

# Результат последнего синтеза: какой движок сработал и какие были пропущены.
# Заполняет synthesize(); читает интерфейс (weather_gui.py) для статуса «N/N».
LAST_RESULT = {}

# Фактически использованный голос последнего успешного синтеза (имя голоса
# Edge, «gTTS» или имя модели Piper). Нужен для калибровки громкости и
# диагностики: раньше в LAST_RESULT был только движок, и было не видно,
# что вместо Дмитрия сработала Светлана.
LAST_VOICE = None

# Состояние очереди Edge TTS: время последнего запроса и момент, до которого
# Edge не дёргаем после серии неудач. Нужно, чтобы не устраивать сервису
# шквал запросов из повторов (см. synth_edge).
_EDGE_LAST_REQUEST_AT = 0.0
_EDGE_COOLDOWN_UNTIL = 0.0

# Временные каталоги синтеза, созданные в этом процессе. run() убирает их
# в finally, чтобы %TEMP% не рос на несколько мегабайт после каждого выпуска.
_TMP_DIRS = []


def cleanup_tmp(since=0):
    """Удалить временные каталоги синтеза, созданные после позиции since."""
    while len(_TMP_DIRS) > since:
        d = _TMP_DIRS.pop()
        try:
            shutil.rmtree(d, ignore_errors=True)
        except Exception:  # noqa
            pass


# ---- кооперативная отмена ----
# terminate() потока оставляет висящие ffmpeg/piper и temp-файлы, поэтому
# GUI просит остановиться флагом, а синтез проверяет его между этапами.
class Cancelled(Exception):
    """Синтез прерван оператором."""


CANCEL = {"flag": False}


def request_cancel():
    CANCEL["flag"] = True


def reset_cancel():
    CANCEL["flag"] = False


def _check_cancel():
    if CANCEL["flag"]:
        raise Cancelled("Прервано оператором")


# Консоль Windows по умолчанию cp1251: русский текст и «→» в print() валят UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# ================================================================ пути (портативность)
# BASE — каталог для ЗАПИСИ (рядом с exe в сборке, иначе рядом со скриптом).
# RES  — каталог вложенных РЕСУРСОВ (в onefile-сборке это распакованный _MEIPASS).
if getattr(sys, "frozen", False):
    BASE = os.path.dirname(os.path.abspath(sys.executable))
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
    RES = BASE

def _early_log(msg):
    """ПРАВКА11 — след с первой секунды. Основной log() определён ниже
    и зависит от WRITE_DIR; если падение случится при импорте или в GUI
    до run(), обычный журнал не появится вовсе. Эта запись идёт сразу
    после вычисления путей, поэтому переживает любой более поздний сбой."""
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    # WEATHER_LOG_DIR — перенаправление раннего журнала. Нужно тестам: без него
    # каждый импорт weather в pytest оставлял в боевом weather.log строку
    # «=== старт ===», и настоящая история эфира тонула в мусоре.
    for d in (os.environ.get("WEATHER_LOG_DIR"), BASE, tempfile.gettempdir()):
        try:
            with open(os.path.join(d, "weather.log"), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            return
        except Exception:  # noqa
            continue

_early_log("=== старт: BASE=%s RES=%s frozen=%s ==="
           % (BASE, RES, bool(getattr(sys, "frozen", False))))

def _find(*rel):
    """Первый существующий путь из списка (сначала вложенные ресурсы, потом рядом)."""
    for r in rel:
        for root in (RES, BASE):
            p = os.path.join(root, r)
            if os.path.exists(p):
                return p
    return os.path.join(BASE, rel[0])

def _tool(name):
    """Путь к внешнему бинарнику: сначала рядом с программой (портативно),
    потом в PATH. Нужно потому, что на чистой Windows ffmpeg/ffprobe/piper
    в PATH не лежат, а в сборке лежат рядом с exe."""
    exe = name + (".exe" if os.name == "nt" else "")
    for root in (RES, BASE):
        p = os.path.join(root, exe)
        if os.path.exists(p):
            return p
    return shutil.which(name)

FFMPEG  = _tool("ffmpeg") or "ffmpeg"
FFPROBE = _tool("ffprobe") or "ffprobe"

BG_FILE  = _find("assets/WEATHER_2023_IIII.wav",
                 "Нужные файлы/WEATHER_2023_IIII.wav",
                 "WEATHER_2023_IIII.wav")
OUT_FILE = os.path.join(BASE, "ПОГОДА.wav")

# ПРАВКА3 — журнал: в сборке --windowed глушит print, поэтому события пишем
# в weather.log рядом с exe (иначе сбой синтеза неотличим от «не сработало»).
# print() обёрнут в try: при --windowed sys.stdout/stderr бывают None.
def _dir_writable(d):
    """Можно ли писать в каталог — проверяем пробным файлом.
    Нужно потому, что папка бывает доступна только на чтение (сетевая шара,
    смонтированный ISO, чужой диск), и тогда ни журнал, ни ПОГОДА.wav не создать."""
    try:
        if not d or not os.path.isdir(d):
            return False
        probe = os.path.join(d, ".wr_probe")
        with open(probe, "w") as fh:
            fh.write("1")
        os.remove(probe)
        return True
    except Exception:  # noqa
        return False

# ПРАВКА10 — каталог для ЗАПИСИ: сначала рядом с программой (портативность),
# а если туда нельзя — временный каталог. Иначе на шаре «только для чтения»
# молча пропадали и журнал, и готовый файл.
WRITE_DIR = BASE if _dir_writable(BASE) else tempfile.gettempdir()
LOG_FILE = os.path.join(WRITE_DIR, "weather.log")
# Замок на всё время создания файла. Его же берёт helper обновления:
# пока идёт синтез, замена программных файлов не начнётся, и наоборот.
SYNTH_LOCK = os.path.join(WRITE_DIR, ".synthesis.lock")

def log(msg):
    global LOG_FILE
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa
        # Каталог рядом с программой оказался недоступен — уводим журнал
        # во временный каталог, чтобы сбой не остался без следов.
        try:
            LOG_FILE = os.path.join(tempfile.gettempdir(), "weather.log")
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa
            pass
    try:
        print(line, file=sys.stderr)
    except Exception:  # noqa
        pass
    # Трансляция в окно интерфейса (если интерфейс подписан).
    if LOG_HOOK is not None:
        try:
            LOG_HOOK(line)
        except Exception:  # noqa
            pass


def progress(msg):
    """Короткая строка для интерфейса: что происходит сейчас.

    Не пишет в журнал и не роняет конвейер, если GUI уже закрыт."""
    if PROGRESS_HOOK is not None:
        try:
            PROGRESS_HOOK(msg)
        except Exception:  # noqa
            pass

# ================================================================ параметры
# Версия и статус сборки — показываются в --show-config, /status и в журнале.
# Схема: патч (+0.0.1) — мелкие правки, минор (+0.1.0) — новый блок/функция,
# мажор (+1.0.0) — смена формата эфира. 0.x — бета, 1.0 — боевой релиз.
# Версия и статус — ЕДИНЫЙ ИСТОЧНИК: файл VERSION рядом с программой
# (см. ~/.claude/STANDARDS.md). Если файла нет — резервные значения ниже.
_FALLBACK_VERSION = "0.11.0"
_FALLBACK_STATUS  = "бета"


def _read_version_file():
    cands = []
    try:
        cands.append(os.path.dirname(os.path.abspath(sys.executable)))
    except Exception:
        pass
    mp = getattr(sys, "_MEIPASS", "")
    if mp:
        cands.append(mp)
    try:
        cands.append(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    for base in cands:
        try:
            with open(os.path.join(base, "VERSION"), encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if len(lines) >= 2:
                return lines[0], lines[1]
        except Exception:
            continue
    return _FALLBACK_VERSION, _FALLBACK_STATUS


VERSION, STATUS = _read_version_file()
AUTHOR   = "AVAIM0013"          # псевдоним автора
APP_NAME = "WeatherCast 73.76"    # имя программы
STATION  = "Радио 7"              # радиостанция
STATION_URL = "https://radio7.ru" # сайт станции

LAT, LON = 47.2357, 39.7015          # Ростов-на-Дону
CITY     = "В Ростове"                # предложный падеж для эфира
# Так источник звучит в эфире всегда (решение заказчика 16.12.2026):
# даже если данные пришли с резервного met.no. Реальный источник остаётся
# в data["source"] и в журнале «[источник] ...».
SOURCE_SPEECH = "Опэн Метео"
VOICE    = "ru-RU-DmitryNeural"       # запасной: ru-RU-SvetlanaNeural
_MSK     = datetime.timezone(datetime.timedelta(hours=3))  # Европейская Москва, без DST

BG_DELAY_MS  = 4000                   # голос начинается через 4 с после фона
BG_VOLUME    = 0.35                   # фон тише
GTTS_ATEMPO  = 1.28                   # gTTS от природы медленный — ускоряем
GTTS_TIMEOUT_S = 30                   # резерв не должен висеть в сети бесконечно
PIPER_TIMEOUT_S = 30                  # локальный синтез тоже ограничиваем
OUTPUT_S     = 35.0                   # целевая длительность эфирного файла
OUTPUT_TOLERANCE_S = 0.15             # допуск проверки длительности

# Open-Meteo: хост по умолчанию в этой сети отваливается по таймауту,
# historical-forecast-api работает. Порядок = порядок попыток.
API_HOSTS = [
    "https://historical-forecast-api.open-meteo.com/v1/forecast",
    "https://api.open-meteo.com/v1/forecast",
    "https://ensemble-api.open-meteo.com/v1/forecast",
]

# ================================================================ числа → слова
_UNITS = ["", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь",
          "девять", "десять", "одиннадцать", "двенадцать", "тринадцать",
          "четырнадцать", "пятнадцать", "шестнадцать", "семнадцать",
          "восемнадцать", "девятнадцать"]
_TENS = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят",
         "семьдесят", "восемьдесят", "девяносто"]
_HUNDS = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот",
          "семьсот", "восемьсот", "девятьсот"]


def _num_below_1000(n, feminine=False):
    """Число 0..999 прописью; feminine — «одна/две» для тысяч."""
    out = []
    if n >= 100:
        out.append(_HUNDS[n // 100]); n %= 100
    if n >= 20:
        out.append(_TENS[n // 10]); n %= 10
    if n > 0:
        if feminine and n == 1:
            out.append("одна")
        elif feminine and n == 2:
            out.append("две")
        else:
            out.append(_UNITS[n])
    return " ".join(out)


# (степень, формы слова, женский род для единиц/двух)
_WORD_GROUPS = [
    (10 ** 12, ("триллион", "триллиона", "триллионов"), False),
    (10 ** 9, ("миллиард", "миллиарда", "миллиардов"), False),
    (10 ** 6, ("миллион", "миллиона", "миллионов"), False),
    (1000, ("тысяча", "тысячи", "тысяч"), True),
]


def num_word(n):
    """Число прописью (0..999 999 999 999).

    Тысячи — женского рода: «одна тысяча», «двадцать одна тысяча»,
    «три тысячи»; миллионы/миллиарды — мужского: «один миллион»,
    «два миллиарда». Раньше «3000» давало «три тысяч».
    """
    n = int(round(abs(n)))
    if n == 0:
        return "ноль"
    if n >= 10 ** 15:
        return str(n)
    out = []
    for base, forms, feminine in _WORD_GROUPS:
        if n >= base:
            q, n = divmod(n, base)
            out.append(_num_below_1000(q, feminine=feminine) + " "
                       + plural(q, *forms))
    if n:
        out.append(_num_below_1000(n))
    return " ".join(out)


_GEN = ["нуля", "одного", "двух", "трёх", "четырёх", "пяти", "шести", "семи", "восьми",
        "девяти", "десяти", "одиннадцати", "двенадцати", "тринадцати", "четырнадцати",
        "пятнадцати", "шестнадцати", "семнадцати", "восемнадцати", "девятнадцати"]
_GEN_TENS = ["", "", "двадцати", "тридцати", "сорока", "пятидесяти", "шестидесяти",
             "семидесяти", "восьмидесяти", "девяноста"]
_GEN_HUNDS = ["", "ста", "двухсот", "трёхсот", "четырёхсот", "пятисот",
              "шестисот", "семисот", "восьмисот", "девятисот"]


def num_gen(n):
    """Родительный падеж (для «до …», «от … до …»), 0..999."""
    n = int(round(abs(n)))
    if n < 20:
        return _GEN[n]
    if n < 100:
        t, u = n // 10, n % 10
        return _GEN_TENS[t] + (" " + _GEN[u] if u else "")
    if n < 1000:
        h, rem = divmod(n, 100)
        head = _GEN_HUNDS[h]
        return head if not rem else head + " " + num_gen(rem)
    return num_word(n)


def plural(n, one, few, many):
    n = abs(int(round(n))) % 100
    if 11 <= n <= 19:
        return many
    n %= 10
    return one if n == 1 else few if 2 <= n <= 4 else many


_ORD = ["", "первое", "второе", "третье", "четвёртое", "пятое", "шестое",
        "седьмое", "восьмое", "девятое", "десятое", "одиннадцатое",
        "двенадцатое", "тринадцатое", "четырнадцатое", "пятнадцатое",
        "шестнадцатое", "семнадцатое", "восемнадцатое", "девятнадцатое",
        "двадцатое"]


def day_ord(n):
    """Порядковое числительное среднего рода для даты: «первое», «двадцать
    первое», «тридцатое»."""
    n = int(n)
    if n <= 20:
        return _ORD[n]
    if n < 30:
        return "двадцать " + _ORD[n - 20]
    if n == 30:
        return "тридцатое"
    return "тридцать " + _ORD[n - 30]


# ================================================================ ветер
_WIND = ["северный", "северо-восточный", "восточный", "юго-восточный",
         "южный", "юго-западный", "западный", "северо-западный"]


def wind_dir(deg):
    if deg is None:
        return "переменный"
    return _WIND[int((float(deg) % 360) / 45.0 + 0.5) % 8]


# ================================================================ WMO
# Коды WMO → одно общее слово (требование эфира: без уточнений вроде
# «преимущественно», «с прояснениями», «сильный», «ледяной» и т.п.).
WMO = {
    0: ("ясно", False), 1: ("ясно", False),
    2: ("облачно", False), 3: ("пасмурно", False),
    45: ("туман", False), 48: ("туман", False),
    51: ("морось", True), 53: ("морось", True), 55: ("морось", True),
    56: ("морось", True), 57: ("морось", True),
    61: ("дождь", True), 63: ("дождь", True), 65: ("дождь", True),
    66: ("дождь", True), 67: ("дождь", True),
    71: ("снег", True), 73: ("снег", True), 75: ("снег", True),
    77: ("снег", True),
    80: ("дождь", True), 81: ("дождь", True), 82: ("дождь", True),
    85: ("снег", True), 86: ("снег", True),
    95: ("гроза", True), 96: ("гроза", True), 99: ("гроза", True),
}


def wmo(code):
    """(описание, есть_осадки); неизвестный код → «облачно» (в словаре
    WMO теперь только одно общее слово на код, поэтому и запасное — оттуда)."""
    if code is None:
        return "облачно", False
    try:
        return WMO.get(int(code), ("облачно", False))
    except (TypeError, ValueError):
        return "облачно", False


def _precip_type(codes):
    """Тип осадков по списку кодов WMO: «гроза» > «снег» > «дождь» > «морось».
    None — осадков нет. Нужно для отдельного предложения про осадки завтра:
    доминирующий код дня может не назвать кратковременный дождь или снег."""
    kinds = set()
    for c in codes:
        if c is None:
            continue
        t, wet = wmo(c)
        if not wet:
            continue
        if t in ("гроза", "снег", "морось"):
            kinds.add(t)
        else:
            kinds.add("дождь")
    for k in ("гроза", "снег", "дождь", "морось"):
        if k in kinds:
            return k
    return None


# ================================================================ сеть
def _urlopen_ipv4(req, timeout):
    """urlopen с принудительным IPv4. Python предпочитает AAAA-запись, и на
    сетях с «висящим» IPv6-маршрутом SSL-handshake не успевает за таймаут —
    ровно этот сбой случился на чужом ПК (handshake operation timed out)."""
    import socket
    orig = socket.getaddrinfo

    def v4(host, port, family=0, type=0, proto=0, flags=0):
        return orig(host, port, socket.AF_INET, type, proto, flags)

    socket.getaddrinfo = v4
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    finally:
        socket.getaddrinfo = orig


def _open(req, timeout, force_v4):
    """urlopen; force_v4=True — только IPv4, иначе системное поведение."""
    if force_v4:
        return _urlopen_ipv4(req, timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _fetch_openmeteo():
    params = {
        "latitude": LAT, "longitude": LON,
        "current": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m,"
                   "pressure_msl,relative_humidity_2m",
        "hourly": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m,wind_gusts_10m,pressure_msl,relative_humidity_2m",
        "daily": "temperature_2m_max,temperature_2m_min,weather_code,wind_direction_10m_dominant",
        "wind_speed_unit": "ms",          # иначе Open-Meteo отдаёт км/ч (×3.6)
        "timezone": "Europe/Moscow",
        "forecast_days": 2,
    }
    qs = urllib.parse.urlencode(params)
    last = None
    # Сначала IPv4 (обходит «висящий» IPv6), затем системный порядок —
    # чтобы работать и в IPv6-only сети.
    for host in API_HOSTS:
        for force_v4 in (True, False):
            _check_cancel()
            try:
                req = urllib.request.Request(host + "?" + qs,
                                             headers={"User-Agent": "WeatherCast-73.76/1.0"})
                with _open(req, timeout=20, force_v4=force_v4) as r:
                    if r.status == 200:
                        payload = json.loads(r.read().decode("utf-8"))
                        _check_cancel()
                        return payload
                    last = "HTTP %s" % r.status
            except Cancelled:
                raise
            except Exception as e:  # noqa
                last = "%s: %s" % (host, e)
    _check_cancel()
    raise RuntimeError("Open-Meteo недоступен: %s" % last)


# ---------------------------------------------------------------- met.no (резерв)
# На чужой сети провайдер может резать/сбрасывать все хосты Open-Meteo
# (WinError 10054 «удалённый хост разорвал подключение»). met.no — независимый
# источник; его ответ приводим к структуре Open-Meteo, чтобы build_text не менялся.
_METNO_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"


def _metno_code(sym):
    """symbol_code met.no → код WMO (крупно)."""
    s = (sym or "").lower()
    if "thunder" in s:
        return 95
    if "snow" in s:
        return 75 if "heavy" in s else 71
    if "sleet" in s:
        return 66
    if "rain" in s:
        return 65 if "heavy" in s else 61
    if "fog" in s:
        return 45
    if "cloudy" in s:
        return 3 if s.startswith("cloudy") else 2
    if "clearsky" in s:
        return 0
    if "fair" in s:
        return 1
    return 3


def _metno_sev(code):
    """«Тяжесть» кода WMO — чтобы выбрать код дня (осадки важнее облачности)."""
    if code is None:
        return 0
    if code >= 95:
        return 5
    if code in (71, 73, 75, 85, 86):
        return 4
    if code in (61, 63, 65, 66, 67, 80, 81, 82):
        return 3
    if code in (51, 53, 55, 56, 57):
        return 2
    if code == 45:
        return 1
    return 0


def _metno_dt(ts):
    """ISO-время met.no (UTC, с Z) → наивное локальное Europe/Moscow."""
    dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt.astimezone(_MSK).replace(tzinfo=None)


def _fetch_metno():
    qs = urllib.parse.urlencode({"lat": LAT, "lon": LON})
    last = None
    raw = None
    for force_v4 in (True, False):
        _check_cancel()
        try:
            req = urllib.request.Request(
                _METNO_URL + "?" + qs,
                headers={"User-Agent": "WeatherCast-73.76 https://radio7.ru"})
            with _open(req, timeout=25, force_v4=force_v4) as r:
                if r.status != 200:
                    last = "HTTP %s" % r.status
                    continue
                raw = json.loads(r.read().decode("utf-8"))
                _check_cancel()
                break
        except Cancelled:
            raise
        except Exception as e:  # noqa
            last = str(e)
    _check_cancel()
    if raw is None:
        raise RuntimeError("met.no: %s" % last)

    props = raw.get("properties") if isinstance(raw, dict) else None
    ts = props.get("timeseries") if isinstance(props, dict) else None
    if not isinstance(ts, list) or not ts:
        raise RuntimeError("met.no: пустой timeseries")

    hourly = {"time": [], "temperature_2m": [], "weather_code": [],
              "wind_speed_10m": [], "wind_direction_10m": [],
              "wind_gusts_10m": [], "pressure_msl": [], "relative_humidity_2m": []}
    for point in ts:
        if not isinstance(point, dict):
            continue
        try:
            t_iso = _metno_dt(str(point.get("time", ""))).strftime("%Y-%m-%dT%H:%M:%S")
        except Exception:  # noqa
            continue
        d = point.get("data") if isinstance(point.get("data"), dict) else {}
        inst_obj = d.get("instant") if isinstance(d.get("instant"), dict) else {}
        inst = inst_obj.get("details") if isinstance(inst_obj.get("details"), dict) else {}
        sym = None
        for key in ("next_1_hours", "next_6_hours", "next_12_hours"):
            part = d.get(key) if isinstance(d.get(key), dict) else {}
            summary = part.get("summary") if isinstance(part.get("summary"), dict) else {}
            s = summary.get("symbol_code")
            if s:
                sym = s
                break
        hourly["time"].append(t_iso)
        hourly["temperature_2m"].append(inst.get("air_temperature"))
        hourly["weather_code"].append(_metno_code(sym))
        hourly["wind_speed_10m"].append(inst.get("wind_speed"))
        hourly["wind_direction_10m"].append(inst.get("wind_from_direction"))
        hourly["wind_gusts_10m"].append(None)
        hourly["pressure_msl"].append(inst.get("air_pressure_at_sea_level"))
        hourly["relative_humidity_2m"].append(inst.get("relative_humidity"))

    # Сутки по датам в порядке появления: [0] сегодня, [1] завтра, ...
    day_idx = {}
    for i, t in enumerate(hourly["time"]):
        day_idx.setdefault(t[:10], []).append(i)

    daily = {"time": [], "temperature_2m_max": [], "temperature_2m_min": [],
             "weather_code": [], "wind_direction_10m_dominant": []}
    for d in sorted(day_idx):
        idxs = day_idx[d]
        temps = [hourly["temperature_2m"][i] for i in idxs
                 if hourly["temperature_2m"][i] is not None]
        codes = [hourly["weather_code"][i] for i in idxs]
        daily["time"].append(d)
        daily["temperature_2m_max"].append(max(temps) if temps else None)
        daily["temperature_2m_min"].append(min(temps) if temps else None)
        daily["weather_code"].append(max(codes, key=_metno_sev) if codes else None)
        daily["wind_direction_10m_dominant"].append(None)

    cur = {
        "temperature_2m": hourly["temperature_2m"][0],
        "weather_code": hourly["weather_code"][0],
        "wind_speed_10m": hourly["wind_speed_10m"][0],
        "wind_direction_10m": hourly["wind_direction_10m"][0],
        "pressure_msl": hourly["pressure_msl"][0],
        "relative_humidity_2m": hourly["relative_humidity_2m"][0],
    }
    return {"current": cur, "hourly": hourly, "daily": daily}


def _today_msk():
    """Сегодняшняя дата по Москве: данные Open-Meteo/met.no всегда в MSK,
    а системные часы могут быть в другом поясе."""
    return datetime.datetime.now(_MSK).date()


def _is_number(value):
    """Настоящее число (bool в JSON — не температура)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _looks_like_weather(data):
    """Есть ли в ответе минимум для эфира: текущая температура и часовой ряд.
    200-JSON с ошибкой или пустым объектом не должен считаться прогнозом —
    иначе met.no не подключится, а build_text отдаст пустой текст."""
    if not isinstance(data, dict):
        return False
    cur = data.get("current")
    if not isinstance(cur, dict):
        return False
    if not _is_number(cur.get("temperature_2m")):
        return False
    hourly = data.get("hourly")
    if not isinstance(hourly, dict):
        return False
    times = hourly.get("time")
    temps = hourly.get("temperature_2m")
    if not isinstance(times, list) or not times:
        return False
    if not isinstance(temps, list) or not temps:
        return False
    return True


def fetch_weather():
    """Прогноз для Ростова. Сначала Open-Meteo, при полном отказе — met.no.

    В ответ добавляется поле source с РЕАЛЬНЫМ названием источника: его
    произносит в эфире первый блок прогноза (см. build_text). Если источник
    сменился на резервный, слушатель не должен слышать старое название."""
    try:
        data = _fetch_openmeteo()
        if not _looks_like_weather(data):
            raise RuntimeError("Open-Meteo: неполный ответ")
        data["source"] = "Open-Meteo"
        return data
    except Cancelled:
        raise
    except Exception as e:  # noqa
        om_err = str(e)
    try:
        data = _fetch_metno()
        if not _looks_like_weather(data):
            raise RuntimeError("met.no: неполный ответ")
        data["source"] = "met.no"
        return data
    except Cancelled:
        raise
    except Exception as e:  # noqa
        raise RuntimeError("Погодные API недоступны — %s | %s" % (om_err, e))


# ================================================================ текст прогноза
def _temp(t):
    """Температура отдельным числом: «пять», «минус пять». «Плюс» не проговариваем.
    Округляем ДО знака: −0,4 °C — это «ноль», а не «минус ноль»."""
    v = int(round(t))
    return ("минус " if v < 0 else "") + num_word(abs(v))


def _temp_range(lo, hi, gen=False):
    """Температура словами. Диапазон — «от … до …», а не тире: тире TTS
    читает как обрыв. Положительные — без «плюс».
    gen оставлен ради совместимости вызовов и на результат не влияет."""
    lo, hi = int(round(lo)), int(round(hi))
    if lo == hi:
        return ("минус " if lo < 0 else "") + num_word(abs(lo))
    if lo >= 0:
        return "от %s до %s" % (num_gen(lo), num_gen(hi))
    if hi < 0:
        return "от минус %s до минус %s" % (num_gen(-lo), num_gen(-hi))
    return "от минус %s до %s" % (num_gen(-lo), num_gen(hi))


def _deg(hi, ranged):
    """Слово «градус» после температуры: в диапазоне («до двадцати одного
    градуса») — родительный, отдельно стоящее — именительный («двадцать
    градусов»)."""
    return (plural(hi, "градуса", "градусов", "градусов") if ranged
            else plural(hi, "градус", "градуса", "градусов"))


def _deg_range(lo, hi):
    """Слово «градус» после диапазона «от X до Y».

    Согласуем с последним числом: «от тринадцати до двадцати одного градуса»,
    но «от тринадцати до двадцати двух градусов». Для одиночного значения
    (lo == hi) — по числу. Раньше всегда возвращалось «градусов», и в эфире
    звучало «от минус двух до минус одного градусов»."""
    if int(round(lo)) == int(round(hi)):
        return plural(hi, "градус", "градуса", "градусов")
    return plural(hi, "градуса", "градусов", "градусов")


def _wind_speed(wmin, wmax):
    """Скорость ветра словами: одно значение — «два метра в секунду»,
    диапазон — «от двух до трёх метров в секунду»."""
    if wmin is None and wmax is None:
        return None
    if wmin is None:
        wmin = wmax
    if wmax is None:
        wmax = wmin
    a, b = int(round(wmin)), int(round(wmax))
    if a == b:
        return "%s %s в секунду" % (num_word(b), plural(b, "метр", "метра", "метров"))
    return "от %s до %s %s в секунду" % (
        num_gen(a), num_gen(b), plural(b, "метра", "метров", "метров"))


def _hours(hourly, day_off, h0, h1, base=None):
    """Индексы часов за сутки (day_off дней от сегодня, по Москве) в [h0; h1)."""
    if not isinstance(hourly, dict):
        return []
    today = base or _today_msk()
    base_day = today + datetime.timedelta(days=day_off)
    times = hourly.get("time") or []
    idx = []
    for i, ts in enumerate(times):
        try:
            dt = datetime.datetime.fromisoformat(str(ts))
        except (TypeError, ValueError):
            continue
        if dt.date() == base_day and h0 <= dt.hour < h1:
            idx.append(i)
    return idx


def _pick(hourly, key, idx, fn=min):
    if not isinstance(hourly, dict):
        return None
    arr = hourly.get(key)
    if not isinstance(arr, list):
        return None
    vals = [arr[i] for i in idx if i < len(arr) and _is_number(arr[i])]
    return fn(vals) if vals else None


def _pick_mid(hourly, key, idx):
    """Среднее значение параметра за набор часов (давление/влажность)."""
    if not isinstance(hourly, dict):
        return None
    arr = hourly.get(key)
    if not isinstance(arr, list):
        return None
    vals = [arr[i] for i in idx if i < len(arr) and _is_number(arr[i])]
    return (sum(vals) / len(vals)) if vals else None


def _date_index(dates, target):
    """Индекс даты target в daily.time (строки YYYY-MM-DD); None, если нет."""
    for i, d in enumerate(dates or []):
        try:
            if datetime.date.fromisoformat(str(d)) == target:
                return i
        except (TypeError, ValueError):
            continue
    return None


def build_text(data, now=None):
    """Список (приоритет, предложение). Меньший приоритет — важнее, его оставляем
    при нехватке времени (см. docs/TEXT-RULES.md).
    Порядок в эфире: Сейчас -> Сегодня (днём/вечером) -> Ночью -> Завтра.
    Ветер, давление и влажность — детали дневного/вечернего блока, низкий
    приоритет (режутся первыми).
       0 — сейчас (ядро, не режется)           3 — влажность
       1 — температура+погода дня/вечера/ночи/завтра  4 — давление
       2 — ветер (только скорость, без порывов) 5 — осадки завтра (низший)
    Время суток определяем по Москве:
       06:00–16:59 — «Сегодня днём», окно с текущего часа до 19:00 (не раньше 9:00);
       17:00–20:59 — «Сегодня вечером», окно с текущего часа до 21:00;
       21:00–05:59 — только «Ночью» (21:00–07:00; после полуночи — 00:00–07:00).
    Направление ветра не называем — только скорость. now — для тестов."""
    data = data if isinstance(data, dict) else {}
    cur = data.get("current") if isinstance(data.get("current"), dict) else {}
    daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
    hourly = data.get("hourly") if isinstance(data.get("hourly"), dict) else {}
    if now is None:
        now = datetime.datetime.now(_MSK)
    elif getattr(now, "tzinfo", None) is not None:
        now = now.astimezone(_MSK).replace(tzinfo=None)
    today = now.date()
    hour = now.hour
    out = []
    source_announced = False

    # 1. Сейчас — только температура (ядро, не режется). Погоду в блоке
    #    «сейчас» не называем — по требованию эфира.
    #    В эфире всегда «По данным Опэн Метео»: заказчик решил не называть
    #    резервный met.no (подробности слушателю не нужны). Фактический
    #    источник по-прежнему пишется в data["source"] и журнал.
    t = cur.get("temperature_2m")
    if _is_number(t):
        lead = "По данным %s, " % SOURCE_SPEECH
        city = CITY[:1].lower() + CITY[1:]
        out.append((0, "%s%s сейчас %s %s." % (
            lead, city, _temp(t),
            plural(t, "градус", "градуса", "градусов"))))
        source_announced = True

    # 2. Сейчас день или вечер? До 17:00 — «Сегодня днём» (до 19:00),
    #    17:00–21:00 — «Сегодня вечером» (до 21:00). Окно начинается с текущего
    #    часа, чтобы в 12:00 не звучали уже прошедшие 9–11, а в 18:00 —
    #    прошедший день. После 21:00 дневной/вечерний блок не нужен.
    daypart = None
    if 6 <= hour < 17:
        daypart = ("Сегодня днём", max(9, hour), 19)
    elif 17 <= hour < 21:
        daypart = ("Сегодня вечером", max(17, hour), 21)
    di = _hours(hourly, 0, daypart[1], daypart[2], base=today) if daypart else []
    if di:
        label, _, _ = daypart
        lo = _pick(hourly, "temperature_2m", di, min)
        hi = _pick(hourly, "temperature_2m", di, max)
        w, wet = wmo(_pick(hourly, "weather_code", di, max))
        if lo is not None and hi is not None:
            out.append((1, "%s %s %s, %s." % (
                label, _temp_range(lo, hi), _deg_range(lo, hi),
                w)))
            wmin = _pick(hourly, "wind_speed_10m", di, min)
            wmax = _pick(hourly, "wind_speed_10m", di, max)
            wtxt = _wind_speed(wmin, wmax)
            if wtxt:
                out.append((2, "Ветер %s." % wtxt))
            h = _pick_mid(hourly, "relative_humidity_2m", di)
            if h is not None:
                h = int(round(h))
                out.append((3, "Относительная влажность %s %s." % (
                    num_word(h), plural(h, "процент", "процента", "процентов"))))
            p = _pick_mid(hourly, "pressure_msl", di)
            if p is not None:
                p = int(round(p * 0.750062))
                out.append((4, "Атмосферное давление %s %s ртутного столба." % (
                    num_word(p), plural(p, "миллиметр", "миллиметра", "миллиметров"))))

    # 3. Ночью: 21:00–07:00. Если сейчас 00:00–05:59 — это текущая ночь
    #    (00:00–07:00), иначе — предстоящая (21:00–24:00 + 00:00–07:00).
    if hour < 6:
        ni = _hours(hourly, 0, 0, 7, base=today)
    else:
        ni = _hours(hourly, 0, 21, 24, base=today) + _hours(hourly, 1, 0, 7, base=today)
    if ni:
        lo = _pick(hourly, "temperature_2m", ni, min)
        hi = _pick(hourly, "temperature_2m", ni, max)
        w, wet = wmo(_pick(hourly, "weather_code", ni, max))
        if lo is not None and hi is not None:
            # _deg_range, а не ручной plural: для одиночного «минус два»
            # нужно «градуса», для диапазона «от … до …» — по последнему числу.
            out.append((1, "Ночью %s %s, %s." % (
                _temp_range(lo, hi),
                _deg_range(lo, hi),
                w)))
            h = _pick_mid(hourly, "relative_humidity_2m", ni)
            if h is not None:
                h = int(round(h))
                out.append((6, "Относительная влажность %s %s." % (
                    num_word(h), plural(h, "процент", "процента", "процентов"))))
            p = _pick_mid(hourly, "pressure_msl", ni)
            if p is not None:
                p = int(round(p * 0.750062))
                out.append((7, "Атмосферное давление %s %s ртутного столба." % (
                    num_word(p), plural(p, "миллиметр", "миллиметра", "миллиметров"))))

    # 4. Завтра: температура и погода. Дату не называем, ветер/давление/
    #    влажность не даём. В КОНЕЦ блока — отдельное предложение про осадки
    #    самым низким приоритетом (5): при нехватке времени уходит первым,
    #    при запасе — добирает эфир.
    dates = daily.get("time") or []
    tomorrow = today + datetime.timedelta(days=1)
    ti = _date_index(dates, tomorrow)
    mins = daily.get("temperature_2m_min") or []
    maxs = daily.get("temperature_2m_max") or []
    codes_daily = daily.get("weather_code") or []
    if (ti is not None and ti < len(mins) and ti < len(maxs)
            and _is_number(mins[ti]) and _is_number(maxs[ti])):
        lo, hi = mins[ti], maxs[ti]
        w, wet = wmo(codes_daily[ti] if ti < len(codes_daily) else None)
        out.append((1, "Завтра %s %s, %s." % (
            _temp_range(lo, hi),
            _deg_range(lo, hi),
            w)))
        # Осадки за ДЕНЬ завтра (9:00–19:00, как блок «Сегодня днём») — по
        # часовым кодам: доминирующий код дня может не назвать кратковременный
        # дождь/снег. Ночные часы завтра в расчёт не берём. Не дублируем уже
        # сказанное в основной фразе.
        d1_all = _hours(hourly, 1, 9, 19, base=today)
        wc = hourly.get("weather_code")
        codes = [wc[i] for i in d1_all
                 if isinstance(wc, list) and i < len(wc) and wc[i] is not None]
        ptype = _precip_type(codes) if codes else None
        if ptype and ptype not in w:
            head = "Возможна" if ptype in ("гроза", "морось") else "Возможен"
            out.append((5, "%s %s." % (head, ptype)))
        elif not ptype and not wet:
            out.append((5, "Без осадков."))
        # Детали завтра (низший приоритет): влажность и давление — заполняют
        # эфир при запасе времени, при нехватке уходят первыми.
        h = _pick_mid(hourly, "relative_humidity_2m", d1_all)
        if h is not None:
            h = int(round(h))
            out.append((6, "Относительная влажность %s %s." % (
                num_word(h), plural(h, "процент", "процента", "процентов"))))
        p = _pick_mid(hourly, "pressure_msl", d1_all)
        if p is not None:
            p = int(round(p * 0.750062))
            out.append((7, "Атмосферное давление %s %s ртутного столба." % (
                num_word(p), plural(p, "миллиметр", "миллиметра", "миллиметров"))))

    # Если текущей температуры нет, «По данным Опэн Метео» всё равно звучит:
    # цепляем фразу к первому реально сформированному блоку.
    if not source_announced and out:
        first = out[0][1]
        first = first[:1].lower() + first[1:]
        out[0] = (0, "По данным %s, в Ростове %s" % (SOURCE_SPEECH, first))

    return out


def trim(pri_sents, budget_words):
    """Оставляет важнейшие фразы в пределах бюджета слов, сохраняя порядок."""
    order = sorted(range(len(pri_sents)), key=lambda i: pri_sents[i][0])
    keep, used = [False] * len(pri_sents), 0
    for i in order:
        w = len(pri_sents[i][1].split())
        if used + w <= budget_words or not any(keep):
            keep[i] = True; used += w
    return [pri_sents[i][1] for i in range(len(pri_sents)) if keep[i]]


# ================================================================ медиа
def duration(path):
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, check=True,
                           creationflags=NOWIN)
        return float(r.stdout.strip())
    except Exception:  # noqa
        return None


def to_wav(src, dst):
    try:
        subprocess.run([FFMPEG, "-y", "-i", src, "-ar", "44100", "-ac", "2", dst],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=NOWIN)
    except Exception as e:  # noqa
        log("[конверт] сбой ffmpeg: %s (dst=%s)" % (e, dst))
        raise


PAUSE_MAX_S  = 0.40   # тишина длиннее — считаем большой паузой
PAUSE_KEEP_S = 0.12   # и оставляем от неё столько


def shorten_pauses(src):
    """Подрезает длинные паузы в речи: блоки идут плотнее (жалоба эфира на
    большие паузы). Режет только тишину длиннее PAUSE_MAX_S, оставляя
    PAUSE_KEEP_S. Работает поверх любого движка."""
    out = os.path.join(os.path.dirname(src), "voice_short.wav")
    af = ("silenceremove=stop_periods=-1:stop_duration=%.2f:"
          "stop_threshold=-40dB:stop_silence=%.2f" % (PAUSE_MAX_S, PAUSE_KEEP_S))
    try:
        subprocess.run([FFMPEG, "-y", "-i", src, "-filter:a", af,
                        "-ar", "44100", "-ac", "2", out],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=NOWIN)
        return out
    except Exception as e:  # noqa
        log("[паузы] сбой ffmpeg: %s" % e)
        return src


def _atempo(src, factor):
    """Ускоряет дорожку без изменения тона (для медленного gTTS)."""
    out = os.path.join(os.path.dirname(src), "voice_tempo.wav")
    try:
        subprocess.run([FFMPEG, "-y", "-i", src, "-filter:a", "atempo=%.4f" % factor,
                        "-ar", "44100", "-ac", "2", out],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=NOWIN)
        return out
    except Exception as e:  # noqa
        log("[темп] сбой ffmpeg: %s" % e)
        return src


# ПРАВКА4
# ================================================================ синтез речи
# 1) Edge TTS — основной. Пустой ответ (NoAudioReceived) случается непостоянно,
#    поэтому на выбранный голос даём несколько попыток, но НЕ перебираем
#    другие голоса: если заказчик выбрал Дмитрия, Светлану без спроса не
#    подставляем. Не получилось — идём к следующему синтезатору по порядку.
EDGE_TRIES = 3
# Одна попытка не должна висеть вечно, иначе в окне надолго останется
# «попытка 1 из 3»; по таймауту переходим к следующей.
EDGE_TIMEOUT_S = 45
# Очередь Edge: не чаще одного запроса в EDGE_MIN_INTERVAL_S; после серии
# неудач — пауза EDGE_FAIL_COOLDOWN_S, чтобы не долбить сервис при следующих
# запусках (заказчик жаловался на частые обращения).
EDGE_MIN_INTERVAL_S = 3.0
EDGE_RETRY_BASE_S = 3.0
EDGE_FAIL_COOLDOWN_S = 180.0
EDGE_VOICE_LABELS = {"ru-RU-DmitryNeural": "Дмитрий",
                     "ru-RU-SvetlanaNeural": "Светлана"}
EDGE_VOICES = [VOICE]

# Порядок и включённость синтезаторов задаёт интерфейс (weather_gui.py) или
# конфиг. Пустой список = «все по умолчанию». Piper берёт модель отсюда,
# если она задана; иначе ищет .onnx в voices/ и рядом со скриптом.
SYNTH_CHAIN = ["Edge TTS", "gTTS", "Piper"]
PIPER_MODEL = None

# Громкость голоса задаётся в процентах от ЦЕЛЕВОГО уровня:
# 100 % — активный RMS голоса равен первым 4 секундам СЫРОГО фона
# (assets/WEATHER_2023_IIII.wav, RMS −8,71 dBFS); 50..200 — допустимый диапазон.
# Движки отдают разный уровень, поэтому у каждого голоса свой базовый сдвиг
# (VOICE_CALIBRATION_DB). Значения получены замером raw-выходов на стенде:
# Edge Дмитрий −19,28, Светлана −19,95, gTTS −18,25, Piper Денис −17,41,
# Дмитрий −17,44, Руслан −19,56, Ирина −18,39 dBFS (активный RMS).
# При 200 % голос на 6 дБ громче цели; лимитер в миксе страхует пики.
VOICE_TARGET_RMS_DBFS = -8.71
VOICE_CALIBRATION_DB = {
    "Edge TTS": {
        "ru-RU-DmitryNeural": 10.57,
        "ru-RU-SvetlanaNeural": 11.24,
    },
    "gTTS": {"": 9.54},
    "Piper": {
        "ru_RU-denis-medium.onnx": 8.70,
        "ru_RU-dmitri-medium.onnx": 8.73,
        "ru_RU-ruslan-medium.onnx": 10.85,
        "ru_RU-irina-medium.onnx": 9.68,
    },
}
DEFAULT_VOICE_CALIBRATION_DB = {"Edge TTS": 10.57, "gTTS": 9.54, "Piper": 8.70}
VOLUME_MIN = 50
VOLUME_MAX = 200
DEFAULT_SYNTH_VOLUME = {"Edge TTS": 100, "gTTS": 100, "Piper": 100}
SYNTH_VOLUME = dict(DEFAULT_SYNTH_VOLUME)


def clamp_volume(value, default=100):
    """Значение из config.json/интерфейса → целые проценты 50..200.

    Некорректное значение не роняет конфиг и не ломает эфир — берём default."""
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(VOLUME_MIN, min(VOLUME_MAX, n))


async def _cancelable_await(coro):
    """Ждать корутину, но проверять CANCEL каждые 0.1 с.

    edge_tts.Communicate.save() — сетевой вызов до 45 с; без этой обёртки
    отмена синтеза не замечалась до конца попытки. При отмене задача
    отменяется штатно (aiohttp закрывает соединение), без terminate потока.
    """
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            _check_cancel()
            await asyncio.sleep(0.1)
        return await task
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa
                pass


async def _cancelable_sleep(seconds):
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while True:
        _check_cancel()
        left = end - loop.time()
        if left <= 0:
            return
        await asyncio.sleep(min(0.1, left))


async def _edge_wait_turn():
    """Очередь Edge: между запросами выдерживаем EDGE_MIN_INTERVAL_S.

    Запросы и так идут последовательно (общий .synthesis.lock не даёт двум
    запускам работать одновременно), но без паузы повторы уходили один за
    другим. Теперь даже ручной повтор после неудачи ждёт своей очереди."""
    global _EDGE_LAST_REQUEST_AT
    now = time.monotonic()
    wait = _EDGE_LAST_REQUEST_AT + EDGE_MIN_INTERVAL_S - now
    if wait > 0:
        await _cancelable_sleep(wait)
    _EDGE_LAST_REQUEST_AT = time.monotonic()


def synth_edge(sentences, mp3):
    """Edge TTS: весь текст одной фразой, только ВЫБРАННЫЙ голос.

    Раньше после неудач Дмитрия код молча пробовал Светлану; это давало
    женский голос вместо выбранного мужского и удваивало число запросов.
    Теперь один голос, не более EDGE_TRIES попыток, пауза между запросами
    и общий cooldown после серии неудач; дальше — следующий синтезатор по
    порядку заказчика.
    """
    global LAST_VOICE, _EDGE_COOLDOWN_UNTIL
    try:
        import edge_tts
    except ImportError:
        return False

    selected = (EDGE_VOICES or [VOICE])[0]
    label = EDGE_VOICE_LABELS.get(selected, selected)
    now = time.monotonic()
    if now < _EDGE_COOLDOWN_UNTIL:
        log("[edge-tts] пауза после неудач, ещё %.0f с — пропускаю Edge TTS"
            % (_EDGE_COOLDOWN_UNTIL - now))
        return False

    text = " ".join(sentences)

    async def run():
        global LAST_VOICE
        for k in range(EDGE_TRIES):
            _check_cancel()
            progress("Edge TTS: %s, попытка %d из %d…"
                     % (label, k + 1, EDGE_TRIES))
            try:
                await _edge_wait_turn()
                await asyncio.wait_for(
                    _cancelable_await(
                        edge_tts.Communicate(text, selected).save(mp3)),
                    timeout=EDGE_TIMEOUT_S)
                if os.path.getsize(mp3) > 0:
                    LAST_VOICE = selected
                    log("[edge-tts] ок: голос %s, попытка %d, %.1f кБ"
                        % (selected, k + 1, os.path.getsize(mp3) / 1024.0))
                    return True
                log("[edge-tts] пустой файл после попытки %d" % (k + 1))
            except Cancelled:
                raise
            except Exception as e:  # noqa
                log("[edge-tts] %s: %s" % (type(e).__name__, str(e)[:100]))
            if k < EDGE_TRIES - 1:
                await _cancelable_sleep(EDGE_RETRY_BASE_S * (k + 1))
        return False

    try:
        ok = asyncio.run(run())
    except Cancelled:
        raise
    except Exception as e:  # noqa
        log("[edge-tts] сбой: %s" % e)
        ok = False
    if not ok:
        _EDGE_COOLDOWN_UNTIL = time.monotonic() + EDGE_FAIL_COOLDOWN_S
        log("[edge-tts] неудача всех %d попыток голосом %s; пауза %.0f с"
            % (EDGE_TRIES, label, EDGE_FAIL_COOLDOWN_S))
    return ok


# 2) gTTS — сетевой, но без ключей.
def synth_gtts(sentences, mp3):
    global LAST_VOICE
    try:
        from gtts import gTTS
    except ImportError:
        return False
    try:
        gTTS(text=" ".join(sentences), lang="ru", slow=False,
             timeout=GTTS_TIMEOUT_S).save(mp3)
        if os.path.getsize(mp3) > 0:
            LAST_VOICE = "gTTS"
            return True
        return False
    except Exception as e:  # noqa
        log("[gTTS] %s" % e)
        return False


# 3) Piper — полностью локальный, резерв. Модель .onnx ищется в voices/ и рядом.
def resolve_piper_model(model):
    """Имя/путь модели → существующий файл в voices/ (или None).

    В config.json храним только имя файла (`ru_RU-denis-medium.onnx`), а не
    абсолютный путь: иначе после переноса папки на другую машину путь
    вида C:\\Users\\... перестаёт существовать и выбор голоса молча
    подменяется первым файлом по алфавиту.
    """
    if not model:
        return None
    model = str(model)
    if os.path.isabs(model) and os.path.exists(model):
        return model
    base = os.path.basename(model.replace("\\", "/"))
    for d in (os.path.join(BASE, "voices"), os.path.join(RES, "voices"), BASE, RES):
        if not os.path.isdir(d):
            continue
        p = os.path.join(d, base)
        if os.path.exists(p):
            return p
    return None


def synth_piper(sentences, wav):
    global LAST_VOICE
    # Бинарник ищем как ffmpeg/ffprobe: сначала рядом с программой (в сборке
    # piper.exe лежит в _internal), потом в PATH. shutil.which на чистой
    # Windows PATH пуст — без _tool() резервный синтезатор не находился.
    exe = _tool("piper") or shutil.which("piper")
    if not exe:
        log("[piper] бинарник не найден рядом с программой и в PATH")
        return False
    model = resolve_piper_model(PIPER_MODEL)
    if PIPER_MODEL and not model:
        log("[piper] модель из настроек не найдена: %s" % PIPER_MODEL)
    if not model:
        for d in (os.path.join(BASE, "voices"), os.path.join(RES, "voices"), BASE, RES):
            if os.path.isdir(d):
                for fn in sorted(os.listdir(d)):
                    if fn.endswith(".onnx"):
                        model = os.path.join(d, fn); break
            if model:
                break
    if not model:
        return False
    try:
        # stderr не выбрасываем: при сбое Piper важно понять, это отсутствует
        # DLL/голос, не хватает прав или упал ONNX. Раньше ошибка была тихой.
        p = subprocess.run([exe, "--model", model, "--output_file", wav],
                           input=" ".join(sentences).encode("utf-8"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=PIPER_TIMEOUT_S, creationflags=NOWIN)
        if p.returncode != 0:
            err = (p.stderr or b"").decode("utf-8", "replace").strip()[-300:]
            log("[piper] rc=%d: %s" % (p.returncode, err or "без вывода"))
            return False
        if not os.path.isfile(wav) or os.path.getsize(wav) <= 0:
            log("[piper] пустой файл: %s" % wav)
            return False
        LAST_VOICE = os.path.basename(model)
        log("[piper] ок: голос %s" % LAST_VOICE)
        return True
    except Exception as e:  # noqa
        log("[piper] %s" % e)
        return False


def synthesize(sentences, chain=None):
    """Пробует генераторы в заданном порядке; возвращает путь к WAV с голосом.
    chain — список имён в порядке приоритета (None → SYNTH_CHAIN)."""
    global LAST_VOICE
    LAST_VOICE = None
    tmp = tempfile.mkdtemp(prefix="wtts_out_")
    _TMP_DIRS.append(tmp)
    wav = os.path.join(tmp, "voice.wav")
    mp3 = os.path.join(tmp, "voice.mp3")

    registry = {
        "Edge TTS": lambda: synth_edge(sentences, mp3),
        "gTTS": lambda: synth_gtts(sentences, mp3),
        "Piper": lambda: synth_piper(sentences, wav),
    }
    if chain is None:
        chain = SYNTH_CHAIN or list(registry)
    chain = list(chain)
    skipped = []
    for name in chain:
        _check_cancel()
        fn = registry.get(name)
        if not fn:
            continue
        progress("Синтез речи: %s…" % name)
        if fn():
            try:
                if name != "Piper":
                    to_wav(mp3, wav)
                if name == "gTTS" and GTTS_ATEMPO > 1.001:
                    wav = _atempo(wav, GTTS_ATEMPO)
                wav = shorten_pauses(wav)
                if not wav or not os.path.isfile(wav) or os.path.getsize(wav) <= 0:
                    raise RuntimeError("пустой звук после подготовки")
            except Cancelled:
                raise
            except Exception as e:  # noqa
                # Успешный synth_edge с битым mp3 — это сбой движка, а не
                # повод останавливать цепочку: пробуем gTTS/Piper.
                log("[синтез] %s: сбой подготовки звука: %s" % (name, e))
                skipped.append(name)
                progress("%s не сработал — пробую следующий…" % name)
                continue
            _check_cancel()
            progress("Голос получен: %s" % name)
            log("[синтез] %s, голос %s, фраз: %d"
                % (name, LAST_VOICE or "—", len(sentences)))
            LAST_RESULT.clear()
            LAST_RESULT.update({"used": name, "voice": LAST_VOICE,
                                "skipped": list(skipped),
                                "total": len(chain)})
            return wav
        skipped.append(name)
        progress("%s не сработал — пробую следующий…" % name)
    LAST_RESULT.clear()
    LAST_RESULT.update({"used": None, "voice": None,
                        "skipped": list(skipped), "total": len(chain)})
    if not chain:
        raise RuntimeError("Ни один синтезатор не выбран")
    raise RuntimeError("Ни один синтезатор не сработал (%s)" % ", ".join(chain))


# ================================================================ подгонка и микс
def voice_budget():
    """Сколько секунд отведено голосу: фон минус вступление минус запас."""
    bg = duration(BG_FILE) if BG_FILE else None
    return max(5.0, bg - BG_DELAY_MS / 1000.0 - 0.5) if bg else 30.0


def fit(pri_sents, target, chain=None):
    """Сначала режем текст по приоритету, затем при необходимости слегка ускоряем.
    Скорость речи измеряется по факту — работает для любого движка."""
    _check_cancel()
    full = [s for _, s in pri_sents]
    wav = synthesize(full, chain)
    progress("Голос готов, подгоняю длительность…")
    dur = duration(wav)
    if dur and dur > target:
        # Небольшое превышение (до +15 %) укладываем ускорением, без второго
        # запроса к синтезатору: это заметно снижает нагрузку на Edge/gTTS.
        if dur <= target * 1.15:
            log("[подгонка] голос %.1f с — уложимся ускорением (без второго синтеза)" % dur)
        else:
            words = sum(len(s.split()) for s in full)
            sel = trim(pri_sents, target * (words / dur))
            if len(sel) < len(full):
                log("[подгонка] фраз %d → %d (было %.1f с)" % (len(full), len(sel), dur))
                progress("Сокращаю текст и синтезирую заново…")
                wav, dur = synthesize(sel, chain), None
                dur = duration(wav)
    if dur and dur > target:
        atempo = min(dur / target, 1.15)          # не быстрее +15%
        _check_cancel()
        if atempo > 1.001:
            progress("Ускоряю голос до окна эфира…")
            out = os.path.join(os.path.dirname(wav), "voice_fit.wav")
            subprocess.run([FFMPEG, "-y", "-i", wav, "-filter:a", "atempo=%.4f" % atempo,
                            "-ar", "44100", "-ac", "2", out],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NOWIN)
            wav, dur = out, duration(out)
    if dur:
        log("[подгонка] голос %.1f с (цель %.1f с)" % (dur, target))
    return wav


def voice_calibration_db(engine, voice=None):
    """Базовый сдвиг голоса к цели 100 % (RMS первых 4 с сырого фона).

    У Edge, gTTS и Piper разный исходный уровень, а у голосов Piper — ещё и
    разный тембр/громкость. Таблица составлена по замерам; неизвестный голос
    получает средний сдвиг движка, неизвестный движок — 0 дБ (как раньше)."""
    table = VOICE_CALIBRATION_DB.get(engine)
    if not table:
        return 0.0
    if voice:
        name = os.path.basename(str(voice).replace("\\", "/"))
        if name in table:
            return table[name]
        if str(voice) in table:
            return table[str(voice)]
    return DEFAULT_VOICE_CALIBRATION_DB.get(engine, 0.0)


def voice_gain(engine=None, voice=None):
    """Итоговый множитель громкости: процент 50..200 % × калибровка голоса.

    100 % = целевая громкость (RMS первых 4 с сырого фона), а не «как отдал
    движок»: движки отдают разный уровень, поэтому у каждого голоса свой
    базовый сдвиг. engine/voice можно передать явно; без них берутся
    LAST_RESULT (что реально сработало). Неизвестный движок = 100 % без
    калибровки; отсутствующая настройка = 100 %."""
    if engine is None:
        engine = LAST_RESULT.get("used")
    if voice is None:
        voice = LAST_RESULT.get("voice")
    pct = clamp_volume(SYNTH_VOLUME.get(engine, 100))
    cal_db = voice_calibration_db(engine, voice)
    return (pct / 100.0) * (10.0 ** (cal_db / 20.0))


def mix(voice_wav, out_file=None):
    """Фон + голос с задержкой; громкость голоса — процент синтезатора.
    Диагностика: ffmpeg запускается с захватом stderr. Файл для эфира обязан
    быть 35-секундным миксом с фоном; при отсутствии фона или сбое ffmpeg
    бросаем ошибку, а не подсовываем в эфир голос без фона.
    ВАЖНО: amix=normalize=0 — иначе ffmpeg делит каждый вход на число
    активных дорожек, и «100 %» превращается в 0.5× движка."""
    _check_cancel()
    out_file = out_file or OUT_FILE
    progress("Накладываю голос на фон…")
    log("[микс] фон=%s голос=%s → %s" % (BG_FILE, voice_wav, out_file))
    used = LAST_RESULT.get("used")
    voice = LAST_RESULT.get("voice")
    pct = clamp_volume(SYNTH_VOLUME.get(used, 100))
    log("[микс] громкость голоса: %s %s %d%% (×%.2f, калибровка %+.1f дБ)"
        % (used or "—", voice or "", pct, voice_gain(used, voice),
           voice_calibration_db(used, voice)))
    if not BG_FILE or not os.path.exists(BG_FILE):
        msg = "Фон не найден: %s" % (BG_FILE or "не задан")
        log("[микс] " + msg)
        raise RuntimeError(msg)
    # alimiter — страховка от клиппинга: базовые сдвиги голосов к цели и
    # 200 % дают пики выше 0 dBFS, лимитер подрежет только пики. Длительность
    # не меняется. При этом RMS готового файла может быть ниже цели 100 %.
    fc = ("[0:a]volume=%.2f[bg];"
          "[1:a]volume=%.2f,adelay=%d|%d[vo];"
          "[bg][vo]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
          "alimiter=limit=0.95:level=false:latency=true[out]"
          % (BG_VOLUME, voice_gain(used), BG_DELAY_MS, BG_DELAY_MS))
    try:
        p = subprocess.run([FFMPEG, "-y", "-i", BG_FILE, "-i", voice_wav,
                            "-filter_complex", fc, "-map", "[out]",
                            "-ar", "44100", "-ac", "2", out_file],
                           capture_output=True, text=True, creationflags=NOWIN)
    except Exception as e:  # noqa
        msg = "Не удалось запустить ffmpeg для микса: %s" % e
        log("[микс] " + msg)
        raise RuntimeError(msg)
    if p.returncode != 0:
        detail = (p.stderr or "").strip()[-600:]
        log("[микс] ffmpeg rc=%d: %s" % (p.returncode, detail))
        raise RuntimeError("Не удалось свести голос с фоном (ffmpeg rc=%d)" % p.returncode)
    log("[микс] готово: %s (%.0f кБ)" % (out_file, os.path.getsize(out_file) / 1024.0))


def verify_output(out_file):
    """Проверка готового эфирного файла: существует, не пуст, ровно 35 с."""
    if not out_file or not os.path.isfile(out_file):
        raise RuntimeError("Эфирный файл не создан: %s" % (out_file or "—"))
    size = os.path.getsize(out_file)
    if size <= 1000:
        raise RuntimeError("Эфирный файл слишком мал: %d байт" % size)
    dur = duration(out_file)
    if dur is None:
        raise RuntimeError("Не удалось измерить длительность эфирного файла")
    if abs(dur - OUTPUT_S) > OUTPUT_TOLERANCE_S:
        raise RuntimeError("Длительность эфирного файла %.2f с вместо %.1f с"
                           % (dur, OUTPUT_S))
    return dur


# ================================================================ main
def _run_impl(out_file=None, chain=None):
    out_file = out_file or OUT_FILE
    # Относительный путь (как в config.json: "ПОГОДА.wav") привязываем к каталогу
    # программы, а не к текущему каталогу процесса: GUI мог быть запущен ярлыком
    # или планировщиком с другим CWD, и тогда ffmpeg не мог записать файл.
    if not os.path.isabs(out_file):
        out_file = os.path.join(BASE, out_file)
    # Если заданный каталог недоступен (другая буква диска, папка не смонтирована)
    # — пишем рядом с программой: портативность важнее конкретного пути.
    d = os.path.dirname(out_file)
    if d and not os.path.isdir(d):
        out_file = os.path.join(BASE, os.path.basename(out_file))
        log("[путь] каталог недоступен, пишу рядом с программой: %s" % out_file)
    d = os.path.dirname(out_file)
    if d and not _dir_writable(d):
        alt = os.path.join(WRITE_DIR, os.path.basename(out_file))
        log("[путь] в %s писать нельзя, пишу в %s" % (d, alt))
        out_file = alt
    LAST_RESULT.clear()
    reset_cancel()
    log("%s v%s (%s), автор %s, для %s (%s)" % (APP_NAME, VERSION, STATUS, AUTHOR, STATION, STATION_URL))
    log("[1/3] Получаю прогноз…")
    progress("Получаю прогноз погоды…")
    data = fetch_weather()
    log("[источник] %s" % data.get("source", "неизвестен"))
    _check_cancel()
    log("[2/3] Текст…")
    progress("Данные получены, формирую текст…")
    pri = build_text(data)
    if not pri:
        raise RuntimeError("Не удалось сформировать текст прогноза: пустые данные")
    _check_cancel()
    target = voice_budget()
    log("--- ТЕКСТ ПРОГНОЗА ---")
    for _, s in pri:
        log(s)
    log("--- %d сл., лимит голоса %.1f с ---"
        % (sum(len(s.split()) for _, s in pri), target))
    log("[3/3] Синтез и микс…")
    progress("Текст готов, синтезирую голос…")
    voice = fit(pri, target, chain)
    # Сколько секунд занял голос из отведённого окна — файл фиксирован по
    # длительности фона, а вот заполнение окна меняется от текста к тексту.
    vd = duration(voice)
    LAST_RESULT.update({"voice_dur": round(vd, 1) if vd else None,
                        "budget": round(target, 1)})
    mix(voice, out_file)
    out_dur = verify_output(out_file)
    log("[проверка] эфирный файл: %.2f с, %d байт" % (out_dur, os.path.getsize(out_file)))
    log("Готово: %s" % out_file)
    return out_file


def run(out_file=None, chain=None):
    """Обёртка: чистит временные каталоги синтеза и держит замок синтеза.

    Замок нужен не только для защиты от параллельных запусков: helper
    автообновления берёт тот же файл, поэтому замена exe/_internal не может
    произойти, пока файл создаётся, а новый синтез не стартует посреди
    замены. Если замок занят, ждём (обновление занимает секунды).
    """
    tmp_start = len(_TMP_DIRS)
    lock = applock.FileLock(SYNTH_LOCK)
    try:
        if not lock.acquire(blocking=True, timeout=300):
            raise RuntimeError("Не удалось дождаться завершения обновления "
                               "программы; попробуйте ещё раз")
        return _run_impl(out_file, chain)
    finally:
        lock.release()
        cleanup_tmp(tmp_start)


# ================================================================ управление извне
# Программой можно управлять без окна: из командной строки (планировщик
# Windows, скрипты) и по HTTP (см. weather_gui.py --serve). Разделение простое:
# здесь — разбор настроек и генерация, там — сеть.


def load_config(path=None):
    """config.json рядом с программой (или свой путь). Битого файла не боимся:
    None равнозначен «настроек нет, работаем по умолчанию»."""
    path = path or os.path.join(BASE, "config.json")
    try:
        # utf-8-sig: Блокнот Windows может сохранить JSON с BOM.
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa
        return None


def apply_config(cfg):
    """Настройки из config.json → глобальные параметры модуля.
    Возвращает (out_file, chain); пустые поля игнорируются."""
    global VOICE, EDGE_VOICES, PIPER_MODEL, SYNTH_VOLUME
    SYNTH_VOLUME = dict(DEFAULT_SYNTH_VOLUME)
    if not isinstance(cfg, dict) or not cfg:
        return None, None
    out = cfg.get("out_file")
    if not isinstance(out, str):
        out = None
    chain, voices = None, {}
    synth = cfg.get("synth")
    if isinstance(synth, list):
        names = []
        seen = False
        for s in synth:
            if not isinstance(s, dict) or not s.get("name"):
                continue
            seen = True
            name = s["name"]
            voice = s.get("voice")
            voices[name] = voice if isinstance(voice, str) else ""
            if name in SYNTH_VOLUME:
                SYNTH_VOLUME[name] = clamp_volume(s.get("volume", 100))
            if s.get("enabled"):
                names.append(name)
        if names:
            chain = names
        elif seen:
            # Синтезаторы заданы, но все явно выключены. Раньше это было
            # неотличимо от «настроек нет», и CLI молча брал дефолтную цепочку.
            chain = []
    if voices.get("Edge TTS"):
        VOICE = voices["Edge TTS"]
        # Только выбранный голос: скрытого перебора Светланы после Дмитрия
        # больше нет (см. synth_edge).
        EDGE_VOICES = [VOICE]
    if voices.get("Piper"):
        # Храним имя файла (портативно), а модулю отдаём разрешённый путь.
        PIPER_MODEL = resolve_piper_model(voices["Piper"]) or voices["Piper"]
    return out, chain


def config_view(out_file=None, chain=None):
    """Текущее состояние настроек — для машинного вывода (--show-config, /status).
    out_file/chain можно передать, если вызывающий уже применил config.json."""
    return {
        "app": APP_NAME,
        "version": VERSION,
        "status": STATUS,
        "author": AUTHOR,
        "out_file": out_file or OUT_FILE,
        "synth_chain": list(chain) if chain is not None else list(SYNTH_CHAIN),
        "edge_voice": VOICE,
        "edge_voices": EDGE_VOICES,
        "piper_model": PIPER_MODEL,
        "synth_volume": dict(SYNTH_VOLUME),
        "base": BASE,
        "background": BG_FILE,
        "ffmpeg": FFMPEG,
        "ffprobe": FFPROBE,
    }


# ================================================================ журнал прогонов
# Общий для CLI и GUI: исход каждого запуска (какой движок сработал, что
# пропущено) и защита от двойного срабатывания слота. Лежит ОТДЕЛЬНО от
# config.json: config.json — пользовательские настройки (правит только GUI),
# а это — служебное состояние, которое пишут и GUI, и CLI из планировщика.

RUNSTATE = os.path.join(WRITE_DIR, "runstate.json")
_RUNSTATE_RLOCK = threading.RLock()


@contextmanager
def _runstate_lock(path):
    """Межпроцессная блокировка RMW runstate (GUI + планировщик).

    Без неё два процесса читают один снимок и затирают fired/слоты друг
    друга. На POSIX — flock, на Windows — msvcrt; запись при этом атомарная
    (tmp + os.replace), поэтому чтение без блокировки видит целый файл.
    """
    with _RUNSTATE_RLOCK:
        fh = None
        try:
            fh = open(path + ".lock", "a+b")
        except OSError:
            fh = None
        if fh is None:
            yield
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.02)
                try:
                    yield
                finally:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            fh.close()


def _load_json(path):
    try:
        # utf-8-sig: Блокнот Windows может сохранить runstate с BOM.
        with open(path, encoding="utf-8-sig") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa
        return {}


def _sanitize_runstate(data):
    """Поля не того типа не должны ронять слоты/интерфейс: считаем их пустыми."""
    if not isinstance(data, dict):
        return {}
    for key in ("last_run", "fired", "slot_results"):
        if key in data and not isinstance(data[key], dict):
            data[key] = {}
    sr = data.get("slot_results")
    if isinstance(sr, dict):
        data["slot_results"] = {k: v for k, v in sr.items() if isinstance(v, dict)}
    return data


def _save_json(path, data):
    """Атомарная запись JSON: tmp в том же каталоге + os.replace.
    Читатель никогда не увидит полупустой runstate.json."""
    tmp = None
    try:
        d = os.path.dirname(os.path.abspath(path)) or "."
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".",
                                   suffix=".tmp", dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        # На Windows os.replace может кратковременно получить PermissionError,
        # если читатель как раз открыл файл; несколько повторов безопасны.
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
    except Exception as e:  # noqa
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        log("[runstate] не удалось записать %s: %s" % (path, e))
        return False


def read_runstate(path=None):
    """Служебное состояние прогонов: last_run, slot_results, fired."""
    return _sanitize_runstate(_load_json(path or RUNSTATE))


def write_runstate(data, path=None):
    return _save_json(path or RUNSTATE, data)


def valid_slot(s):
    """Проверка формата HH:MM (00-23, 00-59) для --slot.

    Строго ASCII-цифры и две цифры в каждом поле: «9:5», Unicode-цифры
    иначе дают другие ключи fired (GUI пишет %02d:%02d), и один слот
    отрабатывает дважды — двойной выход в эфир."""
    s = str(s).strip()
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", s):
        return False
    hh, mm = s[:2], s[3:]
    return 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59


def normalize_slot(s):
    """Каноническое 'HH:MM' или None; пробелы по краям допускаем."""
    if s is None:
        return None
    t = str(s).strip()
    return t if valid_slot(t) else None


def record_run(ok, path=None, err=None, slot=None, *, when=None, runstate=None):
    """Записать исход прогона — единая точка для CLI и GUI.
    slot — 'HH:MM' слота, если запуск был по расписанию."""
    slot = normalize_slot(slot) if slot else None
    rs_path = runstate or RUNSTATE
    now = when or datetime.datetime.now()
    lr = {
        "ts": now.isoformat(timespec="seconds"),
        "when": now.strftime("%d.%m, %H:%M"),
        "ok": bool(ok),
        "path": os.path.basename(path) if path else "ПОГОДА.wav",
        "size": os.path.getsize(path) if (path and os.path.exists(path)) else 0,
        "err": (err or "")[:200],
        "used": LAST_RESULT.get("used"),
        "voice": LAST_RESULT.get("voice"),
        "skipped": list(LAST_RESULT.get("skipped") or []),
        "total": LAST_RESULT.get("total") or 0,
        "voice_dur": LAST_RESULT.get("voice_dur"),
        "budget": LAST_RESULT.get("budget"),
    }
    with _runstate_lock(rs_path):
        st = read_runstate(rs_path)
        st["last_run"] = lr
        if slot:
            sr = st.get("slot_results")
            if not isinstance(sr, dict):
                sr = {}
                st["slot_results"] = sr
            sr[slot] = {
                "ts": lr["ts"], "ok": lr["ok"], "used": lr["used"],
                "skipped": lr["skipped"], "total": lr["total"],
            }
        _save_json(rs_path, st)
    return lr


def forget_slot(slot, runstate=None):
    """Забыть всё про слот: и исход, и отметку «уже сработал».

    Без чистки fired удалённый и заново добавленный слот на то же время
    сегодня уже не сработал бы — снаружи это выглядело как поломка.
    """
    slot = normalize_slot(slot)
    if not slot:
        return False
    rs_path = runstate or RUNSTATE
    with _runstate_lock(rs_path):
        st = read_runstate(rs_path)
        sr = st.get("slot_results")
        changed = isinstance(sr, dict) and sr.pop(slot, None) is not None
        fired = st.get("fired")
        if not isinstance(fired, dict):
            fired = {}
        stale = [k for k in fired if k.endswith(" " + slot)]
        for k in stale:
            fired.pop(k, None)
        if stale:
            changed = True
        if not changed:
            return False
        return _save_json(rs_path, st)


def slot_fired(key, runstate=None):
    """True, если слот уже срабатывал (key = 'YYYY-MM-DD HH:MM')."""
    fired = read_runstate(runstate).get("fired")
    if not isinstance(fired, dict):
        return False
    return bool(fired.get(key))


def mark_slot(key, runstate=None):
    """Отметить слот сработавшим — общий флаг для GUI и CLI. True — записано."""
    rs_path = runstate or RUNSTATE
    with _runstate_lock(rs_path):
        st = read_runstate(rs_path)
        fired = st.get("fired")
        if not isinstance(fired, dict):
            fired = {}
            st["fired"] = fired
        fired[key] = datetime.datetime.now().isoformat(timespec="seconds")
        if len(fired) > 400:                    # держим только свежие
            for k in sorted(fired)[:len(fired) - 400]:
                fired.pop(k, None)
        return _save_json(rs_path, st)


def _selftest_impl(chain=None):
    checks = {}
    for name, tool in (("ffmpeg", FFMPEG), ("ffprobe", FFPROBE)):
        try:
            r = subprocess.run([tool, "-version"], capture_output=True, text=True, timeout=15)
            checks[name] = (r.returncode == 0)
        except Exception as e:  # noqa
            checks[name] = False
            checks["%s_err" % name] = str(e)[:120]
    try:
        data = fetch_weather()
        checks["network"] = True
        checks["sentences"] = len(build_text(data))
    except Exception as e:  # noqa
        checks["network"] = False
        checks["network_err"] = str(e)[:160]
    try:
        wav = synthesize(["Проверка синтеза речи."], chain)
        checks["synth"] = bool(wav and os.path.getsize(wav) > 0)
    except Exception as e:  # noqa
        checks["synth"] = False
        checks["synth_err"] = str(e)[:160]
    checks["ok"] = (all(checks.get(k) for k in ("ffmpeg", "ffprobe", "network", "synth"))
                    and checks.get("sentences", 0) > 0)
    return checks


def selftest(chain=None):
    """Проверка окружения без записи эфирного файла: ffmpeg/ffprobe, сеть, синтез.
    chain — тестируемая цепочка (None → SYNTH_CHAIN). Возвращает dict для --json.

    Держит тот же замок, что run() и helper обновления: диагностика не должна
    идти одновременно с заменой программных файлов.
    """
    tmp_start = len(_TMP_DIRS)
    lock = applock.FileLock(SYNTH_LOCK)
    try:
        if not lock.acquire(blocking=True, timeout=300):
            raise RuntimeError("Не удалось дождаться завершения обновления "
                               "программы; попробуйте ещё раз")
        return _selftest_impl(chain)
    finally:
        lock.release()
        cleanup_tmp(tmp_start)


def _run_result(out_file, chain):
    """Запустить синтез с уже применёнными настройками и вернуть машинный итог."""
    path = run(out_file, chain)
    return {
        "ok": True,
        "path": path,
        "size": os.path.getsize(path) if path and os.path.exists(path) else 0,
        "duration": duration(path) if path else None,
    }


def generate(out_file=None, chain=None, cfg=None):
    """Точка входа для внешних вызовов: применить настройки и сгенерировать файл."""
    out_cfg, chain_cfg = apply_config(cfg if cfg is not None else load_config())
    return _run_result(out_file or out_cfg,
                       chain if chain is not None else chain_cfg)


def cli(argv=None):
    """Командная строка. Примеры:
        weather.py --run
        weather.py --run --out D:\\radio\\ПОГОДА.wav --json
        weather.py --run --chain "Edge TTS,gTTS" --voice ru-RU-SvetlanaNeural
        weather.py --show-config
    Без аргументов — прежнее поведение: сгенерировать файл по config.json."""
    global SYNTH_CHAIN, VOICE, EDGE_VOICES, PIPER_MODEL
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        # Прежнее поведение: сгенерировать файл по config.json. Важно вернуть
        # код 0, а не путь (sys.exit(путь) давал код 1 и печатал путь в stderr).
        cfg = load_config()
        out_cfg, chain_cfg = apply_config(cfg)
        try:
            res = _run_result(out_cfg, chain_cfg)
        except Exception as e:  # noqa
            log("[ошибка] %s" % e)
            record_run(False, None, str(e))
            print("Ошибка: %s" % e, file=sys.stderr)
            return 1
        record_run(True, res.get("path"), None)
        print("Готово: %s" % res["path"])
        return 0

    ap = argparse.ArgumentParser(
        prog="weather.py",
        description="WeatherCast 73.76: прогноз погоды для Радио 7 (Ростов-на-Дону) → ПОГОДА.wav")
    ap.add_argument("--run", action="store_true", help="сгенерировать файл и выйти")
    ap.add_argument("--out", metavar="PATH",
                    help="куда писать WAV (по умолчанию — из config.json)")
    ap.add_argument("--chain", metavar="A,B,C",
                    help="порядок синтезаторов через запятую: \"Edge TTS,gTTS,Piper\"")
    ap.add_argument("--voice", metavar="NAME", help="голос Edge TTS")
    ap.add_argument("--piper-model", metavar="PATH", help="модель Piper (.onnx)")
    ap.add_argument("--config", metavar="PATH", help="свой config.json вместо встроенного")
    ap.add_argument("--json", action="store_true", help="машинный вывод в stdout")
    ap.add_argument("--show-config", action="store_true",
                    help="напечатать действующие настройки и выйти")
    ap.add_argument("--selftest", action="store_true",
                    help="проверить ffmpeg, сеть и синтез без записи эфирного файла")
    ap.add_argument("--slot", metavar="HH:MM",
                    help="отметить слот расписания: исход ляжет в slot_results "
                         "и повтор того же слота будет заблокирован")
    args = ap.parse_args(argv)

    if args.config is not None:
        if not os.path.isfile(args.config):
            msg = "Файл настроек не найден: %s" % args.config
            if args.json:
                print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 2
        try:
            with open(args.config, encoding="utf-8-sig") as fh:
                raw_cfg = json.load(fh)
            if not isinstance(raw_cfg, dict):
                raise ValueError("ожидался JSON-объект")
        except Exception as e:  # noqa
            msg = "Не удалось прочитать настройки %s: %s" % (args.config, e)
            if args.json:
                print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 2

    # Сначала config, затем CLI-overrides: иначе --voice/--piper-model
    # перетирались значениями из config.json.
    cfg = load_config(args.config)
    out_cfg, chain_cfg = apply_config(cfg)
    if args.chain:
        SYNTH_CHAIN = [s.strip() for s in args.chain.split(",") if s.strip()]
        chain_cfg = SYNTH_CHAIN
    if args.voice:
        VOICE = args.voice
        EDGE_VOICES = [VOICE]
    if args.piper_model:
        PIPER_MODEL = args.piper_model
    if args.out:
        out_cfg = args.out

    if args.show_config:
        print(json.dumps(config_view(out_cfg, chain_cfg),
                         ensure_ascii=False, indent=2))
        return 0
    if args.selftest:
        res = selftest() if chain_cfg is None else selftest(chain_cfg)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            for k, v in res.items():
                print("%s: %s" % (k, v))
        return 0 if res.get("ok") else 1
    if not args.run:
        ap.print_help()
        return 2

    # --slot: запуск по расписанию. Отмечаем слот ДО старта, чтобы повторный
    # запуск в ту же минуту (второй планировщик, ручной пуск) не дублировал эфир.
    slot = None
    # Именно `is not None`: `--slot ""` даёт пустую строку, а она falsy —
    # с `if args.slot` пустой слот молча превращался в запуск без отметки,
    # и защита от двойного выхода в эфир не включалась.
    if args.slot is not None:
        slot = normalize_slot(args.slot)
        if slot is None:
            msg = "Некорректное время слота: %r (ожидается HH:MM)" % args.slot
            if args.json:
                print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 2
        slot_key = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d"), slot)
        if slot_fired(slot_key):
            msg = "Слот %s уже отработал — пропускаю" % slot
            print(json.dumps({"ok": False, "skipped_slot": slot},
                             ensure_ascii=False) if args.json else msg)
            return 0
        if not mark_slot(slot_key):
            msg = ("Не удалось отметить слот %s: runstate недоступен — "
                   "запуск отменён, чтобы не допустить дубля" % slot)
            log("[слот] " + msg)
            if args.json:
                print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
            else:
                print(msg, file=sys.stderr)
            return 1

    try:
        res = _run_result(out_cfg, chain_cfg)
    except Exception as e:  # noqa
        log("[ошибка] %s" % e)
        record_run(False, None, str(e), slot)
        if args.json:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        else:
            print("Ошибка: %s" % e, file=sys.stderr)
        return 1
    record_run(True, res.get("path"), None, slot)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print("Готово: %s" % res["path"])
    return 0


if __name__ == "__main__":
    sys.exit(cli())
