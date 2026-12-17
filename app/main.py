import csv
import hashlib
import hmac
import io
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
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
    created_at TEXT NOT NULL,
    seller_id INTEGER REFERENCES users(id),
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collaborators (
    product_id INTEGER NOT NULL REFERENCES products(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (product_id, user_id)
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    total REAL NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    subtotal REAL NOT NULL DEFAULT 0,
    discount REAL NOT NULL DEFAULT 0,
    tax REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS discounts (
    code TEXT PRIMARY KEY,
    percent INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    product_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price REAL NOT NULL
);
"""

TOKEN_TTL = timedelta(hours=24)


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def _contains_ci(text: Optional[str], needle: str) -> bool:
    return text is not None and needle.casefold() in text.casefold()


def connect() -> sqlite3.Connection:
    path = _db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.create_function("contains_ci", 2, _contains_ci, deterministic=True)
    conn.executescript(SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(products)")}
    if "seller_id" not in cols:
        conn.execute("ALTER TABLE products ADD COLUMN seller_id INTEGER REFERENCES users(id)")
        conn.commit()
    if "archived_at" not in cols:
        conn.execute("ALTER TABLE products ADD COLUMN archived_at TEXT")
        conn.commit()
    order_cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
    if "subtotal" not in order_cols:
        for col in ("subtotal", "discount", "tax"):
            conn.execute(f"ALTER TABLE orders ADD COLUMN {col} REAL NOT NULL DEFAULT 0")
        conn.execute("UPDATE orders SET subtotal = total")
        conn.commit()
    return conn


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$")
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(digest, bytes.fromhex(digest_hex))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


bearer = HTTPBearer(auto_error=False)


def current_user_id(creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> int:
    unauthorized = HTTPException(
        status_code=401,
        detail="Invalid or missing token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if creds is None or creds.scheme.lower() != "bearer":
        raise unauthorized
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT user_id, expires_at FROM tokens WHERE token_hash = ?",
            (_token_hash(creds.credentials),),
        ).fetchone()
    if row is None or datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
        raise unauthorized
    return row["user_id"]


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


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class UserOut(BaseModel):
    id: int
    username: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class Product(BaseModel):
    id: int
    name: str
    description: Optional[str]
    price: float
    stock: int
    created_at: datetime
    seller_id: Optional[int]


class OrderItemIn(BaseModel):
    product_id: StrictInt
    quantity: Annotated[StrictInt, Field(ge=1)]


class OrderCreate(BaseModel):
    items: Annotated[list[OrderItemIn], Field(min_length=1)]
    discount_code: Optional[str] = None


class DiscountCreate(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    percent: Annotated[StrictInt, Field(ge=1, le=90)]


class DiscountOut(BaseModel):
    code: str
    percent: int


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
    created_at: datetime


def _order_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    items = conn.execute(
        "SELECT product_id, quantity, unit_price FROM order_items WHERE order_id = ? ORDER BY id",
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "items": [dict(i) for i in items],
        "subtotal": row["subtotal"],
        "discount": row["discount"],
        "tax": row["tax"],
        "total": row["total"],
        "status": row["status"],
        "created_at": row["created_at"],
    }


def _is_admin(conn: sqlite3.Connection, user_id: int) -> bool:
    admin = os.environ.get("ADMIN_USERNAME")
    if not admin:
        return False
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and row["username"] == admin


def _get(
    conn: sqlite3.Connection,
    product_id: int,
    owner_id: Optional[int] = None,
    archived: bool = False,
    allow_collaborator: bool = False,
) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None or (row["archived_at"] is not None) != archived:
        raise HTTPException(status_code=404, detail="Product not found")
    if (
        owner_id is not None
        and row["seller_id"] != owner_id
        and not _is_admin(conn, owner_id)
        and not (allow_collaborator and _is_collaborator(conn, product_id, owner_id))
    ):
        raise HTTPException(status_code=403, detail="Not your product")
    return row


def _is_collaborator(conn: sqlite3.Connection, product_id: int, user_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM collaborators WHERE product_id = ? AND user_id = ?",
            (product_id, user_id),
        ).fetchone()
        is not None
    )


@app.get("/admin/users", response_model=list[UserOut])
def admin_list_users(user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        if not _is_admin(conn, user_id):
            raise HTTPException(status_code=403, detail="Admin only")
        rows = conn.execute("SELECT id, username FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@app.post("/discounts", response_model=DiscountOut, status_code=201)
def create_discount(body: DiscountCreate, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        if not _is_admin(conn, user_id):
            raise HTTPException(status_code=403, detail="Admin only")
        try:
            conn.execute(
                "INSERT INTO discounts (code, percent) VALUES (?, ?)", (body.code, body.percent)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="Discount code already exists")
        conn.commit()
        return {"code": body.code, "percent": body.percent}


@app.post("/auth/register", response_model=UserOut, status_code=201)
def register(body: Credentials):
    with closing(connect()) as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                (body.username, _hash_password(body.password)),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="Username already taken")
        conn.commit()
        return {"id": cur.lastrowid, "username": body.username}


@app.post("/auth/login", response_model=Token)
def login(body: Credentials):
    with closing(connect()) as conn:
        user = conn.execute(
            "SELECT id, password_hash FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if user is None or not _verify_password(body.password, user["password_hash"]):
            raise HTTPException(
                status_code=401,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + TOKEN_TTL).isoformat()
        conn.execute(
            "INSERT INTO tokens (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (_token_hash(token), user["id"], expires),
        )
        conn.execute(
            "DELETE FROM tokens WHERE expires_at <= ?", (datetime.now(timezone.utc).isoformat(),)
        )
        conn.commit()
        return {"access_token": token, "token_type": "bearer"}


@app.post("/products", response_model=Product, status_code=201)
def create_product(body: ProductCreate, user_id: int = Depends(current_user_id)):
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect()) as conn:
        cur = conn.execute(
            "INSERT INTO products (name, description, price, stock, created_at, seller_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (body.name, body.description, body.price, body.stock, now, user_id),
        )
        conn.commit()
        return dict(_get(conn, cur.lastrowid))


@app.get("/products", response_model=list[Product])
def list_products(
    response: Response,
    q: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock: Optional[bool] = None,
    seller_id: Optional[int] = None,
    collaborating: bool = False,
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    sort: Literal["price_asc", "price_desc", "newest"] = "newest",
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    where, params = ["archived_at IS NULL"], []
    if q:
        where.append("(contains_ci(name, ?) OR contains_ci(description, ?))")
        params += [q, q]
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
    if collaborating:
        me = current_user_id(creds)
        where.append("id IN (SELECT product_id FROM collaborators WHERE user_id = ?)")
        params.append(me)
    clause = f" WHERE {' AND '.join(where)}"
    order = {
        "price_asc": "price ASC, id ASC",
        "price_desc": "price DESC, id ASC",
        "newest": "created_at DESC, id DESC",
    }[sort]
    with closing(connect()) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM products{clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM products{clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return [dict(r) for r in rows]


@app.get("/products/archived", response_model=list[Product])
def list_archived_products(user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM products WHERE seller_id = ? AND archived_at IS NOT NULL "
            "ORDER BY archived_at DESC, id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/products/{product_id}/restore", response_model=Product)
def restore_product(product_id: int, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        _get(conn, product_id, user_id, archived=True)
        conn.execute("UPDATE products SET archived_at = NULL WHERE id = ?", (product_id,))
        conn.commit()
        return dict(_get(conn, product_id))


@app.get("/products/{product_id}", response_model=Product)
def get_product(product_id: int):
    with closing(connect()) as conn:
        return dict(_get(conn, product_id))


@app.patch("/products/{product_id}", response_model=Product)
def update_product(
    product_id: int, body: ProductUpdate, user_id: int = Depends(current_user_id)
):
    changes = {f: getattr(body, f) for f in body.model_fields_set}
    with closing(connect()) as conn:
        _get(conn, product_id, user_id, allow_collaborator=True)
        if changes:
            cols = ", ".join(f"{c} = ?" for c in changes)
            conn.execute(
                f"UPDATE products SET {cols} WHERE id = ?",
                (*changes.values(), product_id),
            )
            conn.commit()
        return dict(_get(conn, product_id))


class CollaboratorAdd(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]


@app.post("/products/{product_id}/collaborators", response_model=UserOut, status_code=201)
def add_collaborator(
    product_id: int, body: CollaboratorAdd, user_id: int = Depends(current_user_id)
):
    with closing(connect()) as conn:
        _get(conn, product_id, user_id)
        user = conn.execute(
            "SELECT id, username FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "INSERT OR IGNORE INTO collaborators (product_id, user_id) VALUES (?, ?)",
            (product_id, user["id"]),
        )
        conn.commit()
        return dict(user)


@app.post("/orders", response_model=Order, status_code=201)
def create_order(body: OrderCreate, user_id: int = Depends(current_user_id)):
    wanted: dict[int, int] = {}
    for it in body.items:
        wanted[it.product_id] = wanted.get(it.product_id, 0) + it.quantity
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            percent = 0
            if body.discount_code is not None:
                d = conn.execute(
                    "SELECT percent FROM discounts WHERE code = ?", (body.discount_code.strip(),)
                ).fetchone()
                if d is None:
                    raise HTTPException(status_code=422, detail="Unknown discount code")
                percent = d["percent"]
            prices = {}
            for pid in wanted:
                row = conn.execute("SELECT price FROM products WHERE id = ? AND archived_at IS NULL", (pid,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=422, detail=f"Unknown product {pid}")
                prices[pid] = row["price"]
            for pid, qty in wanted.items():
                cur = conn.execute(
                    "UPDATE products SET stock = stock - ? "
                    "WHERE id = ? AND stock >= ? AND archived_at IS NULL",
                    (qty, pid, qty),
                )
                if cur.rowcount != 1:
                    raise HTTPException(status_code=409, detail=f"Insufficient stock for product {pid}")
            subtotal = _money(sum((Decimal(str(prices[p])) * q for p, q in wanted.items()), Decimal(0)))
            discount = _money(subtotal * percent / 100)
            tax = _money((subtotal - discount) * Decimal("0.18"))
            total = subtotal - discount + tax
            cur = conn.execute(
                "INSERT INTO orders (user_id, subtotal, discount, tax, total, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'placed', ?)",
                (user_id, float(subtotal), float(discount), float(tax), float(total), now),
            )
            order_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO order_items (order_id, product_id, quantity, unit_price) "
                "VALUES (?, ?, ?, ?)",
                [(order_id, p, q, prices[p]) for p, q in wanted.items()],
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return _order_out(conn, conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())


@app.get("/orders", response_model=list[Order])
def list_orders(user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (user_id,)
        ).fetchall()
        return [_order_out(conn, r) for r in rows]


@app.get("/orders/export.csv")
def export_orders(user_id: int = Depends(current_user_id)):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["id", "created_at", "subtotal", "discount", "tax", "total"])
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT id, created_at, subtotal, discount, tax, total FROM orders "
            "WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
    for r in rows:
        writer.writerow(
            [r["id"], r["created_at"], *(f"{r[c]:.2f}" for c in ("subtotal", "discount", "tax", "total"))]
        )
    return Response(content=buf.getvalue(), media_type="text/csv")


class Stats(BaseModel):
    products: int
    units_sold: int
    revenue: float


@app.get("/stats", response_model=Stats)
def stats(user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        products = conn.execute(
            "SELECT COUNT(*) FROM products WHERE seller_id = ? AND archived_at IS NULL",
            (user_id,),
        ).fetchone()[0]
        lines = conn.execute(
            "SELECT oi.quantity, oi.unit_price FROM order_items oi "
            "JOIN products p ON p.id = oi.product_id WHERE p.seller_id = ?",
            (user_id,),
        ).fetchall()
    units = sum(l["quantity"] for l in lines)
    revenue = _money(sum((Decimal(str(l["unit_price"])) * l["quantity"] for l in lines), Decimal(0)))
    return {"products": products, "units_sold": units, "revenue": float(revenue)}


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: int, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found")
        return _order_out(conn, row)


@app.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: int, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _get(conn, product_id, user_id)
            conn.execute(
                "UPDATE products SET archived_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), product_id),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return Response(status_code=204)
