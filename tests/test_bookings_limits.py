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


def book(c, h, room, start, hours=1):
    return c.post(
        "/bookings",
        json={"room_id": room, "title": "t", "start": start.isoformat(),
              "end": (start + timedelta(hours=hours)).isoformat()},
        headers=h,
    )


def make_room(c, root, name="R1"):
    return c.post("/rooms", json={"name": name, "capacity": 4}, headers=root).json()["id"]


def test_overlap_rules(client):
    root, a, b = login(client, "root"), login(client, "ann"), login(client, "bob")
    room, other = make_room(client, root), make_room(client, root, "R2")
    s = datetime.now(timezone.utc) + timedelta(days=1)
    first = book(client, a, room, s, 2)
    assert first.status_code == 201
    assert book(client, b, room, s + timedelta(hours=1)).status_code == 409
    assert book(client, b, room, s - timedelta(hours=1), 2).status_code == 409
    assert book(client, b, room, s, 2).status_code == 409
    assert book(client, b, other, s, 2).status_code == 201
    assert book(client, b, room, s + timedelta(hours=2)).status_code == 201
    assert book(client, b, room, s - timedelta(hours=1)).status_code == 201
    mine = client.get("/bookings", headers=b).json()
    clash = client.patch(f"/bookings/{mine[-1]['id']}", json={"end": (s + timedelta(hours=1)).isoformat()}, headers=b)
    assert clash.status_code == 409
    own = client.patch(f"/bookings/{first.json()['id']}", json={"title": "x"}, headers=a)
    assert own.status_code == 200


def test_upcoming_limit(client):
    root, a, b = login(client, "root"), login(client, "ann"), login(client, "bob")
    room = make_room(client, root)
    s = datetime.now(timezone.utc) + timedelta(days=1)
    ids = []
    for i in range(5):
        r = book(client, a, room, s + timedelta(hours=2 * i))
        assert r.status_code == 201
        ids.append(r.json()["id"])
    assert book(client, a, room, s + timedelta(hours=20)).status_code == 409
    assert book(client, b, room, s + timedelta(hours=20)).status_code == 201
    assert client.delete(f"/bookings/{ids[0]}", headers=a).status_code == 204
    assert book(client, a, room, s + timedelta(hours=30)).status_code == 201
    r = client.patch(f"/bookings/{ids[1]}", json={"title": "renamed"}, headers=a)
    assert r.status_code == 200


def test_cancel_keeps_history(client):
    root, a = login(client, "root"), login(client, "ann")
    room = make_room(client, root)
    s = datetime.now(timezone.utc) + timedelta(days=1)
    bid = book(client, a, room, s).json()["id"]
    assert client.get(f"/bookings/{bid}", headers=a).json()["status"] == "confirmed"
    assert client.delete(f"/bookings/{bid}", headers=a).status_code == 204
    assert client.get(f"/bookings/{bid}", headers=a).json()["status"] == "cancelled"
    assert client.get("/bookings", headers=a).json() == []
    listed = client.get("/bookings?include_cancelled=true", headers=a).json()
    assert [x["id"] for x in listed] == [bid]
    assert client.patch(f"/bookings/{bid}", json={"title": "x"}, headers=a).status_code == 404
    assert client.delete(f"/bookings/{bid}", headers=a).status_code == 404
    assert book(client, a, room, s).status_code == 201


def test_cannot_cancel_started(client):
    import sqlite3
    root, a = login(client, "root"), login(client, "ann")
    room = make_room(client, root)
    bid = book(client, a, room, datetime.now(timezone.utc) + timedelta(days=1)).json()["id"]
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%f")
    from app.main import db_path
    conn = sqlite3.connect(db_path())
    conn.execute("UPDATE bookings SET start = ? WHERE id = ?", (past, bid))
    conn.commit()
    conn.close()
    assert client.delete(f"/bookings/{bid}", headers=a).status_code == 409
    assert client.get(f"/bookings/{bid}", headers=a).json()["status"] == "confirmed"
