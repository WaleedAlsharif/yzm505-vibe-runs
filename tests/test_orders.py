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
    assert o["status"] == "placed" and o["created_at"] and o["subtotal"] == 7.8 and o["discount"] == 0 and o["tax"] == 1.4 and o["total"] == 9.2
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


def test_discount_and_tax(client, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    root = auth(client, "root")
    a = mk(client, 10.05, 10)
    items = [{"product_id": a["id"], "quantity": 1}]
    assert client.post("/discounts", json={"code": "X", "percent": 10}).status_code == 403
    for bad in (0, 91, 5.5, "5"):
        assert client.post("/discounts", json={"code": "X", "percent": bad}, headers=root).status_code == 422
    assert client.post("/discounts", json={"code": "SAVE10", "percent": 10}, headers=root).status_code == 201
    assert client.post("/discounts", json={"code": "SAVE10", "percent": 20}, headers=root).status_code == 409
    assert client.post("/orders", json={"items": items, "discount_code": "NOPE"}).status_code == 422
    assert stock(client, a) == 10
    o = client.post("/orders", json={"items": items, "discount_code": "SAVE10"}).json()
    assert (o["subtotal"], o["discount"], o["tax"], o["total"]) == (10.05, 1.01, 1.63, 10.67)
    assert client.get(f"/orders/{o['id']}").json() == o


def test_delete_archives_and_restores(client):
    a, b = mk(client, 1, 5), mk(client, 1, 5)
    o = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).json()
    assert client.delete(f"/products/{a['id']}").status_code == 204
    assert client.delete(f"/products/{a['id']}").status_code == 404
    assert client.get(f"/products/{a['id']}").status_code == 404
    assert [p["id"] for p in client.get("/products").json()] == [b["id"]]
    assert client.get("/products", params={"seller_id": a["seller_id"]}).headers["X-Total-Count"] == "1"
    assert client.patch(f"/products/{a['id']}", json={"name": "x"}).status_code == 404
    assert client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}).status_code == 422
    assert client.get(f"/orders/{o['id']}").json() == o
    assert [p["id"] for p in client.get("/products/archived").json()] == [a["id"]]
    bob = auth(client, "bob")
    assert client.get("/products/archived", headers=bob).json() == []
    assert client.post(f"/products/{a['id']}/restore", headers=bob).status_code == 404
    assert client.post(f"/products/{b['id']}/restore").status_code == 404
    assert client.post("/products/999/restore").status_code == 404
    r = client.post(f"/products/{a['id']}/restore")
    assert r.status_code == 200 and r.json()["id"] == a["id"]
    assert client.get(f"/products/{a['id']}").status_code == 200
    assert client.get("/products/archived").json() == []


def test_export_and_stats(client):
    a, b = mk(client, 1.1, 5), mk(client, 2.25, 5)
    o = client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 3}, {"product_id": b["id"], "quantity": 2}]}).json()
    bob = auth(client, "bob")
    client.post("/orders", json={"items": [{"product_id": a["id"], "quantity": 1}]}, headers=bob)
    client.delete(f"/products/{b['id']}")
    r = client.get("/orders/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().splitlines()
    assert lines[0] == "id,created_at,subtotal,discount,tax,total"
    assert lines[1] == f"{o['id']},{o['created_at']},7.8,0.0,1.4,9.2" and len(lines) == 2
    assert client.get("/stats").json() == {"products": 1, "units_sold": 6, "revenue": 8.9}
    assert client.get("/stats", headers=bob).json() == {"products": 0, "units_sold": 0, "revenue": 0.0}
    anon = TestClient(client.app)
    assert anon.get("/orders/export.csv").status_code == 401 and anon.get("/stats").status_code == 401
