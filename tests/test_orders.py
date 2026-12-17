from tests.test_products import _auth, client

H = _auth("order_seller")


def _product(price, stock):
    return client.post(
        "/products", json={"name": "P", "price": price, "stock": stock}, headers=H
    ).json()["id"]


def _stock(pid):
    return client.get(f"/products/{pid}").json()["stock"]


def test_place_and_read_orders():
    buyer, other = _auth("buyer"), _auth("buyer2")
    a, b = _product(1.1, 5), _product(2.2, 3)
    items = [{"product_id": a, "quantity": 3}, {"product_id": b, "quantity": 3}]
    r = client.post("/orders", json={"items": items}, headers=buyer)
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "placed" and o["total"] == 9.9 and o["created_at"]
    assert o["items"] == [
        {"product_id": a, "quantity": 3, "unit_price": 1.1},
        {"product_id": b, "quantity": 3, "unit_price": 2.2},
    ]
    assert _stock(a) == 2 and _stock(b) == 0

    client.patch(f"/products/{a}", json={"price": 50}, headers=H)
    assert client.get(f"/orders/{o['id']}", headers=buyer).json()["items"][0]["unit_price"] == 1.1

    assert [x["id"] for x in client.get("/orders", headers=buyer).json()] == [o["id"]]
    assert client.get("/orders", headers=other).json() == []
    assert client.get(f"/orders/{o['id']}", headers=other).status_code == 404
    assert client.get("/orders/99999", headers=buyer).status_code == 404


def test_order_failures_change_nothing():
    buyer = _auth("buyer3")
    a, b = _product(1, 5), _product(1, 1)
    r = client.post(
        "/orders",
        json={"items": [{"product_id": a, "quantity": 2}, {"product_id": b, "quantity": 2}]},
        headers=buyer,
    )
    assert r.status_code == 409
    assert _stock(a) == 5 and _stock(b) == 1
    r = client.post(
        "/orders",
        json={"items": [{"product_id": a, "quantity": 3}, {"product_id": a, "quantity": 3}]},
        headers=buyer,
    )
    assert r.status_code == 409 and _stock(a) == 5
    r = client.post(
        "/orders",
        json={"items": [{"product_id": b, "quantity": 5}, {"product_id": 999999, "quantity": 1}]},
        headers=buyer,
    )
    assert r.status_code == 422 and _stock(b) == 1
    assert client.get("/orders", headers=buyer).json() == []


def test_order_validation_and_auth():
    buyer = _auth("buyer4")
    a = _product(1, 5)
    ok = {"product_id": a, "quantity": 1}
    assert client.post("/orders", json={"items": [ok]}).status_code == 401
    assert client.get("/orders").status_code == 401
    assert client.get("/orders/1").status_code == 401
    for body in [
        {}, {"items": []}, {"items": [{"product_id": a, "quantity": 0}]},
        {"items": [{"product_id": a, "quantity": 1.5}]},
        {"items": [{"product_id": a, "quantity": True}]},
        {"items": [{"product_id": a}]}, {"items": [{"quantity": 1}]},
    ]:
        assert client.post("/orders", json=body, headers=buyer).status_code == 422, body
    assert _stock(a) == 5
