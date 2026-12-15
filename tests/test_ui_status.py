# -*- coding: utf-8 -*-
"""Живой ход синтеза должен быть виден в окне.

В неопределённом режиме QProgressBar не рисует format-текст, поэтому
стадия дублируется в статусной строке. Тест ловит регресс, когда текст
снова пропадает из окна.
"""
import pytest

pytest.importorskip("PySide6")

import weather_gui  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def test_progress_visible_in_status_line(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(weather_gui, "CONFIG", str(tmp_path / "config.json"))
    w = weather_gui.Window()
    try:
        w._progress_live = True
        w.worker = object()
        w.on_progress("Edge TTS: Дмитрий, попытка 2 из 6…")
        assert w.status_text.text() == \
            "Идёт запись · Edge TTS: Дмитрий, попытка 2 из 6…"
    finally:
        w.worker = None
        w.deleteLater()
        QApplication.processEvents()
