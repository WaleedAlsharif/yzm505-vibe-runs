from fastapi.testclient import TestClient

from tests.test_products import auth, client  # noqa: F401


def mk(client, price, stock):
    return client.post("/products", json={"name": "p", "price": price, "stock": stock}).json()


def stock(client, p):
    return client.get(f"/products/{p['id']}").json()["stock"]


def test_place_order(client):
    a, b = mk(client, 1.1, 5), mk(client, 2.25, 5)
    items = [{"product_id": a["id"], "quantity": 3}, {"product_id": b["id"], "quantity": 2}]
    r = client.post("/orders", json={"items": items})
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "placed" and o["created_at"] and o["total"] == 7.8
    assert o["items"] == [
        {"product_id": a["id"], "quantity": 3, "unit_price": 1.1},
        {"product_id": b["id"], "quantity": 2, "unit_price": 2.25},
    ]
    assert stock(client, a) == 2 and stock(client, b) == 3
    client.patch(f"/products/{a['id']}", json={"price": 50})
    assert client.get(f"/orders/{o['id']}").json() == o
    assert client.get("/orders").json() == [o]


def test_insufficient_stock_changes_nothing(client):
    a, b = mk(client, 1, 5), mk(client, 1, 1)
    items = [{"product_id": a["id"], "quantity": 2}, {"product_id": b["id"], "quantity": 2}]
    assert client.post("/orders", json={"items": items}).status_code == 409
    assert stock(client, a) == 5 and stock(client, b) == 1
    assert client.get("/orders").json() == []
    dup = [{"product_id": a["id"], "quantity": 3}, {"product_id": a["id"], "quantity": 3}]
    assert client.post("/orders", json={"items": dup}).status_code == 409
    assert stock(client, a) == 5


def test_unknown_product_and_validation(client):
    a = mk(client, 1, 5)
    ok = {"product_id": a["id"], "quantity": 1}
    assert client.post("/orders", json={"items": [ok, {"product_id": 99, "quantity": 1}]}).status_code == 422
    assert stock(client, a) == 5
    for bad in ({"items": []}, {}, {"items": [{"product_id": a["id"], "quantity": 0}]},
                {"items": [{"product_id": a["id"], "quantity": 1.5}]},
                {"items": [{"product_id": a["id"], "quantity": "1"}]},
                {"items": [{"quantity": 1}]}):
        assert client.post("/orders", json=bad).status_code == 422


def test_orders_are_private(client):
    a = mk(client, 1, 5)
    o = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).json()
    bob = auth(client, "bob")
    assert client.get("/orders", headers=bob).json() == []
    assert client.get(f"/orders/{o['id']}", headers=bob).status_code == 404
    assert client.get("/orders/999").status_code == 404
    anon = TestClient(client.app)
    assert anon.get("/orders").status_code == 401
    assert anon.get(f"/orders/{o['id']}").status_code == 401
    assert anon.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).status_code == 401
