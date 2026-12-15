# -*- coding: utf-8 -*-
"""Автообновление: версии, GitHub API, SHA-256, безопасная распаковка, staging."""
import hashlib
import io
import json
import os
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import updater


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        route = self.server.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        status, ctype, body = route
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def http():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.routes = {}
    _PORT[0] = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def make_zip(files, top="WeatherCast 73.76"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(top + "/" + name, data)
    return buf.getvalue()


def release_zip(version="0.28.0", exe=b"NEW EXE", extra=None):
    files = {
        "VERSION": ("%s\nбета\n" % version).encode(),
        "WeatherCast-73.76.exe": exe,
        "_internal/data.txt": b"data",
    }
    if extra:
        files.update(extra)
    return make_zip(files)


def asset_payload(zip_bytes, version="0.28.0", digest=None, prerelease=False,
                  draft=False, asset_name=None, omit_asset=False, no_digest=False):
    asset = {
        "name": asset_name or ("WeatherCast-73.76-%s-win64.zip" % version),
        "size": len(zip_bytes),
        "browser_download_url": "http://127.0.0.1:%s/asset.zip" % _PORT[0],
    }
    if not no_digest:
        asset["digest"] = digest or ("sha256:" + hashlib.sha256(zip_bytes).hexdigest())
    return {
        "tag_name": "v" + version,
        "name": "WeatherCast 73.76 v%s" % version,
        "html_url": "https://example.invalid/release",
        "prerelease": prerelease,
        "draft": draft,
        "assets": [] if omit_asset else [asset],
    }


_PORT = [0]


def setup_api(http, releases, zip_bytes):
    _PORT[0] = http.server_port
    http.routes["/releases"] = (
        200, "application/json", json.dumps(releases).encode())
    http.routes["/asset.zip"] = (200, "application/zip", zip_bytes)
    return "http://127.0.0.1:%d/releases" % http.server_port


@pytest.fixture(autouse=True)
def _api_env(monkeypatch):
    monkeypatch.delenv(updater.API_ENV, raising=False)
    yield


# ---------------------------------------------------------------- версии
def test_version_compare():
    assert updater.normalize_version("v0.28.0") == "0.28.0"
    assert updater.normalize_version("0.28.0-beta") is None
    assert updater.is_newer("0.28.0", "0.27.2")
    assert not updater.is_newer("0.27.2", "0.28.0")
    assert not updater.is_newer("0.28.0", "0.28.0")
    assert not updater.is_newer("bad", "0.28.0")
    assert updater.parse_version("v1.2.3") == (1, 2, 3)


# ---------------------------------------------------------------- GitHub API
def test_fetch_picks_highest_semver_and_skips_prerelease(http, monkeypatch):
    zb = release_zip("0.28.0")
    rels = [
        asset_payload(zb, "0.27.9"),
        asset_payload(zb, "0.28.0"),
        asset_payload(zb, "0.29.0", prerelease=True),
        asset_payload(zb, "0.30.0", draft=True),
    ]
    url = setup_api(http, rels, zb)
    monkeypatch.setenv(updater.API_ENV, url)
    r = updater.fetch_latest_release()
    assert r["version"] == "0.28.0"
    assert r["sha256"] == hashlib.sha256(zb).hexdigest()
    assert r["asset_error"] is None


def test_fetch_requires_digest(http, monkeypatch):
    zb = release_zip("0.28.0")
    rels = [asset_payload(zb, "0.28.0", no_digest=True)]
    monkeypatch.setenv(updater.API_ENV, setup_api(http, rels, zb))
    r = updater.fetch_latest_release()
    assert r["version"] == "0.28.0"
    assert "SHA-256" in r["asset_error"]


def test_fetch_missing_asset_is_error_for_new_version(http, monkeypatch):
    zb = release_zip("0.28.0")
    rels = [asset_payload(zb, "0.28.0", omit_asset=True)]
    monkeypatch.setenv(updater.API_ENV, setup_api(http, rels, zb))
    r = updater.fetch_latest_release()
    assert "нет файлов" in r["asset_error"]


# ---------------------------------------------------------------- staging
def test_check_and_stage_downloads_and_verifies(http, monkeypatch, tmp_path):
    zb = release_zip("0.28.0", exe=b"NEW")
    url = setup_api(http, [asset_payload(zb, "0.28.0")], zb)
    monkeypatch.setenv(updater.API_ENV, url)
    logs = []
    r = updater.check_and_stage(str(tmp_path), "0.27.2", force=True,
                                log=logs.append)
    assert r["ok"] and r["staged"] and r["version"] == "0.28.0"
    stage = updater.stage_dir(str(tmp_path), "0.28.0")
    assert os.path.isfile(os.path.join(stage, "WeatherCast-73.76.exe"))
    assert open(os.path.join(stage, "WeatherCast-73.76.exe"), "rb").read() == b"NEW"
    assert not os.path.exists(os.path.join(tmp_path, ".update", "update-0.28.0.zip.part"))
    st = updater.read_state(str(tmp_path))
    assert st["staged_version"] == "0.28.0"
    assert st["available"] is True
    assert any("загружено" in x for x in logs)


def test_check_no_downgrade(http, monkeypatch, tmp_path):
    zb = release_zip("0.27.2")
    url = setup_api(http, [asset_payload(zb, "0.27.2")], zb)
    monkeypatch.setenv(updater.API_ENV, url)
    r = updater.check_and_stage(str(tmp_path), "0.28.0", force=True)
    assert r["ok"] and r.get("up_to_date")
    st = updater.read_state(str(tmp_path))
    assert st["available"] is False
    assert not os.path.exists(updater.stage_dir(str(tmp_path), "0.27.2"))


def test_check_bad_digest_no_stage(http, monkeypatch, tmp_path):
    zb = release_zip("0.28.0")
    rel = asset_payload(zb, "0.28.0", digest="sha256:" + "0" * 64)
    url = setup_api(http, [rel], zb)
    monkeypatch.setenv(updater.API_ENV, url)
    r = updater.check_and_stage(str(tmp_path), "0.27.2", force=True)
    assert r["ok"] is False and "SHA-256" in r["error"]
    assert not os.path.exists(updater.stage_dir(str(tmp_path), "0.28.0"))
    assert updater.read_state(str(tmp_path))["last_error"]


def test_check_zip_slip_rejected(http, monkeypatch, tmp_path):
    zb = make_zip({
        "VERSION": b"0.28.0\n",
        "WeatherCast-73.76.exe": b"NEW",
        "_internal/data.txt": b"data",
        "../evil.txt": b"evil",
    })
    url = setup_api(http, [asset_payload(zb, "0.28.0")], zb)
    monkeypatch.setenv(updater.API_ENV, url)
    r = updater.check_and_stage(str(tmp_path), "0.27.2", force=True)
    assert r["ok"] is False
    assert "небезопасный путь" in r["error"]
    assert not (tmp_path.parent / "evil.txt").exists()


def test_check_wrong_version_in_zip_rejected(http, monkeypatch, tmp_path):
    zb = release_zip("0.27.9")
    url = setup_api(http, [asset_payload(zb, "0.28.0")], zb)
    monkeypatch.setenv(updater.API_ENV, url)
    r = updater.check_and_stage(str(tmp_path), "0.27.2", force=True)
    assert r["ok"] is False and "VERSION" in r["error"]


def test_failed_recent_is_not_retried_automatically(http, monkeypatch, tmp_path):
    zb = release_zip("0.28.0")
    url = setup_api(http, [asset_payload(zb, "0.28.0")], zb)
    monkeypatch.setenv(updater.API_ENV, url)
    updater.update_state(str(tmp_path), failed_version="0.28.0",
                         failed_at=__import__("time").time(),
                         last_check=0.0)
    r = updater.check_and_stage(str(tmp_path), "0.27.2", force=False)
    assert r.get("failed_recent") is True
    assert not os.path.exists(updater.stage_dir(str(tmp_path), "0.28.0"))


def test_state_sanitized(tmp_path):
    os.makedirs(updater.update_dir(str(tmp_path)), exist_ok=True)
    with open(updater.state_path(str(tmp_path)), "w", encoding="utf-8") as fh:
        json.dump({"last_check": "xx", "available": "yes", "staged_version": 5,
                   "failed_at": None}, fh)
    st = updater.read_state(str(tmp_path))
    assert st["last_check"] == 0.0
    assert st["available"] is True
    assert st["staged_version"] == ""
    assert st["failed_at"] == 0.0


def test_stage_validation(tmp_path):
    v = "0.28.0"
    stage = tmp_path / ".update" / v
    stage.mkdir(parents=True)
    assert not updater.valid_stage(str(stage), v)
    (stage / "VERSION").write_text(v + "\n", encoding="utf-8")
    (stage / "WeatherCast-73.76.exe").write_bytes(b"x")
    assert not updater.valid_stage(str(stage), v)
    (stage / "_internal").mkdir()
    assert updater.valid_stage(str(stage), v)
    assert not updater.valid_stage(str(stage), "0.28.1")


@pytest.mark.skipif(os.name == "nt", reason="chmod 500 на Windows не запрещает запись")
def test_check_read_only_target_reports_error(tmp_path):
    target = tmp_path / "ro"
    target.mkdir()
    target.chmod(0o500)
    try:
        r = updater.check_and_stage(str(target), "0.27.2", force=True)
    finally:
        target.chmod(0o700)
    assert r["ok"] is False
    assert "каталог обновления" in r["error"]
    assert not (target / ".update").exists()


def test_cleanup_old_stages_and_backups(tmp_path):
    base = tmp_path
    ud = base / ".update"
    for v in ("0.27.2", "0.28.0"):
        (ud / v).mkdir(parents=True)
        (ud / v / "VERSION").write_text(v, encoding="utf-8")
    (ud / "0.28.0.extract").mkdir()
    (ud / "update-0.28.0.zip.part").write_bytes(b"part")
    (ud / "state.json").write_text("{}", encoding="utf-8")
    updater.cleanup_old_stages(str(base), keep="0.28.0")
    assert (ud / "0.28.0" / "VERSION").exists()
    assert not (ud / "0.27.2").exists()
    assert not (ud / "0.28.0.extract").exists()
    assert not (ud / "update-0.28.0.zip.part").exists()
    assert (ud / "state.json").exists()
    bd = base / ".backup"
    for i, name in enumerate(("old", "new")):
        d = bd / name
        d.mkdir(parents=True)
        os.utime(d, (1000 + i, 1000 + i))
    updater.cleanup_old_backups(str(base), keep=1)
    assert (bd / "new").exists()
    assert not (bd / "old").exists()


def test_cleanup_preserves_active_staging(tmp_path):
    base = tmp_path
    ud = base / ".update"
    for v in ("0.28.0", "0.29.0"):
        (ud / v).mkdir(parents=True)
        (ud / v / "VERSION").write_text(v, encoding="utf-8")
    updater.update_state(str(base), staged_version="0.28.0",
                         applying="0.28.0", available=True)
    updater.cleanup_old_stages(str(base), keep="0.29.0")
    assert (ud / "0.28.0").exists()
    assert (ud / "0.29.0").exists()
    # применяемая версия не должна удаляться, даже если keep её не содержит
    (ud / "0.30.0").mkdir()
    updater.update_state(str(base), staged_version="0.29.0", applying="")
    updater.cleanup_old_stages(str(base), keep="0.30.0")
    assert (ud / "0.28.0").exists() is False
    assert (ud / "0.29.0").exists()
    assert (ud / "0.30.0").exists()
