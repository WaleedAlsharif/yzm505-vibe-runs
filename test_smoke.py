import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["ADMIN_USERNAME"] = "main"

from fastapi.testclient import TestClient

from app.main import app

c = TestClient(app)


def login(name, password="password123"):
    c.post("/auth/register", json={"username": name, "password": password})
    tok = c.post("/auth/login", json={"username": name, "password": password}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


c.headers.update(login("main"))


def test_auth():
    r = c.post("/auth/register", json={"username": "bob", "password": "password123"})
    assert r.status_code == 201 and set(r.json()) == {"id", "username"}
    assert c.post("/auth/register", json={"username": "bob", "password": "other-pass1"}).status_code == 409
    assert c.post("/auth/register", json={"username": "x", "password": "short"}).status_code == 422
    r = c.post("/auth/login", json={"username": "bob", "password": "password123"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer"
    assert c.post("/auth/login", json={"username": "bob", "password": "wrong"}).status_code == 401
    assert c.post("/auth/login", json={"username": "nobody", "password": "password123"}).status_code == 401
    anon = TestClient(app)
    for method, path in [("get", "/rooms"), ("post", "/rooms"), ("get", "/rooms/1"), ("get", "/bookings"),
                         ("post", "/bookings"), ("get", "/bookings/1"), ("delete", "/bookings/1")]:
        assert getattr(anon, method)(path).status_code == 401, path
    bad = {"Authorization": "Bearer garbage"}
    assert anon.get("/rooms", headers=bad).status_code == 401
    tampered = {"Authorization": c.headers["Authorization"][:-2] + "xx"}
    assert anon.get("/bookings", headers=tampered).status_code == 401


def test_isolation():
    rid = c.post("/rooms", json={"name": "Iso", "capacity": 4}).json()["id"]
    alice, eve = login("alice"), login("eve")
    b = {"room_id": rid, "title": "mine", "start": "2033-01-01T10:00:00Z", "end": "2033-01-01T11:00:00Z"}
    bid = c.post("/bookings", json=b, headers=alice).json()["id"]
    assert [x["id"] for x in c.get("/bookings", headers=alice).json()] == [bid]
    assert c.get("/bookings", headers=eve).json() == []
    assert c.get("/rooms", headers=eve).json() == c.get("/rooms", headers=alice).json()
    assert c.get(f"/bookings/{bid}", headers=eve).status_code == 404
    assert c.patch(f"/bookings/{bid}", json={"title": "hacked"}, headers=eve).status_code == 404
    assert c.delete(f"/bookings/{bid}", headers=eve).status_code == 404
    assert c.get(f"/bookings/{bid}", headers=alice).json()["title"] == "mine"
    assert c.delete(f"/bookings/{bid}", headers=alice).status_code == 204
    assert c.delete(f"/rooms/{rid}").status_code == 204


def test_admin():
    user = login("plain")
    assert c.post("/rooms", json={"name": "Adm", "capacity": 4}).status_code == 201
    rid = c.get("/rooms").json()[-1]["id"]
    assert c.post("/rooms", json={"name": "Nope", "capacity": 4}, headers=user).status_code == 403
    assert c.patch(f"/rooms/{rid}", json={"capacity": 5}, headers=user).status_code == 403
    assert c.delete(f"/rooms/{rid}", headers=user).status_code == 403
    assert c.get(f"/rooms/{rid}", headers=user).status_code == 200
    assert c.get("/rooms", headers=user).status_code == 200
    assert c.get("/admin/users", headers=user).status_code == 403
    users = c.get("/admin/users").json()
    assert {"main", "plain"} <= {u["username"] for u in users} and set(users[0]) == {"id", "username"}
    b = {"room_id": rid, "title": "p", "start": "2034-01-01T10:00:00Z", "end": "2034-01-01T11:00:00Z"}
    bid = c.post("/bookings", json=b, headers=user).json()["id"]
    assert c.get("/bookings?all=true", headers=user).status_code == 403
    assert bid in [x["id"] for x in c.get("/bookings?all=true").json()]
    assert bid not in [x["id"] for x in c.get("/bookings").json()]
    assert c.delete(f"/bookings/{bid}").status_code == 204
    assert c.delete(f"/bookings/{bid}").status_code == 404
    assert c.delete(f"/rooms/{rid}").status_code == 204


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
    assert c.get(f"/bookings/{bid}").json()["status"] == "cancelled"
    assert bid not in [x["id"] for x in c.get("/bookings").json()]
    assert bid in [x["id"] for x in c.get("/bookings", params={"include_cancelled": True}).json()]
    assert c.delete(f"/bookings/{bid}").status_code == 404
    assert c.patch(f"/bookings/{bid}", json={"title": "z"}).status_code == 404
    assert c.post("/bookings", json=b).status_code == 201
    assert c.delete(f"/rooms/{rid}").status_code == 204
    assert c.get("/bookings").json() == []


def test_validation():
    assert c.post("/rooms", json={"name": "   ", "capacity": 4}).status_code == 422
    assert c.post("/rooms", json={"name": "x" * 101, "capacity": 4}).status_code == 422
    assert c.post("/rooms", json={"name": "V", "capacity": 0}).status_code == 422
    assert c.post("/rooms", json={"name": "V", "capacity": 501}).status_code == 422
    r = c.post("/rooms", json={"name": "  V  ", "capacity": 5})
    assert r.status_code == 201 and r.json()["name"] == "V"
    rid = r.json()["id"]
    assert c.post("/rooms", json={"name": "V", "capacity": 5}).status_code == 409
    other = c.post("/rooms", json={"name": "W", "capacity": 5}).json()["id"]
    assert c.patch(f"/rooms/{other}", json={"name": "V"}).status_code == 409
    assert c.patch(f"/rooms/{rid}", json={"name": "V"}).status_code == 200
    assert "detail" in c.patch(f"/rooms/{rid}", json={"capacity": 999}).json()
    b = {"room_id": rid, "title": "x", "start": "2031-01-01T10:00:00Z", "end": "2031-01-01T11:00:00Z"}
    assert c.post("/bookings", json={**b, "title": " "}).status_code == 422
    assert c.post("/bookings", json={**b, "title": "t" * 201}).status_code == 422
    assert c.post("/bookings", json={**b, "end": "2031-01-01T18:00:01Z"}).status_code == 422
    assert c.post("/bookings", json={**b, "end": "2031-01-01T18:00:00Z"}).status_code == 201
    past = {**b, "start": "2020-01-01T10:00:00Z", "end": "2020-01-01T11:00:00Z"}
    r = c.post("/bookings", json=past)
    assert r.status_code == 422 and "detail" in r.json()
    bid = c.post("/bookings", json={**b, "start": "2032-01-01T10:00:00Z", "end": "2032-01-01T11:00:00Z"}).json()["id"]
    assert c.patch(f"/bookings/{bid}", json={"end": "2032-01-01T19:00:00Z"}).status_code == 422
    assert c.patch(f"/bookings/{bid}", json={"title": ""}).status_code == 422


def test_upcoming_limit():
    u, other = login("greedy"), login("modest")
    rid = c.post("/rooms", json={"name": "Lim", "capacity": 4}).json()["id"]

    def mk(day, h=10, headers=u):
        return c.post("/bookings", headers=headers, json={
            "room_id": rid, "title": "t",
            "start": f"2036-01-{day:02d}T{h}:00:00Z", "end": f"2036-01-{day:02d}T{h + 1}:00:00Z"})

    ids = [mk(d).json()["id"] for d in range(1, 6)]
    assert mk(6).status_code == 409
    assert mk(1, 10, other).status_code == 409  # room clash, not limit
    assert mk(7, 10, other).status_code == 201
    assert c.delete(f"/bookings/{ids[0]}", headers=u).status_code == 204
    assert mk(6).status_code == 201
    assert c.delete(f"/rooms/{rid}").status_code == 204


def test_buildings():
    user = login("bldg_user")
    assert c.post("/buildings", json={"name": "X"}, headers=user).status_code == 403
    assert c.post("/buildings", json={"name": ""}).status_code == 422
    assert c.post("/buildings", json={"name": "x" * 101}).status_code == 422
    r = c.post("/buildings", json={"name": "North"})
    assert r.status_code == 201
    bid = r.json()["id"]
    assert c.get(f"/buildings/{bid}", headers=user).json() == {"id": bid, "name": "North"}
    assert bid in [b["id"] for b in c.get("/buildings", headers=user).json()]
    assert c.get("/buildings/9999").status_code == 404
    assert c.post("/rooms", json={"name": "BR", "capacity": 4, "building_id": 9999}).status_code == 422
    r = c.post("/rooms", json={"name": "BR", "capacity": 4, "building_id": bid})
    assert r.status_code == 201 and r.json()["building_id"] == bid
    rid = r.json()["id"]
    assert [x["id"] for x in c.get(f"/rooms?building_id={bid}").json()] == [rid]
    assert c.patch(f"/rooms/{rid}", json={"building_id": 9999}).status_code == 422
    b = {"room_id": rid, "title": "t", "start": "2035-01-01T10:00:00Z", "end": "2035-01-01T11:00:00Z"}
    kid = c.post("/bookings", json=b).json()["id"]
    assert c.delete(f"/buildings/{bid}", headers=user).status_code == 403
    assert c.delete(f"/buildings/{bid}").status_code == 409
    assert c.delete(f"/buildings/{bid}?force=true").status_code == 204
    assert c.get(f"/buildings/{bid}").status_code == 404
    assert c.get(f"/rooms/{rid}").status_code == 404
    assert kid not in [x["id"] for x in c.get("/bookings").json()]
    assert c.delete(f"/buildings/{bid}").status_code == 404
    empty = c.post("/buildings", json={"name": "Empty"}).json()["id"]
    assert c.delete(f"/buildings/{empty}").status_code == 204


def test_attendees():
    owner, guest, guest2, stranger = login("own"), login("guest"), login("guest2"), login("stranger")
    rid = c.post("/rooms", json={"name": "Att", "capacity": 3}).json()["id"]
    b = {"room_id": rid, "title": "t", "start": "2037-01-01T10:00:00Z", "end": "2037-01-01T11:00:00Z"}
    bid = c.post("/bookings", json=b, headers=owner).json()["id"]
    url = f"/bookings/{bid}/attendees"
    assert c.post(url, json={"username": "guest"}, headers=guest).status_code == 404
    assert c.post(url, json={"username": "guest"}, headers=stranger).status_code == 404
    assert c.post(url, json={"username": "nobody"}, headers=owner).status_code == 404
    assert c.post("/bookings/9999/attendees", json={"username": "guest"}, headers=owner).status_code == 404
    assert c.get(f"/bookings/{bid}", headers=guest).status_code == 404
    r = c.post(url, json={"username": "guest"}, headers=owner)
    assert r.status_code == 201 and r.json()["attendees"] == ["guest"]
    assert c.post(url, json={"username": "guest"}, headers=owner).status_code == 409
    assert c.post(url, json={"username": "own"}, headers=owner).status_code == 409
    assert c.get(f"/bookings/{bid}", headers=guest).status_code == 200
    assert c.get(f"/bookings/{bid}", headers=stranger).status_code == 404
    assert c.patch(f"/bookings/{bid}", json={"title": "x"}, headers=guest).status_code == 403
    assert c.delete(f"/bookings/{bid}", headers=guest).status_code == 403
    assert [x["id"] for x in c.get("/bookings?attending=true", headers=guest).json()] == [bid]
    assert c.get("/bookings?attending=true", headers=owner).json() == []
    assert c.post(url, json={"username": "guest2"}, headers=owner).status_code == 201
    assert c.post(url, json={"username": "stranger"}, headers=owner).status_code == 409  # capacity 3
    assert c.delete(f"/bookings/{bid}", headers=owner).status_code == 204
    assert c.post(url, json={"username": "stranger"}, headers=owner).status_code == 409
    assert c.get(f"/bookings/{bid}", headers=guest).json()["status"] == "cancelled"
    assert c.delete(f"/rooms/{rid}").status_code == 204


def test_export_and_stats():
    import csv as _csv
    import io as _io
    u, other = login("exporter"), login("exporter2")
    assert TestClient(app).get("/bookings/export.csv").status_code == 401
    r = c.get("/bookings/export.csv", headers=u)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.text.strip() == "id,room,title,start,end,status"
    assert c.get("/stats", headers=u).json() == {"total": 0, "upcoming": 0, "cancelled": 0, "hours_booked": 0}
    rid = c.post("/rooms", json={"name": "Exp, \"Room\"", "capacity": 4}).json()["id"]

    def mk(day, h0, h1, title="t", headers=u):
        return c.post("/bookings", headers=headers, json={
            "room_id": rid, "title": title,
            "start": f"2038-02-{day:02d}T{h0}:00:00Z", "end": f"2038-02-{day:02d}T{h1}:30:00Z"}).json()["id"]

    a = mk(1, 10, 11, 'hello, "world"')
    b = mk(2, 10, 11, "=SUM(A1)")
    mk(4, 10, 11, headers=other)
    assert c.delete(f"/bookings/{b}", headers=u).status_code == 204
    r = c.get("/bookings/export.csv", headers=u)
    rows = list(_csv.DictReader(_io.StringIO(r.text)))
    assert [x["id"] for x in rows] == [str(a), str(b)]
    assert rows[0]["room"] == 'Exp, "Room"' and rows[0]["title"] == 'hello, "world"'
    assert rows[0]["start"] == "2038-02-01T10:00:00Z" and rows[0]["status"] == "confirmed"
    assert rows[1]["status"] == "cancelled" and rows[1]["title"] == "'=SUM(A1)"
    assert c.get("/stats", headers=u).json() == {"total": 1, "upcoming": 1, "cancelled": 1, "hours_booked": 1.5}
    assert c.delete(f"/rooms/{rid}").status_code == 204
