from tests.test_products import _auth, client

SELLER = _auth("stats_seller")
BUYER = _auth("stats_buyer")


def test_export_and_stats():
    assert client.get("/orders/export.csv").status_code == 401
    assert client.get("/stats").status_code == 401

    a = client.post("/products", json={"name": "A", "price": 10.1, "stock": 10}, headers=SELLER).json()["id"]
    b = client.post("/products", json={"name": "B", "price": 3, "stock": 10}, headers=SELLER).json()["id"]
    client.post("/orders", json={"items": [{"product_id": a, "quantity": 3}, {"product_id": b, "quantity": 2}]}, headers=BUYER)
    client.delete(f"/products/{b}", headers=SELLER)

    s = client.get("/stats", headers=SELLER).json()
    assert s == {"products": 1, "units_sold": 5, "revenue": 36.3}
    assert client.get("/stats", headers=BUYER).json() == {"products": 0, "units_sold": 0, "revenue": 0}

    r = client.get("/orders/export.csv", headers=BUYER)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().split("\n")
    assert lines[0] == "id,created_at,subtotal,discount,tax,total"
    assert len(lines) == 2 and lines[1].split(",")[2] == "36.30"
    seller_lines = client.get("/orders/export.csv", headers=SELLER).text.strip().split("\n")
    assert len(seller_lines) == 1
