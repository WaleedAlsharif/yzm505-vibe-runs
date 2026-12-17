from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from .db import get_db

app = FastAPI(title="Mini Shop API")


Name = str
Price = Annotated[float, Field(strict=True, gt=0, le=100000, allow_inf_nan=False)]
Stock = Annotated[int, Field(strict=True, ge=0)]


def _check_price_decimals(v: float) -> float:
    if Decimal(repr(v)).as_tuple().exponent < -2:
        raise ValueError("price must have at most 2 decimal places")
    return v


class _ProductFields(BaseModel):
    @field_validator("name", check_fields=False)
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not 1 <= len(v) <= 120:
            raise ValueError("name must be 1 to 120 characters after trimming")
        return v

    @field_validator("price", check_fields=False)
    @classmethod
    def _price_decimals(cls, v: float) -> float:
        return _check_price_decimals(v)


class ProductCreate(_ProductFields):
    name: Name
    description: Optional[str] = None
    price: Price
    stock: Stock


class ProductUpdate(_ProductFields):
    name: Optional[Name] = None
    description: Optional[str] = None
    price: Optional[Price] = None
    stock: Optional[Stock] = None

    @field_validator("name", "price", "stock", mode="before")
    @classmethod
    def _not_null(cls, v, info):
        if v is None:
            raise ValueError(f"{info.field_name} must not be null")
        return v


class Product(BaseModel):
    id: int
    name: str
    description: Optional[str]
    price: float
    stock: int
    created_at: str


def _get_or_404(conn, product_id: int):
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return row


@app.post("/products", response_model=Product, status_code=201)
def create_product(body: ProductCreate):
    created_at = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO products (name, description, price, stock, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (body.name, body.description, body.price, body.stock, created_at),
        )
        row = _get_or_404(conn, cur.lastrowid)
        return dict(row)


@app.get("/products", response_model=list[Product])
def list_products():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY id").fetchall()
        return [dict(r) for r in rows]


@app.get("/products/{product_id}", response_model=Product)
def get_product(product_id: int):
    with get_db() as conn:
        return dict(_get_or_404(conn, product_id))


@app.patch("/products/{product_id}", response_model=Product)
def update_product(product_id: int, body: ProductUpdate):
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    with get_db() as conn:
        _get_or_404(conn, product_id)
        if changes:
            assignments = ", ".join(f"{col} = ?" for col in changes)
            conn.execute(
                f"UPDATE products SET {assignments} WHERE id = ?",
                (*changes.values(), product_id),
            )
        return dict(_get_or_404(conn, product_id))


@app.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: int):
    with get_db() as conn:
        _get_or_404(conn, product_id)
        conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
    return Response(status_code=204)
