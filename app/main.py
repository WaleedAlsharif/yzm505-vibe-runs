import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StrictFloat,
    StrictInt,
    StringConstraints,
    model_validator,
)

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


def db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def get_db():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def check_decimals(v: float) -> float:
    if Decimal(str(v)).as_tuple().exponent < -2:
        raise ValueError("price must have at most 2 decimal places")
    return v


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Price = Annotated[StrictFloat, Field(gt=0, le=100000), AfterValidator(check_decimals)]
Stock = Annotated[StrictInt, Field(ge=0)]


class ProductCreate(BaseModel):
    name: Name
    description: Optional[str] = None
    price: Price
    stock: Stock = 0


class ProductUpdate(BaseModel):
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
    created_at: str


app = FastAPI(title="Mini Shop")


def fetch(db: sqlite3.Connection, product_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return row


@app.post("/products", response_model=Product, status_code=201)
def create_product(body: ProductCreate, db: sqlite3.Connection = Depends(get_db)):
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO products (name, description, price, stock, created_at) VALUES (?, ?, ?, ?, ?)",
        (body.name, body.description, body.price, body.stock, now),
    )
    return dict(fetch(db, cur.lastrowid))


@app.get("/products", response_model=list[Product])
def list_products(db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT * FROM products ORDER BY id")]


@app.get("/products/{product_id}", response_model=Product)
def get_product(product_id: int, db: sqlite3.Connection = Depends(get_db)):
    return dict(fetch(db, product_id))


@app.patch("/products/{product_id}", response_model=Product)
def update_product(product_id: int, body: ProductUpdate, db: sqlite3.Connection = Depends(get_db)):
    fetch(db, product_id)
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    if changes:
        cols = ", ".join(f"{k} = ?" for k in changes)
        db.execute(f"UPDATE products SET {cols} WHERE id = ?", (*changes.values(), product_id))
    return dict(fetch(db, product_id))


@app.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: int, db: sqlite3.Connection = Depends(get_db)):
    fetch(db, product_id)
    db.execute("DELETE FROM products WHERE id = ?", (product_id,))
    return Response(status_code=204)
