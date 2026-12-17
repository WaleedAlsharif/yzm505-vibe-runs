from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    return TestClient(app)


def login(c, name):
    c.post("/auth/register", json={"username": name, "password": "password123"})
    t = c.post("/auth/login", json={"username": name, "password": "password123"}).json()["access_token"]
    return {"Authorization": f"Bearer {t}"}


def test_building_crud_and_permissions(client):
    root, a = login(client, "root"), login(client, "ann")
    assert client.post("/buildings", json={"name": "A"}).status_code == 401
    assert client.post("/buildings", json={"name": "A"}, headers=a).status_code == 403
    for bad in ("", "   ", "x" * 101):
        assert client.post("/buildings", json={"name": bad}, headers=root).status_code == 422
    r = client.post("/buildings", json={"name": " North "}, headers=root)
    assert r.status_code == 201 and r.json()["name"] == "North"
    bid = r.json()["id"]
    assert client.get("/buildings", headers=a).json() == [r.json()]
    assert client.get(f"/buildings/{bid}", headers=a).json() == r.json()
    assert client.get("/buildings/999", headers=a).status_code == 404
    assert client.delete(f"/buildings/{bid}", headers=a).status_code == 403
    assert client.delete(f"/buildings/{bid}", headers=root).status_code == 204
    assert client.delete(f"/buildings/{bid}", headers=root).status_code == 404


def test_rooms_in_buildings(client):
    root, a = login(client, "root"), login(client, "ann")
    b1 = client.post("/buildings", json={"name": "A"}, headers=root).json()["id"]
    b2 = client.post("/buildings", json={"name": "B"}, headers=root).json()["id"]
    assert client.post("/rooms", json={"name": "R", "capacity": 4, "building_id": 999}, headers=root).status_code == 422
    r1 = client.post("/rooms", json={"name": "R1", "capacity": 4, "building_id": b1}, headers=root).json()
    r2 = client.post("/rooms", json={"name": "R2", "capacity": 8, "building_id": b2}, headers=root).json()
    r3 = client.post("/rooms", json={"name": "R3", "capacity": 8}, headers=root).json()
    assert r1["building_id"] == b1 and r3["building_id"] is None
    assert [r["id"] for r in client.get(f"/rooms?building_id={b1}", headers=a).json()] == [r1["id"]]
    assert [r["id"] for r in client.get(f"/rooms?building_id={b2}&min_capacity=9", headers=a).json()] == []
    assert len(client.get("/rooms", headers=a).json()) == 3
    assert client.patch(f"/rooms/{r3['id']}", json={"building_id": 999}, headers=root).status_code == 422
    assert client.patch(f"/rooms/{r3['id']}", json={"building_id": b1}, headers=root).json()["building_id"] == b1
    assert client.patch(f"/rooms/{r3['id']}", json={"building_id": None}, headers=root).json()["building_id"] is None
    assert client.patch(f"/rooms/{r3['id']}", json={"name": None}, headers=root).status_code == 422


def test_delete_building_with_rooms(client):
    root, a = login(client, "root"), login(client, "ann")
    b = client.post("/buildings", json={"name": "A"}, headers=root).json()["id"]
    room = client.post("/rooms", json={"name": "R1", "capacity": 4, "building_id": b}, headers=root).json()
    other = client.post("/rooms", json={"name": "R2", "capacity": 4}, headers=root).json()
    s = datetime.now(timezone.utc) + timedelta(days=1)
    for rid in (room["id"], other["id"]):
        body = {"room_id": rid, "title": "t", "start": s.isoformat(), "end": (s + timedelta(hours=1)).isoformat()}
        assert client.post("/bookings", json=body, headers=a).status_code == 201
    assert client.delete(f"/buildings/{b}", headers=root).status_code == 409
    assert client.delete(f"/buildings/{b}?force=true", headers=a).status_code == 403
    assert client.get(f"/rooms/{room['id']}", headers=a).status_code == 200
    assert client.delete(f"/buildings/{b}?force=true", headers=root).status_code == 204
    assert client.get(f"/buildings/{b}", headers=a).status_code == 404
    assert client.get(f"/rooms/{room['id']}", headers=a).status_code == 404
    assert client.get(f"/rooms/{other['id']}", headers=a).status_code == 200
    bookings = client.get("/bookings", headers=a).json()
    assert [bk["room_id"] for bk in bookings] == [other["id"]]
