from fastapi.testclient import TestClient

from openripper.api import create_app
from openripper.config import Settings


def test_missing_uvrip_explains_drive_status_and_disables_engine_availability(tmp_path):
    settings = Settings(
        library_root=tmp_path,
        movie_root=tmp_path / "movies",
        tv_root=tmp_path / "tv",
        preferences_path=tmp_path / "prefs.json",
        database_url=f"sqlite:///{tmp_path / 'app.db'}",
        engine_command=str(tmp_path / "missing-uvrip"),
        native_discovery=False,
        udev_discovery=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.database.upsert_drive(
            {
                "id": "missing",
                "disc_index": 0,
                "name": "Test optical drive",
                "device": "/dev/sr0",
                "disc_name": "",
                "state": "empty",
            }
        )
        capabilities = client.get("/api/capabilities").json()
        assert capabilities["engine_available"] is False
        assert capabilities["drive_init_supported"] is False
        assert capabilities["verify_mkv_supported"] is False
        result = client.post("/api/drives/missing/compatibility")
        assert result.status_code == 200
        assert result.json()["uhd_status"] == "unknown"
        assert "missing-uvrip" in result.json()["firmware_message"]
