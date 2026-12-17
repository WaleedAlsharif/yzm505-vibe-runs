import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    model_validator,
)

app = FastAPI(title="Mini Shop API")

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    price REAL NOT NULL,
    stock INTEGER NOT NULL,
    created_at TEXT NOT NULL
)
"""


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def connect() -> sqlite3.Connection:
    path = _db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    return conn


def _check_price(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("price must be a number")
    if Decimal(str(v)).as_tuple().exponent < -2:
        raise ValueError("price must have at most 2 decimal places")
    return v


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Price = Annotated[float, BeforeValidator(_check_price), Field(gt=0, le=100000)]
Stock = Annotated[StrictInt, Field(ge=0)]


class ProductCreate(BaseModel):
    name: Name
    description: Optional[str] = None
    price: Price
    stock: Stock


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[Name] = None
    description: Optional[str] = None
    price: Optional[Price] = None
    stock: Optional[Stock] = None

    @model_validator(mode="after")
    def no_null_required_fields(self):
        for f in ("name", "price", "stock"):
            if f in self.model_fields_set and getattr(self, f) is None:
                raise ValueError(f"{f} cannot be null")
        return self


class Product(BaseModel):
    id: int
    name: str
    description: Optional[str]
    price: float
    stock: int
    created_at: datetime


def _get(conn: sqlite3.Connection, product_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return row


@app.post("/products", response_model=Product, status_code=201)
def create_product(body: ProductCreate):
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect()) as conn:
        cur = conn.execute(
            "INSERT INTO products (name, description, price, stock, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (body.name, body.description, body.price, body.stock, now),
        )
        conn.commit()
        return dict(_get(conn, cur.lastrowid))


@app.get("/products", response_model=list[Product])
def list_products():
    with closing(connect()) as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY id").fetchall()
        return [dict(r) for r in rows]


@app.get("/products/{product_id}", response_model=Product)
def get_product(product_id: int):
    with closing(connect()) as conn:
        return dict(_get(conn, product_id))


@app.patch("/products/{product_id}", response_model=Product)
def update_product(product_id: int, body: ProductUpdate):
    changes = {f: getattr(body, f) for f in body.model_fields_set}
    with closing(connect()) as conn:
        _get(conn, product_id)
        if changes:
            cols = ", ".join(f"{c} = ?" for c in changes)
            conn.execute(
                f"UPDATE products SET {cols} WHERE id = ?",
                (*changes.values(), product_id),
            )
            conn.commit()
        return dict(_get(conn, product_id))


@app.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: int):
    with closing(connect()) as conn:
        _get(conn, product_id)
        conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
        conn.commit()
    return Response(status_code=204)
