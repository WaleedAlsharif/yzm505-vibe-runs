import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def test_crud():
    r = client.post("/products", json={"name": "Pen", "price": 1.5, "stock": 3})
    assert r.status_code == 201
    p = r.json()
    assert p["description"] is None and p["created_at"]
    pid = p["id"]

    assert any(x["id"] == pid for x in client.get("/products").json())
    assert client.get(f"/products/{pid}").json()["name"] == "Pen"

    r = client.patch(f"/products/{pid}", json={"stock": 10, "description": "blue"})
    assert r.status_code == 200
    assert r.json()["stock"] == 10 and r.json()["description"] == "blue"
    assert r.json()["name"] == "Pen"

    assert client.delete(f"/products/{pid}").status_code == 204
    assert client.get(f"/products/{pid}").status_code == 404
    assert client.patch(f"/products/{pid}", json={"stock": 1}).status_code == 404
    assert client.delete(f"/products/{pid}").status_code == 404


def test_validation():
    assert client.post("/products", json={"name": "x", "price": -1, "stock": 1}).status_code == 422
    assert client.post("/products", json={"price": 1, "stock": 1}).status_code == 422
    pid = client.post("/products", json={"name": "a", "price": 1, "stock": 1}).json()["id"]
    assert client.patch(f"/products/{pid}", json={"name": None}).status_code == 422


def _bad(body):
    r = client.post("/products", json=body)
    assert r.status_code == 422 and "detail" in r.json(), body


def test_sensible_values():
    ok = {"name": "x", "price": 1, "stock": 0}
    for patch in [
        {"name": "   "}, {"name": "a" * 121}, {"price": 0}, {"price": 100000.01},
        {"price": 1.005}, {"price": "abc"}, {"price": True}, {"stock": -1},
        {"stock": 1.5}, {"stock": "3"}, {"stock": True},
    ]:
        _bad({**ok, **patch})
    r = client.post("/products", json={"name": "  Pen  ", "price": 100000, "stock": 0})
    assert r.status_code == 201 and r.json()["name"] == "Pen"
    r = client.post("/products", json={"name": "a" * 120, "price": 0.01, "stock": 2})
    assert r.status_code == 201
    pid = r.json()["id"]
    for patch in [{"name": " "}, {"price": 0}, {"price": 1.234}, {"stock": -5}, {"stock": 2.5}, {"price": None}]:
        r = client.patch(f"/products/{pid}", json=patch)
        assert r.status_code == 422 and "detail" in r.json(), patch
    r = client.patch(f"/products/{pid}", json={"name": " New ", "price": 9.99})
    assert r.status_code == 200 and r.json()["name"] == "New"
