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
    assert o["status"] == "placed" and o["created_at"]
    assert (o["subtotal"], o["discount"], o["tax"], o["total"]) == (9.9, 0, 1.78, 11.68)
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


def test_discount_tax_and_rounding(monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "dboss")
    boss, buyer = _auth("dboss"), _auth("dbuyer")
    assert client.post("/discounts", json={"code": "SAVE10", "percent": 10}, headers=buyer).status_code == 403
    assert client.post("/discounts", json={"code": "SAVE10", "percent": 10}).status_code == 401
    r = client.post("/discounts", json={"code": "SAVE10", "percent": 10}, headers=boss)
    assert r.status_code == 201
    assert client.post("/discounts", json={"code": "SAVE10", "percent": 20}, headers=boss).status_code == 409
    for body in [
        {"code": "X", "percent": 0}, {"code": "X", "percent": 91}, {"code": "X", "percent": 1.5},
        {"code": "", "percent": 5}, {"code": "X"}, {"percent": 5},
    ]:
        assert client.post("/discounts", json=body, headers=boss).status_code == 422, body

    a = _product(10.05, 10)
    items = [{"product_id": a, "quantity": 1}]
    r = client.post("/orders", json={"items": items, "discount_code": "SAVE10"}, headers=buyer)
    o = r.json()
    # 10.05 - 1.005 (half up -> 1.01) = 9.04; tax 9.04*.18 = 1.6272 -> 1.63; total 10.67
    assert (o["subtotal"], o["discount"], o["tax"], o["total"]) == (10.05, 1.01, 1.63, 10.67)
    assert client.get(f"/orders/{o['id']}", headers=buyer).json() == o

    stock = _stock(a)
    r = client.post("/orders", json={"items": items, "discount_code": "NOPE"}, headers=buyer)
    assert r.status_code == 422 and _stock(a) == stock


def test_delete_archives_and_restore():
    buyer, other = _auth("delbuyer"), _auth("delother")
    sold = _product(1, 5)
    r = client.post("/orders", json={"items": [{"product_id": sold, "quantity": 1}]}, headers=buyer)
    order = r.json()
    assert client.delete(f"/products/{sold}", headers=H).status_code == 204

    assert client.get(f"/products/{sold}").status_code == 404
    assert sold not in [p["id"] for p in client.get("/products?limit=100").json()]
    assert client.patch(f"/products/{sold}", json={"price": 2}, headers=H).status_code == 404
    assert client.delete(f"/products/{sold}", headers=H).status_code == 404
    items = [{"product_id": sold, "quantity": 1}]
    assert client.post("/orders", json={"items": items}, headers=buyer).status_code == 422
    assert client.get(f"/orders/{order['id']}", headers=buyer).json() == order

    assert [p["id"] for p in client.get("/products/archived", headers=H).json()] == [sold]
    assert client.get("/products/archived", headers=other).json() == []
    assert client.post(f"/products/{sold}/restore", headers=other).status_code == 403
    r = client.post(f"/products/{sold}/restore", headers=H)
    assert r.status_code == 200 and r.json()["id"] == sold
    assert client.post(f"/products/{sold}/restore", headers=H).status_code == 404
    assert client.get(f"/products/{sold}").status_code == 200
