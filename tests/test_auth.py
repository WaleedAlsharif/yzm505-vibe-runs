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
    room = client.post("/rooms", json={"name": "R", "capacity": 4}, headers=login(client, "root")).json()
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


def test_admin(client):
    root, a = login(client, "root"), login(client, "ann")
    assert client.post("/rooms", json={"name": "R", "capacity": 4}, headers=a).status_code == 403
    room = client.post("/rooms", json={"name": "R", "capacity": 4}, headers=root).json()
    rid = room["id"]
    assert client.get(f"/rooms/{rid}", headers=a).status_code == 200
    assert client.patch(f"/rooms/{rid}", json={"capacity": 5}, headers=a).status_code == 403
    assert client.patch(f"/rooms/{rid}", json={"capacity": 5}, headers=root).status_code == 200
    assert client.delete(f"/rooms/{rid}", headers=a).status_code == 403

    assert client.get("/admin/users", headers=a).status_code == 403
    users = client.get("/admin/users", headers=root).json()
    assert {u["username"] for u in users} == {"root", "ann"} and all(set(u) == {"id", "username"} for u in users)

    s = datetime.now(timezone.utc) + timedelta(days=1)
    body = {"room_id": rid, "title": "t", "start": s.isoformat(), "end": (s + timedelta(hours=1)).isoformat()}
    i = client.post("/bookings", json=body, headers=a).json()["id"]
    assert client.get("/bookings?all=true", headers=a).status_code == 403
    assert len(client.get("/bookings?all=true", headers=root).json()) == 1
    assert client.get("/bookings", headers=root).json() == []
    assert client.delete("/bookings/999", headers=root).status_code == 404
    assert client.delete(f"/bookings/{i}", headers=root).status_code == 204
    assert client.delete(f"/rooms/{rid}", headers=root).status_code == 204


def test_search_and_paging(client):
    root, a = login(client, "root"), login(client, "ann")
    r1 = client.post("/rooms", json={"name": "S", "capacity": 2}, headers=root).json()
    r2 = client.post("/rooms", json={"name": "L", "capacity": 10}, headers=root).json()
    assert [r["id"] for r in client.get("/rooms?min_capacity=5", headers=a).json()] == [r2["id"]]
    base = datetime.now(timezone.utc) + timedelta(days=1)
    for i in range(5):
        s = base + timedelta(hours=2 * i)
        room = r1 if i < 3 else r2
        title = "Standup" if i % 2 == 0 else "Review"
        body = {"room_id": room["id"], "title": title, "start": s.isoformat(),
                "end": (s + timedelta(hours=1)).isoformat()}
        assert client.post("/bookings", json=body, headers=a).status_code == 201
    r = client.get("/bookings?limit=2&offset=2", headers=a)
    assert len(r.json()) == 2 and r.headers["X-Total-Count"] == "5"
    assert client.get("/bookings?limit=101", headers=a).status_code == 422
    r = client.get("/bookings?q=STAND", headers=a)
    assert len(r.json()) == 3 and r.headers["X-Total-Count"] == "3"
    r = client.get(f"/bookings?room_id={r2['id']}&q=review", headers=a)
    assert len(r.json()) == 1
    r = client.get("/bookings", params={"from": (base + timedelta(hours=2, minutes=30)).isoformat(),
                                        "to": (base + timedelta(hours=4, minutes=30)).isoformat()}, headers=a)
    assert len(r.json()) == 2
