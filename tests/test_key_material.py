"""Uploaded key files land where UVRIP reads them, and the tar reaches UVRIP."""

from __future__ import annotations

import io
import stat
import sys
import tarfile

import pytest
from fastapi.testclient import TestClient

from openripper import api, key_material
from openripper.config import Settings
from openripper.ripper import UVRIPBackend

HEADERS = {"Content-Type": "application/octet-stream"}
URL = "/api/keys/upload"
KEYDB = b"; test KEYDB.cfg\n0x0123456789ABCDEF0123456789ABCDEF01234567 = 0xDEADBEEF ; test\n"


def _private_data_tar(members: dict[str, bytes] | list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    entries = members.items() if isinstance(members, dict) else members
    with tarfile.open(fileobj=buffer, mode="w:") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _hkd(number: int = 0x200) -> bytes:
    return b"HKD\x02\x00\x00\x00\x01" + b"\x00\x00\x00\x01" + b"\x37" * 16


@pytest.fixture
def server(tmp_path, monkeypatch):
    keydb_dir = tmp_path / "config-aacs"
    private_dir = tmp_path / "make-mkv"
    monkeypatch.setattr(key_material, "keydb_directory", lambda: keydb_dir)
    monkeypatch.setattr(key_material, "makemkv_data_directory", lambda: private_dir)
    monkeypatch.delenv("UVRIP_HK_CACHE", raising=False)
    monkeypatch.delenv("OPENRIPPER_HK_CACHE", raising=False)
    monkeypatch.delenv("OPENRIPPER_KEYDB", raising=False)
    prefs = tmp_path / "config" / "openripper.json"
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(prefs))
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        preferences_path=prefs,
        simulate=True,
        auto_rip=False,
        udev_discovery=False,
        compatibility_check=False,
        poll_interval=999,
    )
    with TestClient(api.create_app(settings)) as client:
        yield client, keydb_dir, private_dir


def test_keydb_text_is_routed_to_the_aacs_default_not_the_makemkv_dir(server):
    client, keydb_dir, private_dir = server
    response = client.post(URL, headers=HEADERS, content=KEYDB)
    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "keydb"
    assert (keydb_dir / "KEYDB.cfg").read_bytes() == KEYDB
    assert not private_dir.exists()
    capabilities = client.get("/api/capabilities").json()
    assert capabilities["keydb_installed"] is True
    assert capabilities["private_data_installed"] is False
    assert capabilities["keydb_default"] == str(keydb_dir / "KEYDB.cfg")


def test_makemkv_tar_is_routed_to_the_makemkv_dir_and_read_as_hk_cache(server):
    client, keydb_dir, private_dir = server
    tar = _private_data_tar(
        {"hkd_00000200.bin": _hkd(), "MKB_v68_save.tgz": b"ignored", "--index-A.bin": b"x"}
    )
    response = client.post(URL, headers=HEADERS, content=tar)
    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "hk_cache"
    assert response.json()["members"] == 1
    assert (private_dir / "_private_data.tar").read_bytes() == tar
    assert not keydb_dir.exists()
    capabilities = client.get("/api/capabilities").json()
    assert capabilities["private_data_installed"] is True
    assert capabilities["hk_cache"] == str(private_dir / "_private_data.tar")


def test_uploaded_private_data_is_exported_to_the_uvrip_process(tmp_path, monkeypatch):
    private_dir = tmp_path / "make-mkv"
    monkeypatch.setattr(key_material, "makemkv_data_directory", lambda: private_dir)
    monkeypatch.delenv("UVRIP_HK_CACHE", raising=False)
    monkeypatch.delenv("OPENRIPPER_HK_CACHE", raising=False)
    assert key_material.uvrip_environment() == {}

    tar = _private_data_tar({"hkd_00000200.bin": _hkd()})
    key_material.install(tar)
    assert key_material.uvrip_environment() == {
        "UVRIP_HK_CACHE": str((private_dir / "_private_data.tar").resolve())
    }

    # A server override wins over the uploaded MakeMKV default.
    override = tmp_path / "override.tar"
    override.write_bytes(tar)
    monkeypatch.setenv("UVRIP_HK_CACHE", str(override))
    assert key_material.hk_cache_path() == override


def test_rejects_archives_that_uvrip_cannot_use(server):
    client, keydb_dir, private_dir = server
    compressed = io.BytesIO()
    with tarfile.open(fileobj=compressed, mode="w:gz") as archive:
        archive.addfile(tarfile.TarInfo("hkd_00000200.bin"), io.BytesIO(_hkd()))
    link_buf = io.BytesIO()
    with tarfile.open(fileobj=link_buf, mode="w:") as archive:
        info = tarfile.TarInfo("hkd_00000201.bin")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    for body in (
        b"",
        compressed.getvalue(),
        b"PK\x03\x04zip-archive",
        _private_data_tar({"notes.txt": b"no hkd members"}),
        _private_data_tar({"hkd_00000200.bin": b""}),
        _private_data_tar([("hkd_00000200.bin", _hkd()), ("hkd_00000200.bin", _hkd())]),
        link_buf.getvalue(),
        _hkd() + b"\x00" * 512,  # HKD bytes, not a TAR archive
        b"\x00\x01\x02binary",
    ):
        response = client.post(URL, headers=HEADERS, content=body)
        assert response.status_code == 422, (body[:16], response.text)
        assert response.json()["detail"]
    assert not keydb_dir.exists()
    assert not private_dir.exists()
    assert client.post(URL, content=KEYDB).status_code == 415


