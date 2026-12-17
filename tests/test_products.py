import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    from app.main import app

    return TestClient(app)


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
