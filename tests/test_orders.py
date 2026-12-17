import pytest
from fastapi.testclient import TestClient

from tests.test_products import client, login  # noqa: F401


def _product(client, price, stock, name="p"):
    return client.post("/products", json={"name": name, "price": price, "stock": stock}).json()


def _stock(client, pid):
    return client.get(f"/products/{pid}").json()["stock"]


def test_place_and_read_orders(client):
    a = _product(client, 9.99, 5)
    b = _product(client, 0.1, 10)
    r = client.post("/orders", json={"items": [
        {"product_id": a["id"], "quantity": 3},
        {"product_id": b["id"], "quantity": 3},
    ]})
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "placed" and o["created_at"]
    assert (o["subtotal"], o["discount"], o["tax"], o["total"]) == (30.27, 0, 5.45, 35.72)
    assert o["items"] == [
        {"product_id": a["id"], "quantity": 3, "unit_price": 9.99},
        {"product_id": b["id"], "quantity": 3, "unit_price": 0.1},
    ]
    assert _stock(client, a["id"]) == 2 and _stock(client, b["id"]) == 7

    client.patch(f"/products/{a['id']}", json={"price": 50})
    assert client.get(f"/orders/{o['id']}").json() == o
    assert client.get("/orders").json() == [o]


def test_insufficient_stock_changes_nothing(client):
    a = _product(client, 1, 5)
    b = _product(client, 1, 1)
    r = client.post("/orders", json={"items": [
        {"product_id": a["id"], "quantity": 2},
        {"product_id": b["id"], "quantity": 2},
    ]})
    assert r.status_code == 409
    assert _stock(client, a["id"]) == 5 and _stock(client, b["id"]) == 1
    assert client.get("/orders").json() == []


def test_duplicate_lines_count_together(client):
    a = _product(client, 1, 3)
    r = client.post("/orders", json={"items": [
        {"product_id": a["id"], "quantity": 2},
        {"product_id": a["id"], "quantity": 2},
    ]})
    assert r.status_code == 409 and _stock(client, a["id"]) == 3


def test_unknown_product(client):
    a = _product(client, 1, 3)
    r = client.post("/orders", json={"items": [
        {"product_id": a["id"], "quantity": 1},
        {"product_id": 999, "quantity": 1},
    ]})
    assert r.status_code == 422 and _stock(client, a["id"]) == 3


@pytest.mark.parametrize("body", [
    {}, {"items": []}, {"items": [{"product_id": 1}]}, {"items": [{"product_id": 1, "quantity": 0}]},
    {"items": [{"product_id": 1, "quantity": -1}]}, {"items": [{"product_id": 1, "quantity": 1.5}]},
    {"items": [{"product_id": 1, "quantity": "2"}]}, {"items": [{"quantity": 1}]},
])
def test_invalid_orders(client, body):
    _product(client, 1, 3)
    assert client.post("/orders", json=body).status_code == 422


def test_orders_are_private_and_need_login(client):
    a = _product(client, 1, 3)
    o = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).json()
    other = TestClient(client.app)
    h = login(other, "carol")
    assert other.get("/orders", headers=h).json() == []
    assert other.get(f"/orders/{o['id']}", headers=h).status_code == 404
    anon = TestClient(client.app)
    assert anon.get("/orders").status_code == 401
    assert anon.get(f"/orders/{o['id']}").status_code == 401
    assert anon.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).status_code == 401


