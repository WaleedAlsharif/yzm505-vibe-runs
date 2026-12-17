import csv
import io
import sqlite3
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator

from .auth import (
    _DUMMY_HASH,
    create_token,
    current_user_id,
    hash_password,
    is_admin,
    require_admin,
    verify_password,
)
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
    seller_id: Optional[int]


Username = Annotated[str, Field(strict=True, min_length=1, max_length=64)]
Password = Annotated[str, Field(strict=True, min_length=1, max_length=128)]


class Credentials(BaseModel):
    username: Username
    password: Password


class UserOut(BaseModel):
    id: int
    username: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


@app.post("/auth/register", response_model=UserOut, status_code=201)
def register(body: Credentials):
    pw_hash = hash_password(body.password)
    try:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                (body.username, pw_hash),
            )
            return {"id": cur.lastrowid, "username": body.username}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Username already taken")


@app.post("/auth/login", response_model=Token)
def login(body: Credentials):
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, password_hash FROM users WHERE username = ?", (body.username,)
        ).fetchone()
    ok = verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
    if row is None or not ok:
        raise HTTPException(
            status_code=401,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {"access_token": create_token(row["id"]), "token_type": "bearer"}


@app.get("/admin/users", response_model=list[UserOut])
def admin_list_users(_: int = Depends(require_admin)):
    with get_db() as conn:
        rows = conn.execute("SELECT id, username FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def _get_or_404(conn, product_id: int, archived: int = 0):
    row = conn.execute(
        "SELECT * FROM products WHERE id = ? AND archived = ?", (product_id, archived)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return row


def _get_owned(conn, product_id: int, user_id: int, archived: int = 0):
    row = _get_or_404(conn, product_id, archived)
    if row["seller_id"] != user_id and not is_admin(user_id):
        raise HTTPException(status_code=403, detail="Not the seller of this product")
    return row


def _get_editable(conn, product_id: int, user_id: int):
    row = _get_or_404(conn, product_id)
    if (
        row["seller_id"] != user_id
        and not is_admin(user_id)
        and conn.execute(
            "SELECT 1 FROM collaborators WHERE product_id = ? AND user_id = ?",
            (product_id, user_id),
        ).fetchone()
        is None
    ):
        raise HTTPException(status_code=403, detail="Not allowed to edit this product")
    return row


class CollaboratorAdd(BaseModel):
    username: Username


class CollaboratorOut(BaseModel):
    product_id: int
    user_id: int
    username: str


@app.post(
    "/products/{product_id}/collaborators",
    response_model=CollaboratorOut,
    status_code=201,
)
def add_collaborator(
    product_id: int, body: CollaboratorAdd, user_id: int = Depends(current_user_id)
):
    with get_db() as conn:
        product = _get_owned(conn, product_id, user_id)
        target = conn.execute(
            "SELECT id, username FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if target is None:
            raise HTTPException(status_code=404, detail="User not found")
        if target["id"] == product["seller_id"]:
            raise HTTPException(status_code=422, detail="Seller cannot be a collaborator")
        conn.execute(
            "INSERT OR IGNORE INTO collaborators (product_id, user_id) VALUES (?, ?)",
            (product_id, target["id"]),
        )
        return {
            "product_id": product_id,
            "user_id": target["id"],
            "username": target["username"],
        }


@app.post("/products", response_model=Product, status_code=201)
def create_product(body: ProductCreate, user_id: int = Depends(current_user_id)):
    created_at = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO products (name, description, price, stock, created_at, seller_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (body.name, body.description, body.price, body.stock, created_at, user_id),
        )
        row = _get_or_404(conn, cur.lastrowid)
        return dict(row)


@app.get("/products", response_model=list[Product])
def list_products(
    response: Response,
    q: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock: Optional[bool] = None,
    seller_id: Optional[int] = None,
    collaborating: bool = False,
    sort: Literal["price_asc", "price_desc", "newest"] = "newest",
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    authorization: Optional[str] = Header(default=None),
):
    where, params = ["archived = 0"], []
    if collaborating:
        me = current_user_id(authorization)
        where.append("id IN (SELECT product_id FROM collaborators WHERE user_id = ?)")
        params.append(me)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')")
        params += [f"%{escaped}%"] * 2
    if min_price is not None:
        where.append("price >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("price <= ?")
        params.append(max_price)
    if in_stock:
        where.append("stock > 0")
    if seller_id is not None:
        where.append("seller_id = ?")
        params.append(seller_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    order = {
        "price_asc": "price ASC, id DESC",
        "price_desc": "price DESC, id DESC",
        "newest": "created_at DESC, id DESC",
    }[sort]
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM products {clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM products {clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return [dict(r) for r in rows]


class OrderItemIn(BaseModel):
    product_id: Annotated[int, Field(strict=True)]
    quantity: Annotated[int, Field(strict=True, ge=1)]


class OrderCreate(BaseModel):
    items: Annotated[list[OrderItemIn], Field(min_length=1)]
    discount_code: Optional[Annotated[str, Field(strict=True)]] = None


class DiscountCreate(BaseModel):
    code: Annotated[str, Field(strict=True)]
    percent: Annotated[int, Field(strict=True, ge=1, le=90)]

    @field_validator("code")
    @classmethod
    def _strip_code(cls, v: str) -> str:
        v = v.strip()
        if not 1 <= len(v) <= 64:
            raise ValueError("code must be 1 to 64 characters after trimming")
        return v


class DiscountOut(BaseModel):
    code: str
    percent: int


@app.post("/discounts", response_model=DiscountOut, status_code=201)
def create_discount(body: DiscountCreate, _: int = Depends(require_admin)):
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO discounts (code, percent) VALUES (?, ?)",
                (body.code, body.percent),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Discount code already exists")
    return {"code": body.code, "percent": body.percent}


def _money(d: Decimal) -> Decimal:
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class OrderItemOut(BaseModel):
    product_id: int
    quantity: int
    unit_price: float


class Order(BaseModel):
    id: int
    items: list[OrderItemOut]
    subtotal: float
    discount: float
    tax: float
    total: float
    status: str
    created_at: str


def _load_order(conn, row) -> dict:
    items = conn.execute(
        "SELECT product_id, quantity, unit_price FROM order_items WHERE order_id = ? ORDER BY id",
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "items": [dict(i) for i in items],
        "subtotal": row["total"] if row["subtotal"] is None else row["subtotal"],
        "discount": row["discount"],
        "tax": row["tax"],
        "total": row["total"],
        "status": row["status"],
        "created_at": row["created_at"],
    }


@app.post("/orders", response_model=Order, status_code=201)
def create_order(body: OrderCreate, user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        prices = {}
        for item in body.items:
            if item.product_id in prices:
                continue
            row = conn.execute(
                "SELECT price FROM products WHERE id = ? AND archived = 0",
                (item.product_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(
                    status_code=422, detail=f"Unknown product {item.product_id}"
                )
            prices[item.product_id] = row["price"]

        percent = 0
        if body.discount_code is not None:
            drow = conn.execute(
                "SELECT percent FROM discounts WHERE code = ?", (body.discount_code.strip(),)
            ).fetchone()
            if drow is None:
                raise HTTPException(status_code=422, detail="Unknown discount code")
            percent = drow["percent"]

        for item in body.items:
            cur = conn.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ? AND archived = 0",
                (item.quantity, item.product_id, item.quantity),
            )
            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"Insufficient stock for product {item.product_id}",
                )

        subtotal = _money(
            sum(Decimal(repr(prices[i.product_id])) * i.quantity for i in body.items)
        )
        discount = _money(subtotal * percent / 100)
        tax = _money((subtotal - discount) * Decimal("0.18"))
        total = subtotal - discount + tax
        created_at = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO orders (user_id, subtotal, discount, tax, total, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'placed', ?)",
            (user_id, float(subtotal), float(discount), float(tax), float(total), created_at),
        )
        order_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO order_items (order_id, product_id, quantity, unit_price) "
            "VALUES (?, ?, ?, ?)",
            [(order_id, i.product_id, i.quantity, prices[i.product_id]) for i in body.items],
        )
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return _load_order(conn, row)


@app.get("/orders", response_model=list[Order])
def list_orders(user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (user_id,)
        ).fetchall()
        return [_load_order(conn, r) for r in rows]


@app.get("/orders/export.csv")
def export_orders_csv(user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["id", "created_at", "subtotal", "discount", "tax", "total"])
    for r in rows:
        subtotal = r["total"] if r["subtotal"] is None else r["subtotal"]
        writer.writerow(
            [
                r["id"],
                r["created_at"],
                f"{subtotal:.2f}",
                f"{r['discount']:.2f}",
                f"{r['tax']:.2f}",
                f"{r['total']:.2f}",
            ]
        )
    return Response(content=buf.getvalue(), media_type="text/csv")


class Stats(BaseModel):
    products: int
    units_sold: int
    revenue: float


@app.get("/stats", response_model=Stats)
def stats(user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        products = conn.execute(
            "SELECT COUNT(*) FROM products WHERE seller_id = ? AND archived = 0",
            (user_id,),
        ).fetchone()[0]
        lines = conn.execute(
            "SELECT oi.quantity, oi.unit_price FROM order_items oi "
            "JOIN products p ON p.id = oi.product_id WHERE p.seller_id = ?",
            (user_id,),
        ).fetchall()
    units = sum(l["quantity"] for l in lines)
    revenue = _money(
        sum((Decimal(repr(l["unit_price"])) * l["quantity"] for l in lines), Decimal(0))
    )
    return {"products": products, "units_sold": units, "revenue": float(revenue)}


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found")
        return _load_order(conn, row)


@app.get("/products/archived", response_model=list[Product])
def list_archived_products(user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM products WHERE archived = 1 AND seller_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/products/{product_id}/restore", response_model=Product)
def restore_product(product_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        _get_owned(conn, product_id, user_id, archived=1)
        conn.execute("UPDATE products SET archived = 0 WHERE id = ?", (product_id,))
        return dict(_get_or_404(conn, product_id))


@app.get("/products/{product_id}", response_model=Product)
def get_product(product_id: int):
    with get_db() as conn:
        return dict(_get_or_404(conn, product_id))


@app.patch("/products/{product_id}", response_model=Product)
def update_product(
    product_id: int, body: ProductUpdate, user_id: int = Depends(current_user_id)
):
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    with get_db() as conn:
        _get_editable(conn, product_id, user_id)
        if changes:
            assignments = ", ".join(f"{col} = ?" for col in changes)
            conn.execute(
                f"UPDATE products SET {assignments} WHERE id = ?",
                (*changes.values(), product_id),
            )
        return dict(_get_or_404(conn, product_id))


@app.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as conn:
        _get_owned(conn, product_id, user_id)
        conn.execute("UPDATE products SET archived = 1 WHERE id = ?", (product_id,))
    return Response(status_code=204)
