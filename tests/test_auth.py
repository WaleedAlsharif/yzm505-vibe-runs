from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    return TestClient(app)


def login(c, name):
    c.post("/auth/register", json={"username": name, "password": "password123"})
    t = c.post("/auth/login", json={"username": name, "password": "password123"}).json()["access_token"]
    return {"Authorization": f"Bearer {t}"}


def test_register_login(client):
    r = client.post("/auth/register", json={"username": "ann", "password": "password123"})
    assert r.status_code == 201 and r.json()["username"] == "ann" and "id" in r.json()
    assert client.post("/auth/register", json={"username": "ann", "password": "password123"}).status_code == 409
    r = client.post("/auth/login", json={"username": "ann", "password": "password123"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer"
    assert client.post("/auth/login", json={"username": "ann", "password": "nope"}).status_code == 401
    assert client.post("/auth/login", json={"username": "x", "password": "nope"}).status_code == 401


def test_requires_token(client):
    for path in ("/rooms", "/bookings", "/rooms/1", "/bookings/1"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer bad"}).status_code == 401
    assert client.post("/rooms", json={}).status_code == 401


def test_bookings_isolated(client):
    a, b = login(client, "ann"), login(client, "bob")
    room = client.post("/rooms", json={"name": "R", "capacity": 4}, headers=a).json()
    assert client.get("/rooms", headers=b).json() == [room]
    s = datetime.now(timezone.utc) + timedelta(days=1)
    body = {"room_id": room["id"], "title": "t", "start": s.isoformat(), "end": (s + timedelta(hours=1)).isoformat()}
    bk = client.post("/bookings", json=body, headers=a)
    assert bk.status_code == 201
    i = bk.json()["id"]
    assert len(client.get("/bookings", headers=a).json()) == 1
    assert client.get("/bookings", headers=b).json() == []
    assert client.get(f"/bookings/{i}", headers=b).status_code == 404
    assert client.patch(f"/bookings/{i}", json={"title": "x"}, headers=b).status_code == 404
    assert client.delete(f"/bookings/{i}", headers=b).status_code == 404
    assert client.delete(f"/bookings/{i}", headers=a).status_code == 204
