from fastapi.testclient import TestClient

from tests.test_products import auth, client  # noqa: F401


def test_collaborators(client):
    bob, carol = auth(client, "bob"), auth(client, "carol")
    p = client.post("/products", json={"name": "Mug", "price": 1}).json()
    url = f"/products/{p['id']}/collaborators"

    assert TestClient(client.app).post(url, json={"username": "bob"}).status_code == 401
    assert client.post("/products/99/collaborators", json={"username": "bob"}).status_code == 404
    assert client.post(url, json={"username": "nobody"}).status_code == 404
    assert client.post(url, json={"username": "alice"}).status_code == 422
    assert client.post(url, json={}).status_code == 422
    assert client.post(url, json={"username": "bob"}, headers=carol).status_code == 403
    assert client.post(url, json={"username": "nobody"}, headers=carol).status_code == 403

    assert client.post(url, json={"username": "bob"}).status_code == 201
    assert client.post(url, json={"username": "bob"}).status_code == 201

    pid = p["id"]
    r = client.patch(f"/products/{pid}", json={"name": "Cup", "price": 5, "stock": 2, "description": "d"}, headers=bob)
    assert r.status_code == 200 and r.json()["name"] == "Cup" and r.json()["seller_id"] == p["seller_id"]
    assert client.delete(f"/products/{pid}", headers=bob).status_code == 403
    assert client.post(url, json={"username": "carol"}, headers=bob).status_code == 403
    assert client.patch(f"/products/{pid}", json={"name": "x"}, headers=carol).status_code == 403


def test_collaborating_filter(client):
    bob = auth(client, "bob")
    a = client.post("/products", json={"name": "A", "price": 1}).json()
    b = client.post("/products", json={"name": "B", "price": 1}).json()
    mine = client.post("/products", json={"name": "C", "price": 1}, headers=bob).json()
    client.post(f"/products/{a['id']}/collaborators", json={"username": "bob"})
    client.post(f"/products/{b['id']}/collaborators", json={"username": "bob"})

    ids = lambda r: sorted(p["id"] for p in r.json())
    assert ids(client.get("/products", params={"collaborating": "true"}, headers=bob)) == [a["id"], b["id"]]
    assert client.get("/products", params={"collaborating": "true"}).json() == []
    assert ids(client.get("/products", params={"collaborating": "true", "q": "a"}, headers=bob)) == [a["id"]]
    assert mine["id"] in ids(client.get("/products"))
    assert TestClient(client.app).get("/products", params={"collaborating": "true"}).status_code == 401

    client.delete(f"/products/{a['id']}")
    assert ids(client.get("/products", params={"collaborating": "true"}, headers=bob)) == [b["id"]]
