#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WeatherCast 73.76 — интерфейс (PySide6/Qt).

Автор: AVAIM0013 (псевдоним).

Раскладка (переработана 23.10.2026 по референсу дашборда):
  1. шапка — имя и версия;
  2. три KPI-карточки: последний выпуск, следующий слот, синтезаторы —
     состояние видно одним взглядом, без чтения журнала;
  3. строка статуса + главное действие (прогресс и кнопка) — сразу под KPI;
  4. расписание — первое, что настраивают чаще всего;
  5. синтезаторы — порядок, голоса и громкость;
  6. файл погоды — путь сохранения;
  7. журнал — свёрнут, открывается при необходимости.

Единый дизайн: Fusion + style.py. Модель статусов по исходу последнего
запуска: success / warning / error / neutral.
"""

import os
import sys
import json
import datetime

from PySide6.QtCore import Qt, QThread, Signal, QTimer, QUrl, QSize, QRectF
from PySide6.QtGui import (QDesktopServices, QFont, QShortcut, QKeySequence,
                           QColor, QPixmap, QPainter, QValidator)
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QComboBox, QCheckBox, QProgressBar, QFileDialog, QSpinBox,
    QGroupBox, QMessageBox, QTextEdit, QStyle, QFrame, QSizePolicy,
)

# BASE — каталог для записи (config.json, ПОГОДА.wav): рядом с exe в сборке.
if getattr(sys, "frozen", False):
    BASE = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import weather  # noqa: E402
import style    # noqa: E402

CONFIG = os.path.join(BASE, "config.json")
EDGE_VOICES = ["ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural"]
# Технические имена остаются в config.json и в вызовах синтеза, а в списке
# выбора показываем человеческие подписи.
EDGE_LABELS = {"ru-RU-DmitryNeural": "Дмитрий",
               "ru-RU-SvetlanaNeural": "Светлана"}
PIPER_LABELS = {"denis": "Денис", "dmitri": "Дмитрий",
                "irina": "Ирина", "ruslan": "Руслан"}


def piper_voice_label(path):
    """ru_RU-denis-medium.onnx → «Денис»; незнакомое имя показываем как есть."""
    base = os.path.basename(path)
    parts = base.split("-")
    key = parts[1].lower() if len(parts) > 1 else ""
    return PIPER_LABELS.get(key, base)
SYNTH_NAMES = ("Edge TTS", "gTTS", "Piper")

# ---- единая сетка (кратно 4 px) ------------------------------------------
PAD = 10         # внутренний отступ контейнеров
GAP = 10         # промежуток между блоками
H = 30           # высота полей ввода
H_BAR = 38       # высота прогресса и главной кнопки
BTN_MIN_W = 88   # минимальная ширина кнопки
BTN_SQ = 24      # квадратная кнопка (▲▼)
ROW_H = 30       # высота строки расписания

# исход запуска → цвет лампочки (см. lamp_pixmap; цвета — из style.py)
COLOR_KEY = {"success": "SUCCESS", "warning": "WARNING",
             "error": "ERROR", "neutral": "NEUTRAL", "info": "ACCENT"}


def repolish(w):
    """Перечитать QSS после смены свойства виджета (state и т.п.)."""
    w.style().unpolish(w)
    w.style().polish(w)


def lamp_pixmap(color, size=14):
    """Круглый индикатор-«лампочка»: яркое ядро в мягком ореоле.

    Системные иконки Qt (круговые стрелки, галочка в круге) выбивались из
    тёмного дашборда — состояние теперь читается цветом и формой одного
    элемента: красная лампочка — идёт запись, зелёная — готово.
    """
    dpr = 2                      # чёткие края на HiDPI
    pm = QPixmap(size * dpr, size * dpr)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(dpr)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    c = QColor(color)
    halo = QColor(c)
    halo.setAlpha(70)
    p.setBrush(halo)
    p.drawEllipse(QRectF(0.5, 0.5, size - 1.0, size - 1.0))
    p.setBrush(c)
    r = size * 0.28
    p.drawEllipse(QRectF(size / 2.0 - r, size / 2.0 - r, r * 2, r * 2))
    p.end()
    return pm


def dot_pixmap(color, size=8):
    """Цветная точка-маркер для строки расписания."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(0, 0, size - 1, size - 1)
    p.end()
    return pm


class HourSpin(QSpinBox):
    """Часы 0–23: ручной ввод с клавиатуры, значение зажимается в диапазон.

    Важен именно ручной ввод: щёлкнуть по полю, набрать «7», Enter. Стрелки —
    бонус. Ввод вне диапазона не отвергается молча, а приводится к границе:
    «25» станет 23, «-1» станет 0. Невнятный текст («abc») не меняет значение.
    """

    def __init__(self):
        super().__init__()
        self.setRange(0, 23)
        self.setWrapping(True)
        self.setKeyboardTracking(False)   # применять значение по Enter/уходу фокуса

    def textFromValue(self, v):
        return "%02d" % v

    def validate(self, text, pos):
        # QSpinBox по умолчанию отвергает текст вне диапазона — тогда «25»
        # молча игнорировалось бы. Принимаем любой текст: диапазон применяет
        # valueFromText. Мусор оставляет прежнее значение.
        return (QValidator.Acceptable, text, pos)

    def valueFromText(self, text):
        try:
            n = int(str(text).strip())
        except ValueError:
            return self.value()
        return max(0, min(23, n))


