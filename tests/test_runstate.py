# -*- coding: utf-8 -*-
"""Журнал прогонов (runstate.json): исход, слоты, отметка «сработал».

Это общий контракт GUI и CLI: если он сломан, слот либо теряется, либо
срабатывает дважды.
"""
import datetime
import json
import threading

import weather


def use_result(used="Edge TTS", skipped=(), total=3, voice_dur=54.3, budget=58.0):
    weather.LAST_RESULT.clear()
    weather.LAST_RESULT.update({"used": used, "skipped": list(skipped),
                                "total": total, "voice_dur": voice_dur,
                                "budget": budget})


def test_record_run_writes_last_run(tmp_path):
    p = tmp_path / "runstate.json"
    use_result()
    lr = weather.record_run(True, None, slot=None, runstate=str(p))
    data = weather.read_runstate(str(p))
    assert data["last_run"]["ok"] is True
    assert data["last_run"]["total"] == 3
    assert data["last_run"]["voice_dur"] == 54.3
    assert data["last_run"]["budget"] == 58.0
    assert lr["skipped"] == []


def test_record_run_skipped_is_warning_payload(tmp_path):
    p = tmp_path / "runstate.json"
    use_result(used="gTTS", skipped=("Piper",))
    weather.record_run(True, None, slot="09:00", runstate=str(p))
    st = weather.read_runstate(str(p))
    assert st["slot_results"]["09:00"]["skipped"] == ["Piper"]


def test_mark_slot_blocks_second_run(tmp_path):
    p = tmp_path / "runstate.json"
    key = "2026-10-24 09:00"
    assert weather.slot_fired(key, runstate=str(p)) is False
    weather.mark_slot(key, runstate=str(p))
    assert weather.slot_fired(key, runstate=str(p)) is True


def test_forget_slot_clears_result_and_fired(tmp_path):
    """Удалил слот и добавил заново — он должен сработать снова."""
    p = tmp_path / "runstate.json"
    key = "2026-10-24 09:00"
    use_result()
    weather.record_run(True, None, slot="09:00", runstate=str(p))
    weather.mark_slot(key, runstate=str(p))

    weather.forget_slot("09:00", runstate=str(p))

    st = weather.read_runstate(str(p))
    assert "09:00" not in (st.get("slot_results") or {})
    assert not (st.get("fired") or {}).get(key)


def test_forget_slot_keeps_other_slots(tmp_path):
    p = tmp_path / "runstate.json"
    use_result()
    weather.record_run(True, None, slot="09:00", runstate=str(p))
    weather.mark_slot("2026-10-24 09:00", runstate=str(p))
    weather.mark_slot("2026-10-24 12:00", runstate=str(p))

    weather.forget_slot("09:00", runstate=str(p))

    st = weather.read_runstate(str(p))
    assert "2026-10-24 12:00" in (st.get("fired") or {})


def test_cancel_flag_raises_cancelled(tmp_path):
    weather.reset_cancel()
    weather.request_cancel()
    try:
        with __import__("pytest").raises(weather.Cancelled):
            weather._check_cancel()
    finally:
        weather.reset_cancel()
    weather._check_cancel()   # после сброса не бросает


def test_wrong_field_types_are_ignored(tmp_path):
    p = tmp_path / "runstate.json"
    p.write_text(json.dumps({"fired": None, "slot_results": [],
                             "last_run": "мусор"}), encoding="utf-8")
    st = weather.read_runstate(str(p))
    assert st["fired"] == {}
    assert st["slot_results"] == {}
    assert st["last_run"] == {}
    assert weather.slot_fired("2026-12-15 09:00", runstate=str(p)) is False
    assert weather.mark_slot("2026-12-15 09:00", runstate=str(p)) is True
    weather.record_run(True, None, slot="09:00", runstate=str(p))
    st = weather.read_runstate(str(p))
    assert st["last_run"]["ok"] is True
    assert "09:00" in st["slot_results"]


def test_runstate_bom_is_read(tmp_path):
    p = tmp_path / "runstate.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(
        {"fired": {"2026-12-15 09:00": "да"}}).encode("utf-8"))
    assert weather.slot_fired("2026-12-15 09:00", runstate=str(p)) is True


def test_mark_slot_reports_write_failure(tmp_path):
    assert weather.mark_slot("2026-12-15 09:00",
                             runstate=str(tmp_path / "нет" / "runstate.json")) is False


def test_read_runstate_never_sees_empty_during_writes(tmp_path):
    p = tmp_path / "runstate.json"
    weather.write_runstate({"fired": {}, "slot_results": {}}, str(p))
    stop = threading.Event()
    errors = []

    def writer():
        try:
            for i in range(120):
                weather.mark_slot("2026-12-15 09:%02d" % (i % 60), runstate=str(p))
        finally:
            stop.set()

    t = threading.Thread(target=writer)
    t.start()
    while not stop.is_set():
        st = weather.read_runstate(str(p))
        if not st or "fired" not in st:
            errors.append(st)
    t.join()
    assert errors == []


def test_two_writers_do_not_lose_fired(tmp_path):
    p = tmp_path / "runstate.json"
    weather.write_runstate({"fired": {}, "slot_results": {}}, str(p))

    def marker():
        for i in range(40):
            weather.mark_slot("2026-12-15 09:%02d" % i, runstate=str(p))

    def recorder():
        weather.LAST_RESULT.clear()
        weather.LAST_RESULT.update({"used": "Edge TTS", "skipped": [], "total": 3})
        for i in range(40):
            weather.record_run(True, None, slot="12:%02d" % i, runstate=str(p))

    ts = [threading.Thread(target=marker), threading.Thread(target=recorder)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    st = weather.read_runstate(str(p))
    assert len(st["fired"]) == 40
    assert len(st["slot_results"]) == 40
