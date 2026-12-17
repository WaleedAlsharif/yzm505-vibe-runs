import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def _auth(username):
    client.post("/auth/register", json={"username": username, "password": "pw"})
    tok = client.post("/auth/login", json={"username": username, "password": "pw"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


H = _auth("seller")


def test_crud():
    r = client.post("/products", json={"name": "Pen", "price": 1.5, "stock": 3}, headers=H)
    assert r.status_code == 201
    p = r.json()
    assert p["description"] is None and p["created_at"]
    pid = p["id"]

    assert any(x["id"] == pid for x in client.get("/products").json())
    assert client.get(f"/products/{pid}").json()["name"] == "Pen"

    r = client.patch(f"/products/{pid}", json={"stock": 10, "description": "blue"}, headers=H)
    assert r.status_code == 200
    assert r.json()["stock"] == 10 and r.json()["description"] == "blue"
    assert r.json()["name"] == "Pen"

    assert client.delete(f"/products/{pid}", headers=H).status_code == 204
    assert client.get(f"/products/{pid}").status_code == 404
    assert client.patch(f"/products/{pid}", json={"stock": 1}, headers=H).status_code == 404
    assert client.delete(f"/products/{pid}", headers=H).status_code == 404


def test_validation():
    assert client.post("/products", json={"name": "x", "price": -1, "stock": 1}, headers=H).status_code == 422
    assert client.post("/products", json={"price": 1, "stock": 1}, headers=H).status_code == 422
    pid = client.post("/products", json={"name": "a", "price": 1, "stock": 1}, headers=H).json()["id"]
    assert client.patch(f"/products/{pid}", json={"name": None}, headers=H).status_code == 422


def _bad(body):
    r = client.post("/products", json=body, headers=H)
    assert r.status_code == 422 and "detail" in r.json(), body


def test_sensible_values():
    ok = {"name": "x", "price": 1, "stock": 0}
    for patch in [
        {"name": "   "}, {"name": "a" * 121}, {"price": 0}, {"price": 100000.01},
        {"price": 1.005}, {"price": "abc"}, {"price": True}, {"stock": -1},
        {"stock": 1.5}, {"stock": "3"}, {"stock": True},
    ]:
        _bad({**ok, **patch})
    r = client.post("/products", json={"name": "  Pen  ", "price": 100000, "stock": 0}, headers=H)
    assert r.status_code == 201 and r.json()["name"] == "Pen"
    r = client.post("/products", json={"name": "a" * 120, "price": 0.01, "stock": 2}, headers=H)
    assert r.status_code == 201
    pid = r.json()["id"]
    for patch in [{"name": " "}, {"price": 0}, {"price": 1.234}, {"stock": -5}, {"stock": 2.5}, {"price": None}]:
        r = client.patch(f"/products/{pid}", json=patch, headers=H)
        assert r.status_code == 422 and "detail" in r.json(), patch
    r = client.patch(f"/products/{pid}", json={"name": " New ", "price": 9.99}, headers=H)
    assert r.status_code == 200 and r.json()["name"] == "New"


def test_auth_flow():
    r = client.post("/auth/register", json={"username": "alice", "password": "pw"})
    assert r.status_code == 201 and set(r.json()) == {"id", "username"}
    assert client.post("/auth/register", json={"username": "alice", "password": "x"}).status_code == 409
    assert client.post("/auth/register", json={"username": "", "password": "x"}).status_code == 422
    r = client.post("/auth/login", json={"username": "alice", "password": "pw"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer" and r.json()["access_token"]
    assert client.post("/auth/login", json={"username": "alice", "password": "bad"}).status_code == 401
    assert client.post("/auth/login", json={"username": "nobody", "password": "pw"}).status_code == 401


def test_ownership():
    a, b = _auth("own_a"), _auth("own_b")
    body = {"name": "Mug", "price": 5, "stock": 1}
    assert client.post("/products", json=body).status_code == 401
    assert client.post("/products", json=body, headers={"Authorization": "Bearer junk"}).status_code == 401
    p = client.post("/products", json=body, headers=a).json()
    pid = p["id"]
    assert isinstance(p["seller_id"], int)
    assert client.get(f"/products/{pid}").json()["seller_id"] == p["seller_id"]
    assert client.patch(f"/products/{pid}", json={"stock": 2}).status_code == 401
    assert client.delete(f"/products/{pid}").status_code == 401
    assert client.patch(f"/products/{pid}", json={"stock": 2}, headers=b).status_code == 403
    assert client.delete(f"/products/{pid}", headers=b).status_code == 403
    assert client.patch(f"/products/{pid}", json={"stock": 2}, headers=a).status_code == 200
    assert client.delete(f"/products/{pid}", headers=a).status_code == 204


def test_admin(monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    boss, seller, other = _auth("boss"), _auth("adm_seller"), _auth("adm_other")
    body = {"name": "Cup", "price": 2, "stock": 1}
    pid = client.post("/products", json=body, headers=seller).json()["id"]

    assert client.get("/admin/users").status_code == 401
    assert client.get("/admin/users", headers=seller).status_code == 403
    r = client.get("/admin/users", headers=boss)
    assert r.status_code == 200
    assert all(set(u) == {"id", "username"} for u in r.json())
    assert {"boss", "adm_seller"} <= {u["username"] for u in r.json()}

    assert client.patch(f"/products/{pid}", json={"stock": 9}, headers=other).status_code == 403
    assert client.patch(f"/products/{pid}", json={"stock": 9}, headers=boss).json()["stock"] == 9
    assert client.delete(f"/products/{pid}", headers=boss).status_code == 204

    monkeypatch.delenv("ADMIN_USERNAME")
    assert client.get("/admin/users", headers=boss).status_code == 403
    monkeypatch.setenv("ADMIN_USERNAME", "")
    assert client.get("/admin/users", headers=boss).status_code == 403


def test_search_filter_sort_paging():
    h2 = _auth("seller2")
    mk = lambda n, d, p, s, h: client.post(
        "/products", json={"name": n, "description": d, "price": p, "stock": s}, headers=h
    ).json()
    a = mk("Zeta Lamp", "Bright DESK light", 30.0, 0, H)
    b = mk("Alpha Mug", None, 10.0, 5, H)
    c = mk("100%_Cotton", "shirt", 20.0, 2, h2)
    ids = {a["id"], b["id"], c["id"]}

    def ls(**kw):
        r = client.get("/products", params=kw)
        assert r.status_code == 200
        return r, [p["id"] for p in r.json() if p["id"] in ids]

    assert ls(q="desk")[1] == [a["id"]]
    assert ls(q="ALPHA")[1] == [b["id"]]
    assert ls(q="%")[1] == [c["id"]]
    assert ls(q="_")[1] == [c["id"]]
    assert ls(min_price=20, max_price=30, sort="price_asc")[1] == [c["id"], a["id"]]
    assert ls(in_stock="true", sort="price_desc")[1] == [c["id"], b["id"]]
    assert ls(seller_id=c["seller_id"])[1] == [c["id"]]
    assert ls(sort="newest")[1] == [c["id"], b["id"], a["id"]]
    r = client.get("/products", params={"q": "e", "limit": 1, "offset": 1, "sort": "price_asc"})
    assert len(r.json()) == 1 and int(r.headers["X-Total-Count"]) >= 3
    assert client.get("/products", params={"sort": "x"}).status_code == 422
    assert client.get("/products", params={"limit": 101}).status_code == 422
    assert client.get("/products", params={"limit": 0}).status_code == 422
    assert client.get("/products", params={"offset": -1}).status_code == 422
