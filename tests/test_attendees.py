from datetime import datetime, timedelta, timezone

from test_bookings_limits import book, client, login  # noqa: F401


def setup(client, capacity=3):
    root, a, b, c = (login(client, n) for n in ("root", "ann", "bob", "cat"))
    room = client.post("/rooms", json={"name": "Cap", "capacity": capacity}, headers=root).json()["id"]
    s = datetime.now(timezone.utc) + timedelta(days=1)
    bid = book(client, a, room, s).json()["id"]
    return a, b, c, bid


def test_add_and_view(client):
    a, b, c, bid = setup(client)
    url = f"/bookings/{bid}/attendees"
    assert client.post(url, json={"username": "bob"}, headers=b).status_code == 404
    assert client.post(url, json={"username": "bob"}, headers=c).status_code == 404
    assert client.post(url, json={"username": "nobody"}, headers=a).status_code == 404
    assert client.post(url, json={"username": "bob"}, headers=a).status_code == 201
    assert client.get(f"/bookings/{bid}", headers=b).status_code == 200
    assert client.get(f"/bookings/{bid}", headers=c).status_code == 404
    assert [x["id"] for x in client.get("/bookings?attending=true", headers=b).json()] == [bid]
    assert client.get("/bookings?attending=true", headers=a).json() == []
    assert client.get("/bookings", headers=b).json() == []


def test_attendee_cannot_modify(client):
    a, b, c, bid = setup(client)
    client.post(f"/bookings/{bid}/attendees", json={"username": "bob"}, headers=a)
    assert client.patch(f"/bookings/{bid}", json={"title": "x"}, headers=b).status_code == 403
    assert client.delete(f"/bookings/{bid}", headers=b).status_code == 403
    assert client.patch(f"/bookings/{bid}", json={"title": "x"}, headers=c).status_code == 404
    assert client.delete(f"/bookings/{bid}", headers=a).status_code == 204
    assert client.post(f"/bookings/{bid}/attendees", json={"username": "cat"}, headers=a).status_code == 409
    assert client.get(f"/bookings/{bid}", headers=b).json()["status"] == "cancelled"


def test_capacity(client):
    a, b, c, bid = setup(client, capacity=2)
    url = f"/bookings/{bid}/attendees"
    assert client.post(url, json={"username": "bob"}, headers=a).status_code == 201
    assert client.post(url, json={"username": "cat"}, headers=a).status_code == 409
