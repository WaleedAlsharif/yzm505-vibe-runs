import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")

from fastapi.testclient import TestClient

from app.main import app

c = TestClient(app)


def test_flow():
    r = c.post("/rooms", json={"name": "A", "capacity": 4})
    assert r.status_code == 201
    rid = r.json()["id"]
    assert c.get("/rooms").json()[0]["name"] == "A"
    assert c.patch(f"/rooms/{rid}", json={"capacity": 6}).json()["capacity"] == 6
    b = {"room_id": rid, "title": "x", "start": "2030-01-01T10:00:00Z", "end": "2030-01-01T11:00:00Z"}
    r = c.post("/bookings", json=b)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    assert c.post("/bookings", json={**b, "start": "2030-01-01T10:30:00Z", "end": "2030-01-01T12:00:00Z"}).status_code == 409
    assert c.post("/bookings", json={**b, "start": "2030-01-01T11:00:00Z", "end": "2030-01-01T12:00:00Z"}).status_code == 201
    assert c.post("/bookings", json={**b, "end": "2030-01-01T09:00:00Z"}).status_code == 422
    assert c.post("/bookings", json={**b, "room_id": 999}).status_code == 404
    assert c.patch(f"/bookings/{bid}", json={"title": "y"}).json()["title"] == "y"
    assert c.patch(f"/bookings/{bid}", json={"end": "2030-01-01T11:30:00Z"}).status_code == 409
    assert c.delete(f"/bookings/{bid}").status_code == 204
    assert c.get(f"/bookings/{bid}").status_code == 404
    assert c.delete(f"/rooms/{rid}").status_code == 204
    assert c.get("/bookings").json() == []