def test_oversized_upload_is_rejected_before_writing(server, monkeypatch):
    client, keydb_dir, private_dir = server
    monkeypatch.setattr(key_material, "MAX_UPLOAD", 8)
    assert client.post(URL, headers=HEADERS, content=KEYDB).status_code == 413
    assert not keydb_dir.exists()
    assert not private_dir.exists()


def test_upload_preserves_other_preferences_and_replaces_existing_file(server):
    client, keydb_dir, private_dir = server
    before = client.get("/api/settings").json()
    keydb_dir.mkdir()
    (keydb_dir / "KEYDB.cfg").write_bytes(b"old\n")
    assert client.post(URL, headers=HEADERS, content=KEYDB).status_code == 200
    assert (keydb_dir / "KEYDB.cfg").read_bytes() == KEYDB
    assert client.get("/api/settings").json() == before
    leftovers = [p.name for p in keydb_dir.iterdir() if p.name != "KEYDB.cfg"]
    assert leftovers == []


def test_symlinked_destination_is_refused(server):
    client, keydb_dir, _ = server
    real = keydb_dir.parent / "elsewhere"
    real.mkdir()
    keydb_dir.symlink_to(real)
    assert client.post(URL, headers=HEADERS, content=KEYDB).status_code == 422
    assert not (real / "KEYDB.cfg").exists()


def test_symlink_into_makemkv_data_dir_is_written_through(server):
    client, _, private_dir = server
    data_dir = private_dir.parent / "data"
    data_dir.mkdir(parents=True)
    real = data_dir / "_private_data.tar"
    real.write_bytes(b"old")
    private_dir.mkdir(parents=True)
    (private_dir / "_private_data.tar").symlink_to(real)
    tar = _private_data_tar({"hkd_00000200.bin": _hkd()})
    response = client.post(URL, headers=HEADERS, content=tar)
    assert response.status_code == 200, response.text
    assert (private_dir / "_private_data.tar").is_symlink()
    assert real.read_bytes() == tar
    assert key_material.uvrip_environment() == {"UVRIP_HK_CACHE": str(real.resolve())}
    assert client.get("/api/capabilities").json()["private_data_installed"] is True


def test_symlink_outside_the_config_directory_is_refused(server):
    client, _, private_dir = server
    outside = private_dir.parent.parent / "outside"
    outside.mkdir(parents=True)
    real = outside / "_private_data.tar"
    real.write_bytes(b"old")
    private_dir.mkdir(parents=True)
    (private_dir / "_private_data.tar").symlink_to(real)
    tar = _private_data_tar({"hkd_00000200.bin": _hkd()})
    assert client.post(URL, headers=HEADERS, content=tar).status_code == 422
    assert real.read_bytes() == b"old"


def test_keydb_directory_matches_uvrip_default_search_order(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    import sys as real_sys

    monkeypatch.setattr(real_sys, "platform", "linux")
    assert key_material.keydb_directory() == tmp_path / "xdg" / "aacs"
    monkeypatch.setattr(real_sys, "platform", "darwin")
    monkeypatch.setattr(key_material, "_home", lambda: tmp_path / "home")
    assert key_material.keydb_directory() == tmp_path / "home" / ".MakeMKV"
    monkeypatch.setattr(real_sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert key_material.keydb_directory() == tmp_path / "roaming" / "aacs"


@pytest.mark.asyncio
async def test_rip_subprocess_receives_the_uploaded_archive(tmp_path, monkeypatch):
    private_dir = tmp_path / "make-mkv"
    monkeypatch.setattr(key_material, "makemkv_data_directory", lambda: private_dir)
    monkeypatch.delenv("UVRIP_HK_CACHE", raising=False)
    monkeypatch.delenv("OPENRIPPER_HK_CACHE", raising=False)
    tar = _private_data_tar({"hkd_00000200.bin": _hkd()})
    key_material.install(tar)

    seen = tmp_path / "hk-cache-env.txt"
    script = tmp_path / "fake-uvrip.py"
    script.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys
argv = sys.argv[1:]
pathlib.Path({str(seen)!r}).write_text(os.environ.get("UVRIP_HK_CACHE", ""), encoding="utf-8")
if argv[0] == "check-drive-init":
    print(json.dumps({{"v": 1, "type": "scsi_intent", "opcode": 18}}), flush=True)
    print(json.dumps({{
        "v": 1, "type": "result", "model": "BW-16D1HT", "firmware": "3.10",
        "profile": "test", "outcome": "compatible",
    }}), flush=True)
    raise SystemExit(0)
raise SystemExit(2)
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    settings = Settings(
        library_root=tmp_path / "lib",
        movie_root=tmp_path / "lib" / "Movies",
        tv_root=tmp_path / "lib" / "TV",
        database_url=f"sqlite:///{tmp_path / 'openripper.db'}",
        preferences_path=tmp_path / "config" / "openripper.json",
        ripper_backend="uvrip",
        engine_command=str(script),
        native_discovery=False,
        udev_discovery=False,
        compatibility_check=False,
        poll_interval=999,
    )
    backend = UVRIPBackend(str(script), settings)
    await backend.compatibility_info("/dev/sr0")
    assert seen.read_text(encoding="utf-8") == str((private_dir / "_private_data.tar").resolve())
    assert key_material.install(tar)["kind"] == "hk_cache"
