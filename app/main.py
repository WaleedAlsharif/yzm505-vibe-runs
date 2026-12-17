from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from .db import get_db

app = FastAPI(title="Mini Shop API")


class ProductCreate(BaseModel):
    name: str = Field(min_length=1)
    description: Optional[str] = None
    price: float = Field(ge=0)
    stock: int = Field(ge=0)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("name must not be blank")
        return v


class ProductUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1)
    description: Optional[str] = None
    price: Optional[float] = Field(default=None, ge=0)
    stock: Optional[int] = Field(default=None, ge=0)

    @field_validator("name", "price", "stock", mode="before")
    @classmethod
    def _not_null(cls, v, info):
        if v is None:
            raise ValueError(f"{info.field_name} must not be null")
        return v

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("name must not be blank")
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