class MinuteSpin(QSpinBox):
    """Минуты: стрелки шагом 15 для быстрого выбора, ручной ввод — любой 0–59.

    Шаг относится только к стрелкам/колесу; набранное с клавиатуры число не
    округляется (нужно точное значение, например 07). Вне диапазона — зажим:
    «75» станет 59, «-3» станет 0. Мусор оставляет прежнее значение.
    """

    STEP = 15

    def __init__(self):
        super().__init__()
        self.setRange(0, 59)
        self.setSingleStep(self.STEP)
        self.setWrapping(True)
        self.setKeyboardTracking(False)

    def textFromValue(self, v):
        return "%02d" % v

    def stepBy(self, steps):
        # Стрелки идут по кругу 0 → 15 → 30 → 45 → 0, независимо от ручного
        # значения: 31 вверх даст 45, вниз — 30. Ручной ввод 0–59 не трогаем.
        n = self.value()
        S = self.STEP
        if steps > 0:
            nxt = (n // S + 1) * S if n % S == 0 else ((n // S) + 1) * S
            self.setValue(0 if nxt > 45 else nxt)
        elif steps < 0:
            nxt = ((n - 1) // S) * S if n > 0 else 45
            self.setValue(45 if nxt < 0 else nxt)

    def validate(self, text, pos):
        return (QValidator.Acceptable, text, pos)

    def valueFromText(self, text):
        try:
            n = int(str(text).strip())
        except ValueError:
            return self.value()
        return max(0, min(59, n))


DEFAULTS = {
    "out_file": os.path.join(BASE, "ПОГОДА.wav"),
    "synth": [
        {"name": "Edge TTS", "enabled": True, "voice": EDGE_VOICES[0], "volume": 100},
        {"name": "gTTS", "enabled": True, "voice": "", "volume": 100},
        {"name": "Piper", "enabled": True, "voice": "", "volume": 100},
    ],
    "schedule": [],
}

# Если синтез не успел начаться в минуту слота (окно открыто в :50, движок
# занят ручным запуском), догоняем слот в пределах этого окна.
SLOT_GRACE_SECONDS = 120


def _sanitize_cfg(data):
    """Валидный JSON с полями не того типа не должен ронять окно.

    Структуру config.json правит GUI, но пользователь/старая версия/Блокнот
    могли оставить строку вместо списка или число вместо пути. Приводим
    известные поля к безопасному виду, сохраняя остальные ключи.
    """
    base = json.loads(json.dumps(DEFAULTS))
    if not isinstance(data, dict):
        return base
    out = dict(data)
    for key, default in base.items():
        out.setdefault(key, default)
    if not isinstance(out.get("out_file"), str):
        out["out_file"] = base["out_file"]

    items = []
    if isinstance(out.get("synth"), list):
        for src in out["synth"]:
            if not isinstance(src, dict):
                continue
            name = src.get("name")
            if not isinstance(name, str) or name not in SYNTH_NAMES:
                continue
            enabled = src.get("enabled")
            if isinstance(enabled, bool):
                en = enabled
            elif isinstance(enabled, int) and enabled in (0, 1):
                en = bool(enabled)
            else:
                en = True
            voice = src.get("voice")
            volume = src.get("volume", 100)
            if isinstance(volume, bool):
                volume = 100
            items.append({
                "name": name,
                "enabled": en,
                "voice": voice if isinstance(voice, str) else "",
                "volume": weather.clamp_volume(volume),
            })
    uniq, seen = [], set()
    for item in items:
        if item["name"] in seen:
            continue
        seen.add(item["name"])
        uniq.append(item)
    for default in base["synth"]:
        if default["name"] not in seen:
            uniq.append(json.loads(json.dumps(default)))
    out["synth"] = uniq

    sched = []
    used_times = set()
    if isinstance(out.get("schedule"), list):
        for src in out["schedule"]:
            if isinstance(src, dict):
                t, en = src.get("time"), src.get("enabled", True)
            else:
                t, en = src, True
            nt = weather.normalize_slot(t)
            if not nt or nt in used_times:
                continue
            used_times.add(nt)
            if isinstance(en, bool):
                en_ok = en
            elif isinstance(en, int) and en in (0, 1):
                en_ok = bool(en)
            else:
                en_ok = True
            sched.append({"time": nt, "enabled": en_ok})
    out["schedule"] = sched
    return out


# ================================================================ worker
class Worker(QThread):
    done = Signal(str)
    fail = Signal(str)
    logline = Signal(str)
    progress = Signal(str)      # короткая стадия/попытка для прогресс-бара

    def __init__(self, out_file, chain):
        super().__init__()
        self.out_file = out_file
        self.chain = chain

    def run(self):
        try:
            path = weather.run(out_file=self.out_file, chain=self.chain)
            self.done.emit(path)
        except weather.Cancelled:
            weather.log("[отмена] Прервано оператором")
            self.fail.emit("Прервано оператором")
        except Exception as e:  # noqa
            # Причину сбоя обязательно пишем в weather.log: после перезапуска
            # окна она должна остаться в журнале, а не только в runstate.
            weather.log("[ошибка] %s" % e)
            self.fail.emit(str(e))


# ================================================================ строка синтезатора
class SynthRow:
    """Виджеты одной строки синтезатора (раскладываются в общий QGridLayout)."""

    def __init__(self, name, options, current, enabled, badge, badge_color, on_move,
                 volume=100):
        self.name = name

        self.check = QCheckBox()
        self.check.setChecked(bool(enabled))
        self.check.setFixedWidth(24)
        self.check.setToolTip("Включить синтезатор в цепочку")

        self.label = QLabel(name)
        self.label.setFixedWidth(84)

        self.combo = QComboBox()
        for lab, val in options:
            self.combo.addItem(lab, val)
        idx = self.combo.findData(current)
        if idx < 0 and current:
            # Старый config.json хранил абсолютный путь (в том числе Windows):
            # сверяем по имени файла, иначе выбор молча падал на первый пункт.
            base = os.path.basename(str(current).replace("\\", "/"))
            idx = self.combo.findData(base)
        if idx >= 0:
            self.combo.setCurrentIndex(idx)
        self.combo.setEnabled(len(options) > 1)   # выбор только если есть из чего
        self.combo.setMinimumWidth(118)
        self.combo.setFixedHeight(H)

        self.badge = QLabel(badge)
        self.badge.setFixedWidth(50)
        if badge_color:
            self.badge.setStyleSheet("color: %s;" % badge_color)

        # Громкость голоса этого синтезатора. Подпись обязательна: без неё
        # поле «100 %» легко спутать с бейджем, а стрелки порядка — с
        # регулировкой громкости. Стрелки ВНУТРИ поля меняют громкость,
        # ▲▼ справа — только порядок цепочки.
        self.volume_label = QLabel("Громк.")
        self.volume_label.setFixedWidth(40)
        lf = self.volume_label.font()
        lf.setPointSize(8)
        self.volume_label.setFont(lf)
        self.volume_label.setStyleSheet("color: %s;" % style.color("TEXT_SECOND"))
        self.volume_label.setToolTip("Громкость голоса этого синтезатора, %")

        self.volume = QSpinBox()
        self.volume.setObjectName("volume")
        self.volume.setRange(weather.VOLUME_MIN, weather.VOLUME_MAX)
        self.volume.setSingleStep(5)
        self.volume.setSuffix("%")
        self.volume.setAlignment(Qt.AlignCenter)
        self.volume.setFixedSize(80, H)
        self.volume.setKeyboardTracking(False)
        self.volume.setValue(weather.clamp_volume(volume))
        self.volume.setToolTip(
            "Громкость голоса этого синтезатора, 50–200 %.\n"
            "100 % — исходная громкость движка; больше — громче.\n"
            "Стрелки внутри поля — громкость; ▲▼ справа — порядок.")

        # ▲▼ — иконками: метрики глифов ▲/▼ разные, кнопки «плыли» по ширине
        sty = QApplication.style()
        self.up = QPushButton()
        self.up.setObjectName("arr")
        self.up.setIcon(sty.standardIcon(QStyle.SP_ArrowUp))
        self.up.setFixedSize(BTN_SQ, BTN_SQ)
        self.up.setToolTip("Выше приоритетом")
        self.up.clicked.connect(lambda: on_move(self, -1))

        self.down = QPushButton()
        self.down.setObjectName("arr")
        self.down.setIcon(sty.standardIcon(QStyle.SP_ArrowDown))
        self.down.setFixedSize(BTN_SQ, BTN_SQ)
        self.down.setToolTip("Ниже приоритетом")
        self.down.clicked.connect(lambda: on_move(self, 1))

        # обе кнопки — как один контрол «порядок»
        self.order = QWidget()
        ob = QHBoxLayout(self.order)
        ob.setContentsMargins(0, 0, 0, 0)
        ob.setSpacing(2)
        ob.addWidget(self.up)
        ob.addWidget(self.down)

    def voice(self):
        """Выбранный голос/модель (значение, а не подпись)."""
        return self.combo.currentData()


# ================================================================ строка расписания
class SchedRow(QWidget):
    """Строка слота: [✓] ● 06:00  ✓ статус  [×]."""

    def __init__(self, time_str, enabled):
        super().__init__()
        self.time_str = time_str
        self.setFixedHeight(ROW_H)
        h = QHBoxLayout(self)
        h.setContentsMargins(8, 0, 8, 0)
        h.setSpacing(8)

        self.check = QCheckBox()
        self.check.setChecked(bool(enabled))
        self.check.setFixedWidth(24)
        self.check.setToolTip("Слот активен")

        self.dot = QLabel()
        self.dot.setFixedSize(8, 8)
        self.dot.setPixmap(dot_pixmap(style.color("NEUTRAL")))

        self.tlabel = QLabel(time_str)
        tf = self.tlabel.font()
        tf.setPointSize(9)
        tf.setBold(True)
        self.tlabel.setFont(tf)
        self.tlabel.setFixedWidth(48)

        self.status = QLabel("")
        sf = self.status.font()
        sf.setPointSize(8)
        self.status.setFont(sf)

        self.btn_del = QPushButton("×")
        self.btn_del.setObjectName("del")
        self.btn_del.setFixedSize(22, 22)
        self.btn_del.setToolTip("Удалить время")

        h.addWidget(self.check)
        h.addWidget(self.dot)
        h.addWidget(self.tlabel)
        h.addWidget(self.status, 1)
        h.addWidget(self.btn_del)

    def set_outcome(self, kind, text):
        col = style.color(COLOR_KEY.get(kind, "NEUTRAL"))
        self.dot.setPixmap(dot_pixmap(col))
        self.status.setText(text)
        self.status.setProperty("state", kind)
        repolish(self.status)

    def enabled(self):
        return self.check.isChecked()


# ================================================================ окно
class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("root")   # несёт фон окна (см. style.py)
        # QWidget не рисует QSS-рамку без этого флага — окантовка окна
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowTitle("WeatherCast 73.76")
        self.cfg = self.load_cfg()
        self.worker = None
        self._fired_slot = None
        self._cancelling = False   # отмена запрошена, ждём завершения worker
        self._close_pending = False  # закрыть окно после остановки worker
        self._last_output = None   # фактический путь последнего успешного файла
        self._progress_live = False  # принимать ли строки стадий от ядра

        self._build()
        self._apply_cfg()
        self._refresh_status()
        self._update_schedule_status()

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self.save_cfg)
        self._wire_autosave()

        QShortcut(QKeySequence("Ctrl+O"), self, self.pick_out)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_schedule)
        self.timer.start(20000)          # раз в 20 с проверяем расписание

        # Страховка от гонки «отмена до старта run()»: run() в начале сбрасывает
        # CANCEL, поэтому, пока идёт отмена, повторяем request_cancel каждые 100 мс.
        self._cancel_timer = QTimer(self)
        self._cancel_timer.setInterval(100)
        self._cancel_timer.timeout.connect(self._reassert_cancel)

    # -------------------------------------------------- конфиг
    def load_cfg(self):
        if os.path.exists(CONFIG):
            try:
                # utf-8-sig: Блокнот Windows может сохранить config с BOM.
                with open(CONFIG, encoding="utf-8-sig") as fh:
                    data = json.load(fh)
                return _sanitize_cfg(data)
            except Exception:  # noqa
                pass
        return _sanitize_cfg({})

    def save_cfg(self):
        self.cfg["out_file"] = self.out_edit.text()
        self.cfg["synth"] = [
            {"name": r.name,
             "enabled": r.check.isChecked(),
             "voice": r.voice() or "",
             "volume": r.volume.value()}
            for r in self.rows
        ]
        self.cfg["schedule"] = [
            {"time": self._sched_row(i).time_str,
             "enabled": self._sched_row(i).enabled()}
            for i in range(self.sched.count())
        ]
        try:
            with open(CONFIG, "w", encoding="utf-8") as fh:
                json.dump(self.cfg, fh, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa
            # Раньше молча: при read-only папке настройки тихо терялись.
            self.append_log("Не удалось сохранить config.json: %s" % e)

    def _touch(self):
        if hasattr(self, "_save_timer"):
            self._save_timer.start(500)

    def _wire_autosave(self):
        self.out_edit.textChanged.connect(self._touch)
        for r in self.rows:
            r.check.toggled.connect(self._touch)
            r.check.toggled.connect(self._refresh_syn_card)
            r.combo.currentIndexChanged.connect(self._touch)
            r.volume.valueChanged.connect(self._touch)

    # -------------------------------------------------- KPI-карточки
    def _make_card(self, title):
        card = QWidget()
        card.setObjectName("card")
        card.setProperty("state", "neutral")
        card.setMinimumHeight(70)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 8, 12, 10)
        v.setSpacing(1)
        t = QLabel(title)
        t.setObjectName("cardTitle")
        val = QLabel("—")
        val.setObjectName("cardValue")
        sub = QLabel("")
        sub.setObjectName("cardSub")
        v.addWidget(t)
        v.addWidget(val)
        v.addWidget(sub)
        return {"w": card, "value": val, "sub": sub}

    @staticmethod
    def _card_set(card, value, sub, state):
        card["value"].setText(value)
        card["sub"].setText(sub)
        card["w"].setProperty("state", state)
        repolish(card["w"])

    # -------------------------------------------------- сборка UI
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(GAP)

        # шапка: название слева, версия справа
        head = QWidget()
        hh = QHBoxLayout(head)
        hh.setContentsMargins(2, 0, 2, 0)
        hh.setSpacing(8)
        self.app_title = QLabel(getattr(weather, "APP_NAME", "WeatherCast 73.76"))
        tf = self.app_title.font()
        tf.setPointSize(13)
        tf.setBold(True)
        self.app_title.setFont(tf)
        self.ver_chip = QLabel("v%s · %s" % (weather.VERSION, weather.STATUS))
        vf = self.ver_chip.font()
        vf.setPointSize(8)
        self.ver_chip.setFont(vf)
        self.ver_chip.setProperty("state", "version")
        repolish(self.ver_chip)
        hh.addWidget(self.app_title)
        hh.addStretch(1)
        hh.addWidget(self.ver_chip)
        root.addWidget(head)

        # KPI: три карточки — состояние одним взглядом
        kpi = QHBoxLayout()
        kpi.setSpacing(GAP)
        self.card_last = self._make_card("ПОСЛЕДНИЙ ВЫПУСК")
        self.card_next = self._make_card("СЛЕДУЮЩИЙ СЛОТ")
        self.card_syn = self._make_card("СИНТЕЗАТОРЫ")
        for c in (self.card_last, self.card_next, self.card_syn):
            kpi.addWidget(c["w"], 1)
        root.addLayout(kpi)

        # строка статуса: иконка + текст исхода последнего прогона
        strip = QWidget()
        hs = QHBoxLayout(strip)
        hs.setContentsMargins(2, 0, 2, 0)
        hs.setSpacing(8)
        self.status_icon = QLabel()
        self.status_icon.setFixedSize(16, 16)
        self.status_text = QLabel("")
        self.status_text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        hs.addWidget(self.status_icon)
        hs.addWidget(self.status_text, 1)
        root.addWidget(strip)

        # главное действие: прогресс + кнопка
        ab = QHBoxLayout()
        ab.setSpacing(GAP)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(True)
        self.bar.setAlignment(Qt.AlignCenter)
        self.bar.setFormat("Ожидание")
        self.bar.setFixedHeight(H_BAR)
        self.btn_run = QPushButton("Создать файл погоды")
        self.btn_run.setObjectName("primary")
        self.btn_run.setShortcut(QKeySequence("F5"))
        self.btn_run.setToolTip("Создать файл погоды (F5)")
        self.btn_run.setFixedSize(220, H_BAR)
        self.btn_run.clicked.connect(self.run_or_cancel)
        ab.addWidget(self.bar, 1)
        ab.addWidget(self.btn_run)
        root.addLayout(ab)

        # расписание
        gb_sch = QGroupBox("РАСПИСАНИЕ (ЕЖЕДНЕВНО)")
        vs2 = QVBoxLayout(gb_sch)
        vs2.setContentsMargins(10, 26, 10, 10)
        vs2.setSpacing(8)

        entry = QHBoxLayout()
        entry.setSpacing(8)
        self.hh = HourSpin()
        self.hh.setFixedSize(64, H)
        self.hh.setAlignment(Qt.AlignCenter)
        self.hh.setToolTip("Часы: 0–23, можно ввести с клавиатуры")
        self.mm = MinuteSpin()
        self.mm.setFixedSize(64, H)
        self.mm.setAlignment(Qt.AlignCenter)
        self.mm.setToolTip("Минуты: стрелки шагом 15, ввод любой 0–59")
        # Enter в любом из полей = «Добавить»
        self.hh.lineEdit().returnPressed.connect(self.add_time)
        self.mm.lineEdit().returnPressed.connect(self.add_time)
        b_add = QPushButton("Добавить")
        b_add.setFixedHeight(H)
        b_add.setMinimumWidth(BTN_MIN_W)
        b_add.clicked.connect(self.add_time)
        lbl_h = QLabel("ч")
        lbl_m = QLabel("мин")
        for lbl in (lbl_h, lbl_m):
            lbf = lbl.font()
            lbf.setPointSize(8)
            lbl.setFont(lbf)
            lbl.setStyleSheet("color: %s;" % style.color("TEXT_SECOND"))
        entry.addWidget(self.hh)
        entry.addWidget(lbl_h)
        entry.addWidget(self.mm)
        entry.addWidget(lbl_m)
        entry.addStretch(1)
        entry.addWidget(b_add)
        vs2.addLayout(entry)

        self.sched = QListWidget()
        self.sched.setAlternatingRowColors(True)
        self.sched.setMinimumHeight(ROW_H + 6)
        self.sched.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.sched.setSelectionMode(QListWidget.NoSelection)
        vs2.addWidget(self.sched)
        root.addWidget(gb_sch)

        # синтезаторы
        gb_syn = QGroupBox("СИНТЕЗАТОРЫ · ПОРЯДОК И ГРОМКОСТЬ")
        vs = QVBoxLayout(gb_syn)
        vs.setContentsMargins(10, 26, 10, 10)
        vs.setSpacing(6)
        self.syn_grid = QGridLayout()
        self.syn_grid.setContentsMargins(0, 0, 0, 0)
        self.syn_grid.setHorizontalSpacing(8)
        self.syn_grid.setVerticalSpacing(8)
        self.syn_grid.setColumnStretch(2, 1)
        vs.addLayout(self.syn_grid)
        root.addWidget(gb_syn)

        # файл погоды
        gb_out = QGroupBox("ФАЙЛ ПОГОДЫ")
        hl = QHBoxLayout(gb_out)
        hl.setContentsMargins(10, 26, 10, 10)
        hl.setSpacing(8)
        self.out_edit = QLineEdit(self.cfg["out_file"])
        self.out_edit.setFixedHeight(H)
        self.out_edit.setMinimumWidth(200)
        self.out_edit.setToolTip(self.cfg["out_file"])
        self.out_edit.setCursorPosition(0)      # показывать начало пути, не хвост
        btn = QPushButton("Выбрать…")
        btn.setFixedHeight(H)
        btn.setMinimumWidth(84)
        btn.clicked.connect(self.pick_out)
        self.btn_open = QPushButton("Папка")
        self.btn_open.setFixedHeight(H)
        self.btn_open.setMinimumWidth(70)
        self.btn_open.setToolTip("Открыть папку с файлом")
        self.btn_open.clicked.connect(self.open_folder)
        self.btn_play = QPushButton("Прослушать")
        self.btn_play.setFixedHeight(H)
        self.btn_play.setMinimumWidth(96)
        self.btn_play.setToolTip("Открыть ПОГОДА.wav в плеере")
        self.btn_play.clicked.connect(self.play_file)
        hl.addWidget(self.out_edit, 1)
        hl.addWidget(btn)
        hl.addWidget(self.btn_play)
        hl.addWidget(self.btn_open)
        root.addWidget(gb_out)

        # журнал (сворачиваемый)
        self.log_box = QGroupBox("ЖУРНАЛ")
        self.log_box.setCheckable(True)
        self.log_box.setChecked(False)
        outer = QVBoxLayout(self.log_box)
        outer.setContentsMargins(0, 26, 0, 0)
        outer.setSpacing(0)
        self.log_content = QWidget()
        vl = QVBoxLayout(self.log_content)
        vl.setContentsMargins(10, 0, 10, 10)
        vl.setSpacing(4)
        rowl = QHBoxLayout()
        rowl.addStretch(1)
        b_copy = QPushButton("Копировать")
        b_copy.setObjectName("del")
        b_copy.setFixedHeight(24)
        b_copy.setToolTip("Скопировать журнал в буфер")
        b_copy.clicked.connect(self.copy_log)
        b_clear = QPushButton("Очистить")
        b_clear.setObjectName("del")
        b_clear.setFixedHeight(24)
        b_clear.setToolTip("Очистить журнал")
        b_clear.clicked.connect(self.clear_log)
        rowl.addWidget(b_copy)
        rowl.addWidget(b_clear)
        vl.addLayout(rowl)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        lf = QFont()
        lf.setFamilies(["Consolas", "Cascadia Mono", "monospace"])
        lf.setPointSizeF(8.5)
        self.log.setFont(lf)
        vl.addWidget(self.log, 1)
        outer.addWidget(self.log_content)
        self.log_box.toggled.connect(self.log_content.setVisible)
        self.log_content.setVisible(False)
        root.addWidget(self.log_box)

    def _apply_cfg(self):
        existing = {s["name"]: s for s in self.cfg["synth"]}
        order = [s["name"] for s in self.cfg["synth"]]
        order = [n for n in order if n in SYNTH_NAMES]
        for name in SYNTH_NAMES:
            if name not in order:
                order.append(name)
        self.rows = []
        for name in order:
            s = existing.get(name, {"enabled": True, "voice": ""})
            btext, bcolor = self.badge_for(name)
            row = SynthRow(name, self.voice_options(name),
                           s.get("voice", ""), s.get("enabled", True),
                           btext, bcolor, self.move_row,
                           s.get("volume", 100))
            self.rows.append(row)
        self._relayout_synths()
        # расписание: новый формат {time,enabled} или старый ["HH:MM", ...]
        for item in self.cfg.get("schedule", []):
            if isinstance(item, dict):
                t, en = item.get("time", ""), item.get("enabled", True)
            else:
                t, en = str(item), True
            if self._valid_time(t):
                self.add_sched_row(t, bool(en), touch=False)
        self._fit_sched_height()

    def voice_options(self, name):
        """Подписи для списка голосов: человеческие имена, значения — технические.

        У Piper раньше был пункт «авто (по умолчанию)» с пустым значением, и
        он дублировал первый файл из voices/ (synth_piper при пустой модели
        берёт первый по алфавиту — ru_RU-denis-medium.onnx). Теперь в списке
        только реальные голоса, и первый из них выбран явно.
        """
        if name == "Edge TTS":
            return [(EDGE_LABELS.get(v, v), v) for v in EDGE_VOICES]
        if name == "Piper":
            models = self.piper_models()
            if not models:
                return [("нет моделей", "")]
            # Значение — имя файла, а не путь: config.json должен переживать
            # перенос папки на другую машину (см. weather.resolve_piper_model).
            return [(piper_voice_label(p), os.path.basename(p)) for p in models]
        return [("Русский", "")]        # gTTS — один голос

    def badge_for(self, name):
        """Бейдж строки: (текст, цвет). «1 голос» — ограничение, «офлайн» — режим."""
        if name == "gTTS":
            return "1 голос", style.color("TEXT_SECOND")
        if name == "Piper":
            return "офлайн", style.color("OFFLINE")
        return "", ""

    # -------------------------------------------------- раскладка синтезаторов
    def _relayout_synths(self):
        while self.syn_grid.count():
            self.syn_grid.takeAt(0)
        n = len(self.rows)
        for i, r in enumerate(self.rows):
            self.syn_grid.addWidget(r.check, i, 0)
            self.syn_grid.addWidget(r.label, i, 1)
            self.syn_grid.addWidget(r.combo, i, 2)
            self.syn_grid.addWidget(r.badge, i, 3)
            self.syn_grid.addWidget(r.volume_label, i, 4)
            self.syn_grid.addWidget(r.volume, i, 5)
            self.syn_grid.addWidget(r.order, i, 6)
            r.up.setEnabled(i > 0)
            r.down.setEnabled(i < n - 1)
            r.label.setToolTip("Приоритет: %d" % (i + 1))

    def move_row(self, row, d):
        i = self.rows.index(row)
        j = i + d
        if not (0 <= j < len(self.rows)):
            return
        self.rows[i], self.rows[j] = self.rows[j], self.rows[i]
        self._relayout_synths()
        self._refresh_syn_card()
        self._touch()

    def piper_models(self):
        """Найти модели Piper (.onnx) в каталогах проекта, без дублей."""
        seen = set()
        out = []
        for d in (os.path.join(BASE, "voices"), os.path.join(weather.RES, "voices"), BASE, weather.RES):
            if not os.path.isdir(d):
                continue
            for f in sorted(os.listdir(d)):
                if not f.endswith(".onnx"):
                    continue
                p = os.path.join(d, f)
                real = os.path.realpath(p)
                if real in seen:
                    continue
                seen.add(real)
                out.append(p)
        return out

    # -------------------------------------------------- журнал
    def append_log(self, s):
        self.log.append(s)

    def copy_log(self):
        QApplication.clipboard().setText(self.log.toPlainText())

    def clear_log(self):
        if self.log.document().blockCount() > 100:
            if QMessageBox.question(self, "Журнал",
                                    "Очистить журнал? (много строк)") != QMessageBox.Yes:
                return
        self.log.clear()

    # -------------------------------------------------- статус (исход запуска)
    def _when_str(self, dt):
        today = datetime.date.today()
        if dt.date() == today:
            return "Сегодня, %s" % dt.strftime("%H:%M")
        if dt.date() == today - datetime.timedelta(days=1):
            return "Вчера, %s" % dt.strftime("%H:%M")
        return dt.strftime("%d.%m, %H:%M")

    def _outcome(self, lr):
        """Из last_run → (kind, текст статуса)."""
        if not lr:
            return "neutral", "Файл ещё не создан"
        when = lr.get("when", "")
        if not lr.get("ok"):
            err = (lr.get("err") or "").strip()
            tail = (" · " + err[:100]) if err else ""
            return "error", "%s · файл не создан%s" % (when, tail)
        size = lr.get("size", 0)
        sz = " · %.1f МБ" % (size / 1048576.0) if size else ""
        total = lr.get("total", 0)
        used = total - len(lr.get("skipped", []) or [])
        if lr.get("skipped"):
            return ("warning", "%s%s · %d/%d синт., пропущен %s"
                    % (when, sz, used, total, ", ".join(lr["skipped"])))
        return "success", "%s%s · %d/%d синт." % (when, sz, used, total or used)

    def _last_run(self):
        """Последний прогон — из общего runstate.json: его пишут и GUI,
        и CLI из планировщика, поэтому статус не зависит от того, кто запускал."""
        lr = weather.read_runstate().get("last_run") or {}
        if not lr:
            return None
        ts = lr.get("ts")
        if ts:
            try:
                lr = dict(lr)
                lr["when"] = self._when_str(datetime.datetime.fromisoformat(ts))
            except Exception:  # noqa
                pass
        return lr

    def _card_last_values(self, lr):
        """Короткие значения для KPI-карточки последнего выпуска."""
        if not lr:
            return "—", "файл ещё не создан", "neutral"
        kind, _ = self._outcome(lr)
        val = "—"
        ts = lr.get("ts")
        if ts:
            try:
                dt = datetime.datetime.fromisoformat(ts)
                val = dt.strftime("%H:%M") if dt.date() == datetime.date.today() \
                    else dt.strftime("%d.%m")
            except Exception:  # noqa
                pass
        total = lr.get("total") or 0
        used = total - len(lr.get("skipped") or []) if total else 0
        size = lr.get("size") or 0
        sz = "%.1f МБ" % (size / 1048576.0) if size else ""
        # Длительность голоса из отведённого окна — главный параметр для эфира.
        vd, bud = lr.get("voice_dur"), lr.get("budget")
        voice = ("%.0f/%.0f с" % (vd, bud)) if vd and bud else ""
        parts = []
        if voice:
            parts.append(voice)
        if lr.get("skipped"):
            parts.append("пропущен %s" % ", ".join(lr["skipped"]))
        else:
            parts.append("%d/%d синт." % (used or total, total or used))
        if sz:
            parts.append(sz)
        if not lr.get("ok"):
            sub = "ошибка · файл не создан"
        else:
            sub = " · ".join(parts)
        return val, sub, kind

    def _refresh_syn_card(self):
        names = self.active_chain()
        self._card_set(self.card_syn, "%d из %d" % (len(names), len(self.rows)),
                       " → ".join(names) if names else "не включены",
                       "info" if names else "warning")

    def _refresh_status(self):
        lr = self._last_run()
        kind, text = self._outcome(lr)
        # При успехе подробности уже в KPI-карточке — здесь достаточно сигнала.
        shown = "Готово" if kind == "success" else text
        self.status_icon.setPixmap(
            lamp_pixmap(style.color(COLOR_KEY.get(kind, "NEUTRAL"))))
        self.status_text.setText(shown)
        self.status_text.setToolTip("" if kind == "success" else text)
        self.status_text.setProperty("state", kind)
        repolish(self.status_text)
        self.status_icon.setVisible(True)
        self.status_text.setVisible(True)
        val, sub, ckind = self._card_last_values(lr)
        self._card_set(self.card_last, val, sub, ckind)
        self._refresh_syn_card()

    def _record_run(self, ok, path=None, err=None, slot=None):
        """Записать исход запуска в общий runstate.json (см. weather.record_run).
        Пишет туда же, куда и CLI из планировщика, — GUI лишь показывает."""
        weather.record_run(ok, path, err, slot)
        self._refresh_status()

    # -------------------------------------------------- действия
    def pick_out(self):
        p, _ = QFileDialog.getSaveFileName(self, "Куда сохранять ПОГОДА.wav",
                                           self.out_edit.text(), "WAV (*.wav)")
        if p:
            self.out_edit.setText(p)
            self.out_edit.setToolTip(p)
            self.out_edit.setCursorPosition(0)

    def _resolved_output_path(self):
        """Фактический файл последнего выпуска: путь из поля, а если его нет —
        сохранённый on_done(path). Нужен после fallback по недоступному пути."""
        raw = self.out_edit.text()
        p = raw if os.path.isabs(raw) else os.path.join(BASE, raw)
        if os.path.isfile(p):
            return p
        if self._last_output and os.path.isfile(self._last_output):
            return self._last_output
        return p

    def open_folder(self):
        p = self._resolved_output_path()
        d = os.path.dirname(p) or BASE
        if not os.path.isdir(d) and self._last_output:
            d = os.path.dirname(self._last_output) or BASE
        if os.path.isdir(d):
            QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    def play_file(self):
        """Открыть готовый файл в системном плеере (проверить результат)."""
        p = self._resolved_output_path()
        if os.path.isfile(p):
            QDesktopServices.openUrl(QUrl.fromLocalFile(p))
        else:
            QMessageBox.information(self, "Прослушать",
                                    "Файл ещё не создан:\n%s" % p)

    # -------------------------------------------------- расписание
    @staticmethod
    def _valid_time(t):
        # Единый разбор с CLI (weather.valid_slot): одно правило на оба входа.
        return weather.valid_slot(t)

    def _sched_row(self, i):
        it = self.sched.item(i)
        return self.sched.itemWidget(it)

    def _fit_sched_height(self):
        # Без слотов список минимален; со слотами — по числу строк, но не выше
        # 160 px, чтобы окно влезало на 768 px.
        n = self.sched.count()
        h = min(ROW_H * n, 160) if n else ROW_H + 6
        self.sched.setFixedHeight(h)

    def add_sched_row(self, time_str, enabled=True, touch=True):
        time_str = weather.normalize_slot(time_str) or str(time_str)
        it = QListWidgetItem()
        row = SchedRow(time_str, enabled)
        it.setSizeHint(QSize(0, ROW_H))
        self.sched.addItem(it)
        self.sched.setItemWidget(it, row)
        row.check.toggled.connect(self._update_schedule_status)
        row.check.toggled.connect(self._touch)
        row.btn_del.clicked.connect(lambda _=False, i=it: self.remove_sched_item(i))
        self._fit_sched_height()
        if touch:
            self._update_schedule_status()
            self._touch()

    def remove_sched_item(self, it):
        row = self.sched.itemWidget(it)
        if row is None:
            return
        if QMessageBox.question(self, "Расписание",
                                "Удалить слот %s из ежедневного расписания?"
                                % row.time_str) == QMessageBox.Yes:
            weather.forget_slot(row.time_str)
            self.sched.takeItem(self.sched.row(it))
            self._fit_sched_height()
            self._update_schedule_status()
            self._touch()

    def add_time_str(self, t):
        raw = t
        t = weather.normalize_slot(t)
        if t is None:
            QMessageBox.warning(self, "Расписание",
                                "Некорректное время: %s" % raw)
            return
        if t in [self._sched_row(i).time_str for i in range(self.sched.count())]:
            QMessageBox.information(self, "Расписание", "Время %s уже добавлено." % t)
            return
        self.add_sched_row(t, True, touch=True)

    def add_time(self):
        # Сначала применяем набранный текст: если пользователь жмёт «Добавить»,
        # не выходя из поля, значение ещё не могло быть интерпретировано.
        self.hh.interpretText()
        self.mm.interpretText()
        self.add_time_str("%02d:%02d" % (self.hh.value(), self.mm.value()))

    @staticmethod
    def _left(delta):
        secs = int(delta.total_seconds())
        if secs < 60:
            return "сейчас"
        if secs < 3600:
            return "через %d мин" % (secs // 60)
        return "через %d ч %d мин" % (secs // 3600, (secs % 3600) // 60)

    def _slot_outcome_text(self, row, now, own_cand, passed):
        """Короткий статус слота: строка должна читаться одним взглядом.

        own_cand — ближайший момент ЭТОГО слота, а не общий «следующий слот»:
        иначе все будущие строки показывали одно и то же «через N мин».
        """
        res = (weather.read_runstate().get("slot_results") or {}).get(row.time_str)
        if isinstance(res, dict):
            # slot_results хранится без даты в ключе: вчерашний «ок» не должен
            # выглядеть сегодняшним результатом слота.
            try:
                if datetime.datetime.fromisoformat(
                        str(res.get("ts", ""))).date() != datetime.date.today():
                    res = None
            except (TypeError, ValueError):
                res = None
        else:
            res = None
        if not row.enabled():
            return "neutral", "выключен"
        if res:
            total = res.get("total", 0)
            used = total - len(res.get("skipped", []) or [])
            if not res.get("ok"):
                return "error", "ошибка"
            if res.get("skipped"):
                return "warning", "частично · %d/%d" % (used, total)
            return "success", "ок · %d/%d" % (total or used, total or used)
        if passed:
            return "neutral", "нет данных"
        if own_cand:
            return "neutral", self._left(own_cand - now)
        return "neutral", "предстоит"

    def _update_schedule_status(self):
        now = datetime.datetime.now()
        items = []
        for i in range(self.sched.count()):
            row = self._sched_row(i)
            if row is None:
                continue
            cand = None
            passed = False
            if self._valid_time(row.time_str):
                hh, mm = (int(x) for x in row.time_str.split(":"))
                today_at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                passed = today_at <= now
                cand = today_at + datetime.timedelta(days=1) if passed else today_at
            items.append((row, cand, passed))

        next_cand = None
        for row, cand, passed in items:
            if row.enabled() and cand is not None:
                if next_cand is None or cand < next_cand:
                    next_cand = cand

        for row, cand, passed in items:
            # Своё время слота, а не next_cand: у каждой строки свой отсчёт.
            kind, text = self._slot_outcome_text(row, now, cand, passed)
            row.set_outcome(kind, text)

        if next_cand is None:
            self._card_set(self.card_next, "—", "нет активных слотов", "neutral")
        else:
            sub = self._left(next_cand - now)
            if next_cand.date() != now.date():
                sub = "завтра, " + sub
            self._card_set(self.card_next, next_cand.strftime("%H:%M"), sub, "info")

    # -------------------------------------------------- запуск
    def active_chain(self):
        return [r.name for r in self.rows if r.check.isChecked()]

    def run_now(self, slot=None):
        """Запустить синтез. True — стартовали, False — не смогли."""
        if self._cancelling or self._close_pending or self._progress_live:
            return False
        if self.worker and self.worker.isRunning():
            return False
        self._cancelling = False
        chain = self.active_chain()
        if not chain:
            QMessageBox.warning(self, "Синтезаторы", "Не включён ни один синтезатор.")
            return False
        ev = next((r.voice() for r in self.rows if r.name == "Edge TTS"), "")
        if ev:
            weather.VOICE = ev
            weather.EDGE_VOICES = [ev] + [v for v in EDGE_VOICES if v != ev]
        pm = next((r.voice() for r in self.rows if r.name == "Piper"), "")
        weather.PIPER_MODEL = pm or None
        weather.SYNTH_VOLUME = {r.name: r.volume.value() for r in self.rows}

        self._fired_slot = slot
        self.save_cfg()
        out = self.out_edit.text()
        self.log.clear()
        self._set_busy(True)
        self.set_progress("work", None, "Запуск…")
        self.append_log("Запуск: %s" % ", ".join(chain))
        self.worker = Worker(out, chain)
        self.worker.done.connect(self.on_done)
        self.worker.fail.connect(self.on_fail)
        self.worker.logline.connect(self.append_log)
        self.worker.progress.connect(self.on_progress)
        weather.LOG_HOOK = self.worker.logline.emit
        weather.PROGRESS_HOOK = self.worker.progress.emit
        self._progress_live = True
        self.worker.start()
        return True

    def run_or_cancel(self):
        """Главная кнопка: запуск, а во время работы — прерывание."""
        if self._cancelling or self._close_pending:
            return
        if self.worker and (self.worker.isRunning() or self._progress_live):
            self.cancel_run()
        else:
            self.run_now()

    def _begin_cancel(self):
        """Запросить кооперативную остановку; результат придёт в on_fail/on_done.

        Никакого QThread.terminate(): на PySide6/Python он даёт SIGSEGV.
        Остановка ждёт, пока worker дойдёт до проверки CANCEL (Edge/gTTS/Piper
        и сеть теперь проверяют её сами).
        """
        self._cancelling = True
        self._progress_live = False
        weather.PROGRESS_HOOK = None
        weather.request_cancel()
        self._cancel_timer.start()
        self.append_log("Останавливаю синтез…")
        self.status_text.setText("Идёт запись · Останавливаю…")
        self.bar.setFormat("Останавливаю…")
        self.btn_run.setText("Останавливаю…")
        self.btn_run.setToolTip("Остановка…")
        repolish(self.btn_run)
        repolish(self.status_text)

    def _maybe_close_pending(self):
        if self._close_pending:
            self._close_pending = False
            QTimer.singleShot(0, self.close)

    def cancel_run(self):
        if not (self.worker and self.worker.isRunning()) or self._cancelling:
            return
        if QMessageBox.question(self, "Прервать синтез",
                                "Прервать синтез? Файл не будет создан."
                                ) != QMessageBox.Yes:
            return
        # Пока диалог был открыт, синтез мог завершиться и записать успех.
        # Не отменяем уже готовый файл — иначе статус скажет «не создан»,
        # хотя файл на диске есть.
        if not (self.worker and self.worker.isRunning()):
            return
        self._begin_cancel()

    def _reassert_cancel(self):
        if self._cancelling and self.worker is not None:
            weather.request_cancel()

    def _finish_cancel(self):
        self._cancel_timer.stop()
        self._cancelling = False
        self._progress_live = False
        weather.LOG_HOOK = None
        weather.PROGRESS_HOOK = None
        self._set_busy(False)
        self.set_progress("error", 0, "Прервано")
        self.append_log("Прервано оператором")
        self._record_run(False, None, "Прервано оператором", slot=self._fired_slot)
        self._update_schedule_status()
        self._maybe_close_pending()

    def set_progress(self, state, value, text):
        self.bar.setProperty("state", state if state in ("work", "success", "warning", "error") else "")
        repolish(self.bar)
        if value is None:
            self.bar.setRange(0, 0)          # бесконечный режим
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(value)
        self.bar.setFormat(text)

    def on_progress(self, text):
        """Живая стадия от ядра: что именно сейчас происходит.

        Это ответ на «крутит и крутит»: вместо бесконечного «Синтез…» в
        прогрессе видно «Edge TTS: Дмитрий, попытка 2 из 6…», переход на
        резерв и прочие этапы. Текст идёт из worker-потока сигналом."""
        if self._progress_live and self.worker is not None:
            self.bar.setFormat(text)
            # В неопределённом режиме QProgressBar не рисует format-текст,
            # поэтому дублируем стадию в статусной строке — её видно всегда.
            self.status_text.setText("Идёт запись · " + text)
            self.status_text.setToolTip(text)

    def _set_busy(self, busy):
        """Переключить главную кнопку и статус-строку в режим работы/покоя.

        Состав цепочки здесь намеренно не дублируется: какие синтезаторы
        включены, видно в блоке «Синтезаторы» и в KPI-карточке.
        """
        if busy:
            self.btn_run.setProperty("mode", "cancel")
            self.btn_run.setText("Отмена")
            self.btn_run.setToolTip("Прервать синтез")
            # Красная лампочка = идёт запись (как REC на пульте).
            self.status_icon.setPixmap(lamp_pixmap(style.color("ERROR")))
            self.status_text.setText("Идёт запись")
            self.status_text.setProperty("state", "neutral")
            self.status_icon.setVisible(True)
            self.status_text.setVisible(True)
        else:
            self.btn_run.setProperty("mode", "")
            self.btn_run.setText("Создать файл погоды")
            self.btn_run.setToolTip("Создать файл погоды (F5)")
        repolish(self.btn_run)
        repolish(self.status_text)

    def on_done(self, path):
        self._cancel_timer.stop()
        self._cancelling = False
        self._last_output = path
        self._set_busy(False)
        self._progress_live = False
        weather.LOG_HOOK = None      # поток отработал — не держим ссылку на него
        weather.PROGRESS_HOOK = None
        skipped = weather.LAST_RESULT.get("skipped") or []
        self.set_progress("warning" if skipped else "success", 100,
                          "Готово" if not skipped else "Готово (частично)")
        self.append_log("Готово: %s" % path)
        self._record_run(True, path, slot=self._fired_slot)
        self._update_schedule_status()
        self._maybe_close_pending()

    def on_fail(self, err):
        self._cancel_timer.stop()
        weather.LOG_HOOK = None
        weather.PROGRESS_HOOK = None
        self._progress_live = False
        if self._cancelling:
            # Отмена запрошена пользователем: фиксируем ровно один исход
            # «Прервано оператором» здесь, а не в момент нажатия кнопки.
            self._finish_cancel()
            return
        self._set_busy(False)
        self.set_progress("error", 0, "Ошибка")
        self.append_log("Ошибка: %s" % err)
        self._record_run(False, None, err, slot=self._fired_slot)
        self.log_box.setChecked(True)
        self._update_schedule_status()
        self._maybe_close_pending()

    # -------------------------------------------------- расписание (таймер)
    def check_schedule(self):
        self._update_schedule_status()
        # Внешний запуск из планировщика пишет общий runstate. Пока GUI свободен,
        # подтягиваем его last_run в карточку/статус (иначе до перезапуска окна
        # висел старый «Последний выпуск»).
        if not self._progress_live and not self._cancelling and not self._close_pending:
            self._refresh_status()
        now = datetime.datetime.now()
        grace = datetime.timedelta(seconds=SLOT_GRACE_SECONDS)
        for i in range(self.sched.count()):
            row = self._sched_row(i)
            if not (row and row.enabled()):
                continue
            slot = weather.normalize_slot(row.time_str)
            if slot is None:
                continue
            hh, mm = (int(x) for x in slot.split(":"))
            slot_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            # Догоняем слот в пределах grace: окно могло стартовать в :50,
            # а ручной синтез — занять минуту слота.
            if slot_dt > now or now - slot_dt > grace:
                continue
            key = "%s %s" % (slot_dt.strftime("%Y-%m-%d"), slot)
            if weather.slot_fired(key):
                continue
            if not self.active_chain():
                self.append_log("Расписание: %s — нет включённых синтезаторов, "
                                "слот не отмечен" % key)
                break
            # Отметку ставим ТОЛЬКО если синтез реально стартовал: раньше
            # mark_slot шёл первым, и занятый движок «съедал» слот навсегда.
            self.append_log("Расписание: %s" % key)
            if self.run_now(slot=slot):
                if not weather.mark_slot(key):
                    self.append_log("Расписание: %s — не удалось записать "
                                    "runstate, слот может повториться" % key)
            else:
                self.append_log("Расписание: %s — движок занят, слот не отмечен" % key)
            break

    def closeEvent(self, e):
        # Не уничтожаем работающий QThread: это даёт SIGABRT. Сначала
        # спрашиваем и просим кооперативную отмену, закрываемся после сигнала
        # on_fail/on_done через _maybe_close_pending().
        if self._close_pending:
            e.ignore()
            return
        if self._cancelling:
            # Отмена уже запрошена; дождёмся on_fail/on_done, чтобы исход и
            # runstate были записаны до закрытия окна.
            self._close_pending = True
            e.ignore()
            return
        if (self.worker and self.worker.isRunning()) or self._progress_live:
            if self.worker and self.worker.isRunning():
                if QMessageBox.question(self, "Закрыть программу",
                                        "Идёт синтез. Прервать и закрыть?") \
                        != QMessageBox.Yes:
                    e.ignore()
                    return
                if self.worker and self.worker.isRunning():
                    self._close_pending = True
                    self._begin_cancel()
                    e.ignore()
                    return
            # Воркер уже завершился, но его on_done/on_fail ещё в очереди:
            # дадим сигналу обработаться и закроемся из него.
            if self._progress_live:
                self._close_pending = True
                e.ignore()
                return
        try:
            self.save_cfg()
        except Exception:  # noqa
            pass
        super().closeEvent(e)


# Флаги, при которых тот же exe работает как консольный (см. weather.cli).
# Планировщику Windows GUI не нужен: без этой ветки `WeatherCast-73.76.exe
# --run --slot 07:30` открывал окно и НЕ создавал файл.
CLI_FLAGS = ("--run", "--selftest", "--show-config", "--slot")


def main():
    args = sys.argv[1:]
    if any(a == f or a.startswith(f + "=") for f in CLI_FLAGS for a in args):
        return weather.cli(args)          # без окна: синтез и выход

    app = QApplication(sys.argv)
    style.apply_style(app)          # Fusion + единый QSS
    w = Window()
    # 1366×768: окно с заголовком и панелью задач не должно вылезать за экран.
    # 700 + рамка/заголовок (~40) + панель задач (~40) укладываются в 768.
    w.resize(600, 700)
    w.setMinimumWidth(540)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
