from fastapi.testclient import TestClient

from tests.test_products import client, login  # noqa: F401


def _setup(client):
    p = client.post("/products", json={"name": "x", "price": 1, "stock": 1}).json()
    bob = TestClient(client.app)
    bh = login(bob, "bob")
    return p, bob, bh


def test_add_collaborator_rules(client):
    p, bob, bh = _setup(client)
    url = f"/products/{p['id']}/collaborators"
    assert client.post(url, json={"username": "bob"}).status_code == 201
    assert client.post(url, json={"username": "bob"}).status_code == 201
    assert client.post(url, json={"username": "nobody"}).status_code == 404
    assert client.post("/products/999/collaborators", json={"username": "bob"}).status_code == 404
    assert bob.post(url, json={"username": "bob"}, headers=bh).status_code == 403
    carol = TestClient(client.app)
    ch = login(carol, "carol")
    assert carol.post(url, json={"username": "carol"}, headers=ch).status_code == 403
    assert TestClient(client.app).post(url, json={"username": "bob"}).status_code == 401


def test_collaborator_permissions(client):
    p, bob, bh = _setup(client)
    pid = p["id"]
    assert bob.patch(f"/products/{pid}", json={"stock": 7}, headers=bh).status_code == 403
    client.post(f"/products/{pid}/collaborators", json={"username": "bob"})
    r = bob.patch(f"/products/{pid}", json={"name": "y", "price": 2, "stock": 7, "description": "d"}, headers=bh)
    assert r.status_code == 200 and r.json()["name"] == "y" and r.json()["stock"] == 7
    assert bob.delete(f"/products/{pid}", headers=bh).status_code == 403
    assert bob.post(f"/products/{pid}/collaborators", json={"username": "alice"}, headers=bh).status_code == 403
    assert client.get(f"/products/{pid}").status_code == 200


def test_collaborating_filter(client):
    p, bob, bh = _setup(client)
    q = client.post("/products", json={"name": "z", "price": 1, "stock": 1}).json()
    assert bob.get("/products", params={"collaborating": "true"}, headers=bh).json() == []
    client.post(f"/products/{p['id']}/collaborators", json={"username": "bob"})
    r = bob.get("/products", params={"collaborating": "true"}, headers=bh)
    assert [x["id"] for x in r.json()] == [p["id"]] and r.headers["X-Total-Count"] == "1"
    assert client.get("/products", params={"collaborating": "true"}).json() == []
    assert TestClient(client.app).get("/products", params={"collaborating": "true"}).status_code == 401
    assert TestClient(client.app).get("/products").status_code == 200
    client.delete(f"/products/{p['id']}")
    assert bob.get("/products", params={"collaborating": "true"}, headers=bh).json() == []
