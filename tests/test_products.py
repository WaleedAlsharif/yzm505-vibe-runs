import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path/'t.db'}")
    from app.main import app
    return TestClient(app)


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
