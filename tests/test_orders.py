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
    assert o["total"] == 30.27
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
