from tests.test_products import _auth, client

SELLER = _auth("collab_seller")
PARTNER = _auth("collab_partner")
STRANGER = _auth("collab_stranger")


def _product():
    r = client.post("/products", json={"name": "P", "price": 5, "stock": 1}, headers=SELLER)
    assert r.status_code == 201, (r.status_code, r.text, SELLER)
    return r.json()["id"]


def _add(pid, username, headers=SELLER):
    return client.post(
        f"/products/{pid}/collaborators", json={"username": username}, headers=headers
    )


def test_add_collaborator_rules():
    pid = _product()
    assert _add(pid, "collab_partner").status_code == 201
    assert _add(pid, "collab_partner").status_code == 201
    assert _add(pid, "nobody_here").status_code == 404
    assert _add(pid, "collab_stranger", PARTNER).status_code == 403
    assert _add(pid, "collab_stranger", STRANGER).status_code == 403
    assert _add(99999, "collab_partner").status_code == 404
    assert client.post(f"/products/{pid}/collaborators", json={"username": "x"}).status_code == 401


def test_collaborator_permissions():
    pid = _product()
    assert client.patch(f"/products/{pid}", json={"price": 9}, headers=PARTNER).status_code == 403
    _add(pid, "collab_partner")
    r = client.patch(
        f"/products/{pid}",
        json={"name": "New", "description": "d", "price": 9, "stock": 4},
        headers=PARTNER,
    )
    assert r.status_code == 200 and r.json()["name"] == "New" and r.json()["stock"] == 4
    assert client.delete(f"/products/{pid}", headers=PARTNER).status_code == 403
    assert client.get(f"/products/{pid}").status_code == 200
    assert client.patch(f"/products/{pid}", json={"price": 9}, headers=STRANGER).status_code == 403


def test_collaborating_filter():
    pid, other = _product(), _product()
    _add(pid, "collab_partner")
    r = client.get("/products?collaborating=true", headers=PARTNER)
    assert r.status_code == 200
    ids = [p["id"] for p in r.json()]
    assert pid in ids and other not in ids
    assert client.get("/products?collaborating=true", headers=STRANGER).json() == []
    assert client.get("/products?collaborating=true").status_code == 401
    assert client.get("/products").status_code == 200
