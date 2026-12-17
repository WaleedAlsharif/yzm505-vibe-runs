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
