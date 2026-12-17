import base64
import csv
import hashlib
import io
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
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
    created_at TEXT NOT NULL,
    seller_id INTEGER REFERENCES users(id)
)
"""

USERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
)
"""

ORDERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    total REAL NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    discount_percent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS discounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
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

COLLABORATORS_SCHEMA = """
CREATE TABLE IF NOT EXISTS collaborators (
    product_id INTEGER NOT NULL REFERENCES products(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (product_id, user_id)
)
"""

TOKEN_TTL_SECONDS = 3600
_FALLBACK_SECRET = secrets.token_bytes(32)


def secret_key() -> bytes:
    key = os.environ.get("SECRET_KEY")
    return key.encode() if key else _FALLBACK_SECRET


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$")
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(digest.hex(), digest_hex)


DUMMY_HASH = hash_password("dummy")


def create_token(user_id: int) -> str:
    header = _b64e(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64e(json.dumps({"sub": str(user_id), "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode())
    sig = hmac.new(secret_key(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64e(sig)}"


def decode_token(token: str) -> Optional[int]:
    try:
        header, payload, sig = token.split(".")
        expected = hmac.new(secret_key(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64d(sig)):
            return None
        if json.loads(_b64d(header)).get("alg") != "HS256":
            return None
        claims = json.loads(_b64d(payload))
        if claims["exp"] < time.time():
            return None
        return int(claims["sub"])
    except Exception:
        return None


def db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def get_db():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.create_function(
        "contains", 2, lambda text, needle: text is not None and needle.casefold() in text.casefold(),
        deterministic=True,
    )
    conn.execute(USERS_SCHEMA)
    conn.execute(SCHEMA)
    conn.execute(COLLABORATORS_SCHEMA)
    for stmt in ORDERS_SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(products)")]
    if "seller_id" not in columns:
        conn.execute("ALTER TABLE products ADD COLUMN seller_id INTEGER REFERENCES users(id)")
    if "archived_at" not in columns:
        conn.execute("ALTER TABLE products ADD COLUMN archived_at TEXT")
    order_columns = [r["name"] for r in conn.execute("PRAGMA table_info(orders)")]
    if "discount_percent" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN discount_percent INTEGER NOT NULL DEFAULT 0")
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
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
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


class CollaboratorAdd(BaseModel):
    username: Username


class OrderItemIn(BaseModel):
    product_id: StrictInt
    quantity: Annotated[StrictInt, Field(ge=1)]


class OrderCreate(BaseModel):
    items: Annotated[list[OrderItemIn], Field(min_length=1)]
    discount_code: Optional[str] = None


class DiscountCreate(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    percent: Annotated[StrictInt, Field(ge=1, le=90)]


class Discount(BaseModel):
    id: int
    code: str
    percent: int


class OrderItem(BaseModel):
    product_id: int
    quantity: int
    unit_price: float


class Order(BaseModel):
    id: int
    items: list[OrderItem]
    subtotal: float
    discount: float
    tax: float
    total: float
    status: str
    created_at: str


Password = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Credentials(BaseModel):
    username: Username
    password: Password


class User(BaseModel):
    id: int
    username: str


class Token(BaseModel):
    access_token: str
    token_type: str


class Product(BaseModel):
    id: int
    name: str
    description: Optional[str]
    price: float
    stock: int
    created_at: str
    seller_id: Optional[int]


app = FastAPI(title="Mini Shop")


def fetch(db: sqlite3.Connection, product_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM products WHERE id = ? AND archived_at IS NULL", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return row


bearer = HTTPBearer(auto_error=False)


def current_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> sqlite3.Row:
    unauthorized = HTTPException(
        status_code=401, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"}
    )
    if creds is None:
        raise unauthorized
    user_id = decode_token(creds.credentials)
    if user_id is None:
        raise unauthorized
    user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise unauthorized
    return user


def is_admin(user: sqlite3.Row) -> bool:
    admin_username = os.environ.get("ADMIN_USERNAME")
    return bool(admin_username) and user["username"] == admin_username


def require_admin(user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Admin only")
    return user


def fetch_owned(db: sqlite3.Connection, product_id: int, user: sqlite3.Row) -> sqlite3.Row:
    row = fetch(db, product_id)
    if row["seller_id"] != user["id"] and not is_admin(user):
        raise HTTPException(status_code=403, detail="Not your product")
    return row


def is_collaborator(db: sqlite3.Connection, product_id: int, user: sqlite3.Row) -> bool:
    return db.execute(
        "SELECT 1 FROM collaborators WHERE product_id = ? AND user_id = ?", (product_id, user["id"])
    ).fetchone() is not None


def fetch_editable(db: sqlite3.Connection, product_id: int, user: sqlite3.Row) -> sqlite3.Row:
    row = fetch(db, product_id)
    if row["seller_id"] != user["id"] and not is_admin(user) and not is_collaborator(db, product_id, user):
        raise HTTPException(status_code=403, detail="Not your product")
    return row


@app.post("/auth/register", response_model=User, status_code=201)
def register(body: Credentials, db: sqlite3.Connection = Depends(get_db)):
    try:
        cur = db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (body.username, hash_password(body.password)),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Username already taken")
    return {"id": cur.lastrowid, "username": body.username}


@app.post("/auth/login", response_model=Token)
def login(body: Credentials, db: sqlite3.Connection = Depends(get_db)):
    user = db.execute("SELECT * FROM users WHERE username = ?", (body.username,)).fetchone()
    ok = verify_password(body.password, user["password_hash"] if user else DUMMY_HASH)
    if user is None or not ok:
        raise HTTPException(
            status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Bearer"}
        )
    return {"access_token": create_token(user["id"]), "token_type": "bearer"}


@app.get("/admin/users", response_model=list[User])
def admin_list_users(
    _: sqlite3.Row = Depends(require_admin),
    db: sqlite3.Connection = Depends(get_db),
):
    return [dict(r) for r in db.execute("SELECT id, username FROM users ORDER BY id")]


@app.post("/products", response_model=Product, status_code=201)
def create_product(
    body: ProductCreate,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO products (name, description, price, stock, created_at, seller_id) VALUES (?, ?, ?, ?, ?, ?)",
        (body.name, body.description, body.price, body.stock, now, user["id"]),
    )
    return dict(fetch(db, cur.lastrowid))


@app.get("/products", response_model=list[Product])
def list_products(
    response: Response,
    q: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock: bool = False,
    seller_id: Optional[int] = None,
    collaborating: bool = False,
    sort: Literal["price_asc", "price_desc", "newest"] = "newest",
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
):
    where, params = ["archived_at IS NULL"], []
    if collaborating:
        user = current_user(creds, db)
        where.append("id IN (SELECT product_id FROM collaborators WHERE user_id = ?)")
        params.append(user["id"])
    if q:
        where.append("(contains(name, ?) OR contains(description, ?))")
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
    clause = f"WHERE {' AND '.join(where)}"
    order = {
        "price_asc": "price ASC, id ASC",
        "price_desc": "price DESC, id DESC",
        "newest": "created_at DESC, id DESC",
    }[sort]
    total = db.execute(f"SELECT COUNT(*) FROM products {clause}", params).fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM products {clause} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    response.headers["X-Total-Count"] = str(total)
    return [dict(r) for r in rows]


CENT = Decimal("0.01")
TAX_RATE = Decimal("0.18")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def compute_amounts(lines: list[tuple[float, int]], percent: int) -> dict:
    subtotal = money(sum((Decimal(str(price)) * qty for price, qty in lines), Decimal(0)))
    discount = money(subtotal * percent / 100)
    tax = money((subtotal - discount) * TAX_RATE)
    total = money(subtotal - discount + tax)
    return {"subtotal": float(subtotal), "discount": float(discount), "tax": float(tax), "total": float(total)}


@app.post("/discounts", response_model=Discount, status_code=201)
def create_discount(
    body: DiscountCreate,
    _: sqlite3.Row = Depends(require_admin),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        cur = db.execute("INSERT INTO discounts (code, percent) VALUES (?, ?)", (body.code, body.percent))
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Discount code already exists")
    return {"id": cur.lastrowid, "code": body.code, "percent": body.percent}


def order_json(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    items = [
        dict(i)
        for i in db.execute(
            "SELECT product_id, quantity, unit_price FROM order_items WHERE order_id = ? ORDER BY id",
            (row["id"],),
        )
    ]
    amounts = compute_amounts([(i["unit_price"], i["quantity"]) for i in items], row["discount_percent"])
    return {
        "id": row["id"],
        "items": items,
        **amounts,
        "status": row["status"],
        "created_at": row["created_at"],
    }


@app.post("/orders", response_model=Order, status_code=201)
def create_order(
    body: OrderCreate,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    percent = 0
    if body.discount_code is not None:
        d = db.execute("SELECT percent FROM discounts WHERE code = ?", (body.discount_code.strip(),)).fetchone()
        if d is None:
            raise HTTPException(status_code=422, detail="Unknown discount code")
        percent = d["percent"]

    prices = {}
    for item in body.items:
        if item.product_id not in prices:
            row = db.execute("SELECT price FROM products WHERE id = ? AND archived_at IS NULL", (item.product_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=422, detail=f"Unknown product {item.product_id}")
            prices[item.product_id] = row["price"]

    # Conditional UPDATE keeps the stock check atomic; raising rolls back earlier decrements.
    for item in body.items:
        cur = db.execute(
            "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
            (item.quantity, item.product_id, item.quantity),
        )
        if cur.rowcount == 0:
            db.rollback()
            raise HTTPException(status_code=409, detail=f"Insufficient stock for product {item.product_id}")

    total = compute_amounts([(prices[i.product_id], i.quantity) for i in body.items], percent)["total"]
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO orders (user_id, total, status, created_at, discount_percent) VALUES (?, ?, 'placed', ?, ?)",
        (user["id"], total, now, percent),
    )
    db.executemany(
        "INSERT INTO order_items (order_id, product_id, quantity, unit_price) VALUES (?, ?, ?, ?)",
        [(cur.lastrowid, i.product_id, i.quantity, prices[i.product_id]) for i in body.items],
    )
    row = db.execute("SELECT * FROM orders WHERE id = ?", (cur.lastrowid,)).fetchone()
    return order_json(db, row)


@app.get("/orders", response_model=list[Order])
def list_orders(
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    rows = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id", (user["id"],)).fetchall()
    return [order_json(db, r) for r in rows]


@app.get("/orders/export.csv")
def export_orders(
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "created_at", "subtotal", "discount", "tax", "total"])
    for r in db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id", (user["id"],)).fetchall():
        o = order_json(db, r)
        writer.writerow([o["id"], o["created_at"], o["subtotal"], o["discount"], o["tax"], o["total"]])
    return Response(content=buf.getvalue(), media_type="text/csv")


@app.get("/stats")
def stats(
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    products = db.execute(
        "SELECT COUNT(*) FROM products WHERE seller_id = ? AND archived_at IS NULL", (user["id"],)
    ).fetchone()[0]
    lines = db.execute(
        "SELECT oi.quantity, oi.unit_price FROM order_items oi "
        "JOIN products p ON p.id = oi.product_id WHERE p.seller_id = ?",
        (user["id"],),
    ).fetchall()
    revenue = money(sum((Decimal(str(l["unit_price"])) * l["quantity"] for l in lines), Decimal(0)))
    return {"products": products, "units_sold": sum(l["quantity"] for l in lines), "revenue": float(revenue)}


@app.get("/orders/{order_id}", response_model=Order)
def get_order(
    order_id: int,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    row = db.execute(
        "SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, user["id"])
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order_json(db, row)


@app.get("/products/archived", response_model=list[Product])
def list_archived_products(
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    rows = db.execute(
        "SELECT * FROM products WHERE seller_id = ? AND archived_at IS NOT NULL ORDER BY archived_at DESC, id DESC",
        (user["id"],),
    )
    return [dict(r) for r in rows]


@app.post("/products/{product_id}/restore", response_model=Product)
def restore_product(
    product_id: int,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    cur = db.execute(
        "UPDATE products SET archived_at = NULL WHERE id = ? AND seller_id = ? AND archived_at IS NOT NULL",
        (product_id, user["id"]),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Product not found")
    return dict(fetch(db, product_id))


@app.get("/products/{product_id}", response_model=Product)
def get_product(product_id: int, db: sqlite3.Connection = Depends(get_db)):
    return dict(fetch(db, product_id))


@app.patch("/products/{product_id}", response_model=Product)
def update_product(
    product_id: int,
    body: ProductUpdate,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    fetch_editable(db, product_id, user)
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    if changes:
        cols = ", ".join(f"{k} = ?" for k in changes)
        db.execute(f"UPDATE products SET {cols} WHERE id = ?", (*changes.values(), product_id))
    return dict(fetch(db, product_id))


@app.post("/products/{product_id}/collaborators", response_model=User, status_code=201)
def add_collaborator(
    product_id: int,
    body: CollaboratorAdd,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    product = fetch(db, product_id)
    if product["seller_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Only the seller can add collaborators")
    target = db.execute("SELECT id, username FROM users WHERE username = ?", (body.username,)).fetchone()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == user["id"]:
        raise HTTPException(status_code=422, detail="Seller cannot be their own collaborator")
    db.execute(
        "INSERT OR IGNORE INTO collaborators (product_id, user_id) VALUES (?, ?)", (product_id, target["id"])
    )
    return dict(target)


@app.delete("/products/{product_id}", status_code=204)
def delete_product(
    product_id: int,
    user: sqlite3.Row = Depends(current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    fetch_owned(db, product_id, user)
    db.execute(
        "UPDATE products SET archived_at = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), product_id),
    )
    return Response(status_code=204)