def _admin(client, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    other = TestClient(client.app)
    return other, login(other, "root")


def test_discount_admin_only(client, monkeypatch):
    admin, h = _admin(client, monkeypatch)
    body = {"code": "SAVE10", "percent": 10}
    assert client.post("/discounts", json=body).status_code == 403
    assert TestClient(client.app).post("/discounts", json=body).status_code == 401
    assert admin.post("/discounts", json=body, headers=h).status_code == 201
    assert admin.post("/discounts", json=body, headers=h).status_code == 409
    for bad in (0, 91, 5.5, "10"):
        assert admin.post("/discounts", json={"code": "X", "percent": bad}, headers=h).status_code == 422
    assert admin.post("/discounts", json={"code": "", "percent": 5}, headers=h).status_code == 422


def test_order_with_discount_and_tax(client, monkeypatch):
    admin, h = _admin(client, monkeypatch)
    admin.post("/discounts", json={"code": "SAVE15", "percent": 15}, headers=h)
    a = _product(client, 9.99, 5)
    r = client.post("/orders", json={
        "items": [{"product_id": a["id"], "quantity": 3}], "discount_code": "SAVE15"})
    assert r.status_code == 201
    o = r.json()
    # subtotal 29.97; discount 4.4955 -> 4.50; tax (25.47*0.18=4.5846) -> 4.58; total 30.05
    assert (o["subtotal"], o["discount"], o["tax"], o["total"]) == (29.97, 4.50, 4.58, 30.05)
    assert client.get(f"/orders/{o['id']}").json() == o


def test_unknown_discount_code(client):
    a = _product(client, 1, 3)
    r = client.post("/orders", json={
        "items": [{"product_id": a["id"], "quantity": 1}], "discount_code": "NOPE"})
    assert r.status_code == 422
    assert _stock(client, a["id"]) == 3 and client.get("/orders").json() == []


def test_half_up_rounding(client):
    a = _product(client, 0.25, 10)  # 0.25 * 1 -> tax 0.045 -> 0.05 (half up)
    o = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).json()
    assert (o["tax"], o["total"]) == (0.05, 0.30)


def test_sold_product_can_be_archived(client):
    a = _product(client, 1, 3)
    order = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).json()
    assert client.delete(f"/products/{a['id']}").status_code == 204
    assert client.get(f"/products/{a['id']}").status_code == 404
    assert client.get("/orders").json() == [order]
    assert client.get(f"/orders/{order['id']}").json() == order
    r = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]})
    assert r.status_code == 422
    assert client.get("/orders").json() == [order]


def test_export_csv(client):
    a = _product(client, 9.99, 5)
    o = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 3}]}).json()
    r = client.get("/orders/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().split("\n")
    assert lines[0] == "id,created_at,subtotal,discount,tax,total"
    assert lines[1].startswith(f"{o['id']},{o['created_at'].removesuffix('Z')}")
    assert lines[1].endswith(",29.97,0.00,5.39,35.36")
    other = TestClient(client.app)
    h = login(other, "carol")
    assert other.get("/orders/export.csv", headers=h).text.strip() == lines[0]
    assert TestClient(client.app).get("/orders/export.csv").status_code == 401


def test_stats(client):
    a = _product(client, 9.99, 10)
    b = _product(client, 1, 10)
    other = TestClient(client.app)
    h = login(other, "carol")
    c = other.post("/products", json={"name": "c", "price": 5, "stock": 10}, headers=h).json()
    client.post("/orders", json={"items": [
        {"product_id": a["id"], "quantity": 3}, {"product_id": c["id"], "quantity": 2}]})
    client.delete(f"/products/{a['id']}")
    client.patch(f"/products/{b['id']}", json={"price": 2})
    assert client.get("/stats").json() == {"products": 1, "units_sold": 3, "revenue": 29.97}
    assert other.get("/stats", headers=h).json() == {"products": 1, "units_sold": 2, "revenue": 10.0}
    assert TestClient(client.app).get("/stats").status_code == 401


def test_archive_and_restore(client):
    a = _product(client, 1, 3, "a")
    b = _product(client, 2, 3, "b")
    assert client.delete(f"/products/{a['id']}").status_code == 204
    assert [p["id"] for p in client.get("/products").json()] == [b["id"]]
    assert client.get("/products", headers=client.headers).headers["X-Total-Count"] == "1"
    assert client.patch(f"/products/{a['id']}", json={"stock": 1}).status_code == 404
    assert client.delete(f"/products/{a['id']}").status_code == 404
    assert [p["id"] for p in client.get("/products/archived").json()] == [a["id"]]

    other = TestClient(client.app)
    h = login(other, "carol")
    assert other.get("/products/archived", headers=h).json() == []
    assert other.post(f"/products/{a['id']}/restore", headers=h).status_code == 403
    assert TestClient(client.app).get("/products/archived").status_code == 401

    assert client.post(f"/products/{b['id']}/restore").status_code == 404
    assert client.post("/products/999/restore").status_code == 404
    r = client.post(f"/products/{a['id']}/restore")
    assert r.status_code == 200 and r.json() == a
    assert client.get("/products/archived").json() == []
    assert client.post(f"/products/{a['id']}/restore").status_code == 404
    assert client.get(f"/products/{a['id']}").status_code == 200
