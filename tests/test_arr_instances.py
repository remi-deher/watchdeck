from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.database import get_db_async as get_db
from app.dependencies import require_admin, require_auth
from app.main import app
from app.models import ArrInstance


def _client_with_db(db):
    app.dependency_overrides[require_auth] = lambda: None
    app.dependency_overrides[require_admin] = lambda: None
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app, raise_server_exceptions=False)
    return client


def _cleanup():
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(require_admin, None)
    app.dependency_overrides.pop(get_db, None)


def test_list_arr_instances(async_db):
    inst = ArrInstance(id=1, name="Sonarr 1", arr_type="sonarr", url="http://sonarr1", api_key="key")
    async_db.add(inst)
    async_db.commit()
    client = _client_with_db(async_db)
    try:
        resp = client.get("/api/arr-instances")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["name"] == "Sonarr 1"
        # La clé API ne part jamais vers le navigateur : seulement le fait qu'elle existe.
        assert "api_key" not in data[0]
        assert data[0]["has_api_key"] is True
    finally:
        _cleanup()


def test_create_arr_instance(async_db):
    client = _client_with_db(async_db)
    try:
        resp = client.post(
            "/api/arr-instances",
            json={
                "name": "Sonarr 4K",
                "arr_type": "sonarr",
                "url": "http://sonarr4k",
                "api_key": "apikey",
                "is_default": True,
            },
        )
        assert resp.status_code == 200
        created = async_db.query(ArrInstance).filter(ArrInstance.name == "Sonarr 4K").one()
        assert created.is_default is True
        assert "api_key" not in resp.json()

        # Modifier sans retaper la clé garde celle en base.
        resp_update = client.put(
            f"/api/arr-instances/{created.id}",
            json={"name": "Sonarr UHD", "arr_type": "sonarr", "url": "http://sonarr4k", "api_key": ""},
        )
        assert resp_update.status_code == 200
        async_db.expire_all()
        kept = async_db.query(ArrInstance).filter(ArrInstance.id == created.id).one()
        assert (kept.name, kept.api_key) == ("Sonarr UHD", "apikey")

        # Créer une instance sans clé est refusé.
        missing = client.post("/api/arr-instances", json={"name": "X", "arr_type": "radarr", "url": "http://x"})
        assert missing.status_code == 422
    finally:
        _cleanup()


def test_delete_arr_instance(async_db):
    inst = ArrInstance(id=1, name="Sonarr 1", arr_type="sonarr", url="http://sonarr1", api_key="key")
    async_db.add(inst)
    async_db.commit()
    client = _client_with_db(async_db)
    try:
        resp = client.delete("/api/arr-instances/1")
        assert resp.status_code == 200
        assert resp.json() == {"status": "deleted"}
        assert async_db.query(ArrInstance).filter(ArrInstance.id == 1).first() is None
    finally:
        _cleanup()


def test_missing_arr_instance_uses_domain_not_found_handler(async_db):
    client = _client_with_db(async_db)
    try:
        response = client.delete("/api/arr-instances/999")
        assert response.status_code == 404
        assert response.json() == {"detail": "Instance introuvable"}
    finally:
        _cleanup()


@pytest.mark.asyncio
async def test_test_arr_instance_connectivity(async_db):
    client = _client_with_db(async_db)
    try:
        with patch(
            "app.services.sonarr.check_connection", new=AsyncMock(return_value=(True, "Connecté"))
        ) as mock_check:
            resp = client.post(
                "/api/test/arr-instance", json={"arr_type": "sonarr", "url": "http://sonarr", "api_key": "key"}
            )
            assert resp.status_code == 200
            assert resp.json() == {"success": True, "message": "Connecté"}
            mock_check.assert_called_once_with("http://sonarr", "key")
    finally:
        _cleanup()


def test_follower_instance_rules(async_db):
    radarr = ArrInstance(name="Radarr local", arr_type="radarr", url="http://r1", api_key="k", is_default=True)
    sonarr_leader = ArrInstance(name="Sonarr local", arr_type="sonarr", url="http://s1", api_key="k")
    async_db.add_all([radarr, sonarr_leader])
    async_db.commit()
    r_id, s_id = radarr.id, sonarr_leader.id
    client = _client_with_db(async_db)
    body = {"name": "Radarr seedbox", "arr_type": "radarr", "url": "http://r2", "api_key": "k", "enabled": False}
    try:
        # Une suiveuse n'est jamais l'instance par defaut, et ne surveille rien en Radarr.
        created = client.post(
            "/api/arr-instances", json={**body, "leader_id": r_id, "is_default": True, "follower_monitor": True}
        )
        assert created.status_code == 200
        data = created.json()
        assert (data["leader_id"], data["is_default"], data["follower_monitor"]) == (r_id, False, False)
        follower_id = data["id"]

        # Mandataire d'un autre type, soi-meme, ou mandataire qui suit deja : refuses.
        assert client.post("/api/arr-instances", json={**body, "leader_id": s_id}).status_code == 422
        assert (
            client.put(f"/api/arr-instances/{follower_id}", json={**body, "leader_id": follower_id}).status_code == 422
        )
        assert client.post("/api/arr-instances", json={**body, "leader_id": follower_id}).status_code == 422
        # Un mandataire suivi ne peut pas devenir suiveur.
        leader_body = {"name": "Radarr local", "arr_type": "radarr", "url": "http://r1", "api_key": ""}
        assert (
            client.put(f"/api/arr-instances/{r_id}", json={**leader_body, "leader_id": follower_id}).status_code == 422
        )
        assert client.put(f"/api/arr-instances/{r_id}", json={**leader_body, "arr_type": "sonarr"}).status_code == 422

        # Suiveuse Sonarr : la surveillance des episodes reste un choix.
        sonarr = client.post(
            "/api/arr-instances",
            json={
                "name": "Sonarr seedbox",
                "arr_type": "sonarr",
                "url": "http://s2",
                "api_key": "k",
                "enabled": False,
                "leader_id": s_id,
                "follower_monitor": True,
            },
        )
        assert sonarr.status_code == 200 and sonarr.json()["follower_monitor"] is True

        # Supprimer le mandataire rend ses suiveuses independantes.
        assert client.delete(f"/api/arr-instances/{r_id}").status_code == 200
        async_db.expire_all()
        assert async_db.query(ArrInstance).filter_by(id=follower_id).one().leader_id is None
    finally:
        _cleanup()
