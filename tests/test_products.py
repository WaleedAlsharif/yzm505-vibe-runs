import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path/'t.db'}")
    from app.main import app
    c = TestClient(app)
    c.headers.update(auth(c, "alice"))
    return c


def auth(client, username):
    client.post("/auth/register", json={"username": username, "password": "pw"})
    r = client.post("/auth/login", json={"username": username, "password": "pw"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_crud(client):
    r = client.post("/products", json={"name": "Mug", "price": 9.5, "stock": 3})
    assert r.status_code == 201
    p = r.json()
    assert p["id"] and p["description"] is None and p["created_at"]
    assert client.get("/products").json() == [p]
    assert client.get(f"/products/{p['id']}").json() == p
    r = client.patch(f"/products/{p['id']}", json={"price": 12, "description": "Blue"})
    assert r.status_code == 200
    assert r.json()["price"] == 12 and r.json()["description"] == "Blue" and r.json()["name"] == "Mug"
    assert client.delete(f"/products/{p['id']}").status_code == 204
    assert client.get(f"/products/{p['id']}").status_code == 404


def test_search_filter_sort_page(client):
    bob = auth(client, "bob")
    mk = lambda n, p, s, d=None, h=None: client.post(
        "/products", json={"name": n, "price": p, "stock": s, "description": d}, headers=h
    ).json()
    a = mk("Blue Mug", 10, 5, "Ceramic")
    b = mk("Red Cup", 20, 0, "a BLUE thing")
    c = mk("Plate", 5, 2, None, bob)
    ids = lambda r: [p["id"] for p in r.json()]

    r = client.get("/products")
    assert ids(r) == [c["id"], b["id"], a["id"]] and r.headers["X-Total-Count"] == "3"
    assert ids(client.get("/products", params={"q": "blue"})) == [b["id"], a["id"]]
    assert ids(client.get("/products", params={"min_price": 10, "max_price": 20, "sort": "price_asc"})) == [a["id"], b["id"]]
    assert ids(client.get("/products", params={"in_stock": "true"})) == [c["id"], a["id"]]
    assert ids(client.get("/products", params={"seller_id": c["seller_id"]})) == [c["id"]]
    assert ids(client.get("/products", params={"sort": "price_desc"})) == [b["id"], a["id"], c["id"]]
    r = client.get("/products", params={"limit": 1, "offset": 1})
    assert ids(r) == [b["id"]] and r.headers["X-Total-Count"] == "3"
    r = client.get("/products", params={"q": "blue", "in_stock": "true"})
    assert ids(r) == [a["id"]] and r.headers["X-Total-Count"] == "1"
    for bad in ({"sort": "x"}, {"limit": 101}, {"limit": 0}, {"offset": -1}):
        assert client.get("/products", params=bad).status_code == 422


def test_404s(client):
    assert client.get("/products/99").status_code == 404
    assert client.patch("/products/99", json={"name": "x"}).status_code == 404
    assert client.delete("/products/99").status_code == 404


def test_validation(client):
    assert client.post("/products", json={"name": "", "price": 1, "stock": 1}).status_code == 422
    assert client.post("/products", json={"name": "a", "price": -1, "stock": 1}).status_code == 422
    p = client.post("/products", json={"name": "a", "price": 1, "stock": 1}).json()
    assert client.patch(f"/products/{p['id']}", json={"name": None}).status_code == 422


BAD = [
    {"name": "   "},
    {"name": "x" * 121},
    {"price": 0},
    {"price": 100000.01},
    {"price": 1.999},
    {"stock": -1},
    {"stock": 1.5},
    {"stock": "3"},
    {"price": "5"},
    {"price": True},
]


@pytest.mark.parametrize("bad", BAD)
def test_invalid_values(client, bad):
    r = client.post("/products", json={"name": "a", "price": 1, "stock": 1, **bad})
    assert r.status_code == 422 and "detail" in r.json()
    p = client.post("/products", json={"name": "a", "price": 1, "stock": 1}).json()
    r = client.patch(f"/products/{p['id']}", json=bad)
    assert r.status_code == 422 and "detail" in r.json()


def test_valid_edges(client):
    r = client.post("/products", json={"name": "  " + "x" * 120 + "  ", "price": 100000, "stock": 0})
    assert r.status_code == 201 and r.json()["name"] == "x" * 120
    assert client.post("/products", json={"name": "a", "price": 0.01}).status_code == 201


def test_register_and_login(client):
    r = client.post("/auth/register", json={"username": "bob", "password": "pw"})
    assert r.status_code == 201 and set(r.json()) == {"id", "username"} and r.json()["username"] == "bob"
    assert client.post("/auth/register", json={"username": "bob", "password": "x"}).status_code == 409
    r = client.post("/auth/login", json={"username": "bob", "password": "pw"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer" and r.json()["access_token"]
    assert client.post("/auth/login", json={"username": "bob", "password": "no"}).status_code == 401
    assert client.post("/auth/login", json={"username": "nobody", "password": "pw"}).status_code == 401
    assert client.post("/auth/register", json={"username": "x"}).status_code == 422


def test_anonymous_reads_but_cannot_write(client):
    p = client.post("/products", json={"name": "Mug", "price": 1}).json()
    anon = TestClient(client.app)
    assert anon.get("/products").status_code == 200
    assert anon.get(f"/products/{p['id']}").status_code == 200
    assert anon.post("/products", json={"name": "a", "price": 1}).status_code == 401
    assert anon.patch(f"/products/{p['id']}", json={"name": "b"}).status_code == 401
    assert anon.delete(f"/products/{p['id']}").status_code == 401
    bad = {"Authorization": "Bearer garbage"}
    assert anon.post("/products", json={"name": "a", "price": 1}, headers=bad).status_code == 401
    assert anon.delete(f"/products/{p['id']}", headers=bad).status_code == 401


def test_only_seller_can_modify(client):
    p = client.post("/products", json={"name": "Mug", "price": 1}).json()
    assert p["seller_id"] is not None
    bob = auth(client, "bob")
    assert client.patch(f"/products/{p['id']}", json={"name": "x"}, headers=bob).status_code == 403
    assert client.delete(f"/products/{p['id']}", headers=bob).status_code == 403
    assert client.get(f"/products/{p['id']}").json()["name"] == "Mug"
    q = client.post("/products", json={"name": "Cup", "price": 1}, headers=bob).json()
    assert q["seller_id"] != p["seller_id"]
    assert client.patch(f"/products/{q['id']}", json={"name": "y"}, headers=bob).status_code == 200
    assert client.delete(f"/products/{q['id']}", headers=bob).status_code == 204


def test_admin(client, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    p = client.post("/products", json={"name": "Mug", "price": 1}).json()
    assert client.get("/admin/users").status_code == 403
    root = auth(client, "root")
    r = client.get("/admin/users", headers=root)
    assert r.status_code == 200
    assert r.json() == [{"id": 1, "username": "alice"}, {"id": 2, "username": "root"}]
    assert TestClient(client.app).get("/admin/users").status_code == 401
    assert client.patch(f"/products/{p['id']}", json={"name": "x"}, headers=root).status_code == 200
    assert client.delete(f"/products/{p['id']}", headers=root).status_code == 204


def test_no_admin_when_env_unset(client, monkeypatch):
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    h = auth(client, "root")
    assert client.get("/admin/users", headers=h).status_code == 403
