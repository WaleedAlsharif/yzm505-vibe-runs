import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    from app.main import app

    c = TestClient(app)
    c.headers.update(login(c, "alice"))
    return c


def login(c, name, password="secret"):
    c.post("/auth/register", json={"username": name, "password": password})
    token = c.post("/auth/login", json={"username": name, "password": password}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_crud_flow(client):
    r = client.post("/products", json={"name": "Mug", "price": 9.5, "stock": 3})
    assert r.status_code == 201
    p = r.json()
    assert p["description"] is None and p["created_at"]

    assert client.get("/products").json() == [p]
    assert client.get(f"/products/{p['id']}").json() == p

    r = client.patch(f"/products/{p['id']}", json={"stock": 5, "description": "blue"})
    assert r.status_code == 200
    assert r.json()["stock"] == 5 and r.json()["description"] == "blue"
    assert r.json()["name"] == "Mug"

    assert client.delete(f"/products/{p['id']}").status_code == 204
    assert client.get(f"/products/{p['id']}").status_code == 404
    assert client.delete(f"/products/{p['id']}").status_code == 404
    assert client.patch(f"/products/{p['id']}", json={"stock": 1}).status_code == 404


def test_validation(client):
    assert client.post("/products", json={"name": "x", "price": -1, "stock": 1}).status_code == 422
    assert client.post("/products", json={"price": 1, "stock": 1}).status_code == 422
    p = client.post("/products", json={"name": "x", "price": 1, "stock": 1}).json()
    assert client.patch(f"/products/{p['id']}", json={"name": None}).status_code == 422


@pytest.mark.parametrize("body", [
    {"name": "   ", "price": 1, "stock": 1},
    {"name": "x" * 121, "price": 1, "stock": 1},
    {"name": "x", "price": 0, "stock": 1},
    {"name": "x", "price": 100000.01, "stock": 1},
    {"name": "x", "price": 1.234, "stock": 1},
    {"name": "x", "price": True, "stock": 1},
    {"name": "x", "price": 1, "stock": -1},
    {"name": "x", "price": 1, "stock": 1.5},
    {"name": "x", "price": 1, "stock": "3"},
])
def test_invalid_create(client, body):
    r = client.post("/products", json=body)
    assert r.status_code == 422 and "detail" in r.json()


def test_valid_edges_and_patch(client):
    r = client.post("/products", json={"name": "  Mug  ", "price": 100000, "stock": 0})
    assert r.status_code == 201 and r.json()["name"] == "Mug"
    pid = r.json()["id"]
    assert client.patch(f"/products/{pid}", json={"price": 0.01}).status_code == 200
    for body in ({"price": 0}, {"price": 1.001}, {"stock": -1}, {"name": " "}, {"stock": 1.5}):
        r = client.patch(f"/products/{pid}", json=body)
        assert r.status_code == 422 and "detail" in r.json()


def test_register_and_login(client):
    r = client.post("/auth/register", json={"username": "bob", "password": "pw"})
    assert r.status_code == 201 and r.json()["username"] == "bob" and "id" in r.json()
    assert "password" not in r.text
    assert client.post("/auth/register", json={"username": "bob", "password": "x"}).status_code == 409
    r = client.post("/auth/login", json={"username": "bob", "password": "pw"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer" and r.json()["access_token"]
    assert client.post("/auth/login", json={"username": "bob", "password": "bad"}).status_code == 401
    assert client.post("/auth/login", json={"username": "nobody", "password": "pw"}).status_code == 401


def test_auth_required_for_writes(client):
    p = client.post("/products", json={"name": "x", "price": 1, "stock": 1}).json()
    anon = TestClient(client.app)
    assert anon.get("/products").status_code == 200
    assert anon.get(f"/products/{p['id']}").status_code == 200
    assert anon.post("/products", json={"name": "x", "price": 1, "stock": 1}).status_code == 401
    assert anon.patch(f"/products/{p['id']}", json={"stock": 2}).status_code == 401
    assert anon.delete(f"/products/{p['id']}").status_code == 401
    bad = {"Authorization": "Bearer nonsense"}
    assert anon.delete(f"/products/{p['id']}", headers=bad).status_code == 401


def test_admin(client, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    p = client.post("/products", json={"name": "x", "price": 1, "stock": 1}).json()
    other = TestClient(client.app)
    h = login(other, "root")
    assert other.patch(f"/products/{p['id']}", json={"stock": 9}, headers=h).json()["stock"] == 9
    users = other.get("/admin/users", headers=h)
    assert users.status_code == 200
    assert [u["username"] for u in users.json()] == ["alice", "root"]
    assert set(users.json()[0]) == {"id", "username"}
    assert other.delete(f"/products/{p['id']}", headers=h).status_code == 204
    assert client.get("/admin/users").status_code == 403
    assert TestClient(client.app).get("/admin/users").status_code == 401


def test_no_admin_when_unset(client, monkeypatch):
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    assert client.get("/admin/users").status_code == 403


def test_only_seller_can_modify(client):
    p = client.post("/products", json={"name": "x", "price": 1, "stock": 1}).json()
    assert p["seller_id"] is not None
    other = TestClient(client.app)
    h = login(other, "carol")
    assert other.patch(f"/products/{p['id']}", json={"stock": 2}, headers=h).status_code == 403
    assert other.delete(f"/products/{p['id']}", headers=h).status_code == 403
    assert other.get(f"/products/{p['id']}").json()["stock"] == 1
    q = other.post("/products", json={"name": "y", "price": 1, "stock": 1}, headers=h).json()
    assert q["seller_id"] != p["seller_id"]
    assert other.delete(f"/products/{q['id']}", headers=h).status_code == 204


def _seed(client):
    other = TestClient(client.app)
    h = login(other, "carol")
    items = [
        (client.headers, {"name": "Red Mug", "description": "Ceramic CUP", "price": 10, "stock": 5}),
        (client.headers, {"name": "Blue Plate", "price": 20, "stock": 0}),
        (h, {"name": "Green mug", "price": 5.5, "stock": 2}),
        (h, {"name": "Spoon", "description": "for a mug", "price": 1, "stock": 9}),
    ]
    return [client.post("/products", json=b, headers=hd).json() for hd, b in items]


def names(r):
    return [p["name"] for p in r.json()]


def test_search_filter_sort_page(client):
    ps = _seed(client)
    r = client.get("/products")
    assert names(r) == ["Spoon", "Green mug", "Blue Plate", "Red Mug"]
    assert r.headers["X-Total-Count"] == "4"

    assert sorted(names(client.get("/products", params={"q": "MUG"}))) == ["Green mug", "Red Mug", "Spoon"]
    assert names(client.get("/products", params={"q": "cup"})) == ["Red Mug"]
    assert names(client.get("/products", params={"min_price": 5.5, "max_price": 10, "sort": "price_asc"})) == ["Green mug", "Red Mug"]
    assert names(client.get("/products", params={"in_stock": "true", "sort": "price_desc"})) == ["Red Mug", "Green mug", "Spoon"]
    r = client.get("/products", params={"seller_id": ps[2]["seller_id"], "q": "mug"})
    assert sorted(names(r)) == ["Green mug", "Spoon"] and r.headers["X-Total-Count"] == "2"

    r = client.get("/products", params={"sort": "price_asc", "limit": 2, "offset": 1})
    assert names(r) == ["Green mug", "Red Mug"] and r.headers["X-Total-Count"] == "4"
    assert client.get("/products", params={"offset": 10}).json() == []


@pytest.mark.parametrize("params", [{"sort": "x"}, {"limit": 101}, {"limit": 0}, {"offset": -1}])
def test_list_invalid_params(client, params):
    assert client.get("/products", params=params).status_code == 422


def test_limit_max_ok(client):
    assert client.get("/products", params={"limit": 100}).status_code == 200
