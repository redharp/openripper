import hashlib
import io
import os
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from openripper import api, engine_upload
from openripper.config import Settings
from openripper.ripper import RipperError, UVRIPBackend

HEADERS = {"Content-Type": "application/octet-stream"}
URL = "/api/engine/upload"
SAMPLE = b"test fixture"
DIGEST = hashlib.sha256(SAMPLE).hexdigest()


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENRIPPER_ENGINE_COMMAND", raising=False)
    prefs = tmp_path / "config" / "openripper.json"
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(prefs))
    settings = Settings(
        library_root=tmp_path,
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        preferences_path=prefs,
        simulate=True,
        auto_rip=False,
        udev_discovery=False,
        compatibility_check=False,
        poll_interval=999,
    )
    with TestClient(api.create_app(settings)) as client:
        yield client, prefs


def approve(prefs):
    prefs.parent.mkdir(exist_ok=True)
    prefs.with_name("uvrip-trusted.sha256").write_text(DIGEST + "  uvrip\n")


def test_unapproved_bytes_never_reach_the_filesystem_or_probe(server, monkeypatch):
    client, prefs = server
    probe = AsyncMock()
    monkeypatch.setattr(UVRIPBackend, "scan_disc", probe)
    assert client.post(URL, content=SAMPLE).status_code == 415
    assert client.post(URL, headers=HEADERS, content=b"").status_code == 422
    assert client.post(URL, headers=HEADERS, content=b"PK\x03\x04abc").status_code == 422
    assert client.post(URL, headers=HEADERS, content=SAMPLE).status_code == 422
    monkeypatch.setattr(engine_upload, "MAX_UPLOAD", 2)
    assert client.post(URL, headers=HEADERS, content=SAMPLE).status_code == 413
    probe.assert_not_called()
    assert not prefs.exists()
    assert not engine_upload.engine_directory(prefs).exists()


def test_approved_upload_and_restore_preserve_other_preferences(server, monkeypatch):
    client, prefs = server
    before = client.get("/api/settings").json()
    approve(prefs)
    probe = AsyncMock(return_value=[object()])
    monkeypatch.setattr(UVRIPBackend, "scan_disc", probe)
    for _ in range(2):
        response = client.post(URL, content=SAMPLE, headers=HEADERS)
        assert response.status_code == 200, response.text
    path = Path(response.json()["engine_command"])
    assert path.read_bytes() == SAMPLE
    assert path.name == engine_upload.EXECUTABLE
    assert os.access(path, os.X_OK)
    assert Settings.from_env().engine_command == str(path)
    assert client.get("/api/capabilities").json()["engine_uploaded"]
    assert client.post("/api/engine/default", json={}).status_code == 200
    assert client.get("/api/settings").json() == before
    assert Settings.from_env().engine_command == ""
    assert probe.await_count == 3


def test_probe_or_persistence_failure_keeps_previous_settings(server, monkeypatch):
    client, prefs = server
    approve(prefs)
    before = client.get("/api/settings").json()
    probe = AsyncMock(side_effect=RipperError("incompatible build"))
    monkeypatch.setattr(UVRIPBackend, "scan_disc", probe)
    assert client.post(URL, content=SAMPLE, headers=HEADERS).status_code == 422
    probe.side_effect = None
    probe.return_value = [object()]
    monkeypatch.setattr(api, "persist_settings", fail_save)
    assert client.post(URL, content=SAMPLE, headers=HEADERS).status_code == 422
    assert not list(prefs.parent.rglob(engine_upload.EXECUTABLE))
    assert not prefs.exists()
    assert client.get("/api/settings").json() == before


def fail_save(_settings):
    raise OSError("read-only configuration")


def test_server_override_and_jobs_started_during_scan_prevent_activation(server, monkeypatch):
    client, prefs = server
    approve(prefs)
    monkeypatch.setenv("OPENRIPPER_ENGINE_COMMAND", "/fixed/path")
    assert client.post(URL, content=SAMPLE, headers=HEADERS).status_code == 409
    monkeypatch.delenv("OPENRIPPER_ENGINE_COMMAND")
    client.post("/api/poll")
    job = client.get("/api/overview").json()["active_jobs"][0]

    async def probe(_self, device):
        assert device == "mock://"
        client.app.state.database.update_job(job["id"], status="needs_review")
        return [object()]

    monkeypatch.setattr(UVRIPBackend, "scan_disc", probe)
    assert client.post(URL, content=SAMPLE, headers=HEADERS).status_code == 409
    assert client.post("/api/engine/default", json={}).status_code == 409
    assert not prefs.exists()


@pytest.mark.parametrize("system", ["windows", "linux"])
async def test_latest_release_matches_extracted_binary_and_archive(monkeypatch, system):
    windows = system == "windows"
    target = f"{system}-x86_64"
    monkeypatch.setattr(engine_upload, "host_target", lambda: target)
    binary = "uvrip.exe" if windows else "uvrip"
    monkeypatch.setattr(engine_upload, "EXECUTABLE", binary)
    folder = "uvrip-v1.2.3-" + target
    filename = folder + (".zip" if windows else ".tar.gz")
    member = folder + "/" + binary
    buf = io.BytesIO()
    if windows:
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(member, SAMPLE)
    else:
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            entry = tarfile.TarInfo(member)
            entry.size = len(SAMPLE)
            t.addfile(entry, io.BytesIO(SAMPLE))
    contents = buf.getvalue()
    asset = {"name": filename, "digest": "sha256:" + hashlib.sha256(contents).hexdigest()}

    def upstream(request):
        assert request.method == "GET" and not request.content
        if request.url.host == "api.github.com":
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.2.3",
                    "draft": False,
                    "prerelease": False,
                    "assets": [asset],
                },
            )
        assert (
            str(request.url)
            == f"https://github.com/redharp/uvrip/releases/download/v1.2.3/{filename}"
        )
        return httpx.Response(200, content=contents)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw),
    )
    assert await engine_upload.latest_build(DIGEST) == "v1.2.3"
    assert await engine_upload.latest_build("0" * 64) is None
    asset["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="digest mismatch"):
        await engine_upload.latest_build(DIGEST)


@pytest.mark.skipif(not os.getenv("OPENRIPPER_ENGINE_BIN"), reason="requires the release CLI")
def test_upload_release_executable_and_scan_with_saved_path(server):
    client, _ = server
    executable = Path(os.environ["OPENRIPPER_ENGINE_BIN"])
    response = client.post(URL, content=executable.read_bytes(), headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["titles"] > 0
    assert client.get("/api/capabilities").json()["engine_release"] == engine_upload.BUNDLED_VERSION
    assert Settings.from_env().engine_command == response.json()["engine_command"]
    assert client.post("/api/engine/test").json()["titles"] == response.json()["titles"]
