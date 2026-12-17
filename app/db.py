import os
import sqlite3
import threading
from contextlib import contextmanager
from urllib.parse import unquote, urlparse

DEFAULT_URL = "sqlite:///./app.db"

_memory_conn: sqlite3.Connection | None = None
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    price REAL NOT NULL,
    stock INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    seller_id INTEGER REFERENCES users(id),
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    total REAL NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    subtotal REAL,
    discount REAL NOT NULL DEFAULT 0,
    tax REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS discounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    percent INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS collaborators (
    product_id INTEGER NOT NULL REFERENCES products(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (product_id, user_id)
);
CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    product_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price REAL NOT NULL
);
"""


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL") or DEFAULT_URL
    parsed = urlparse(url)
    if parsed.scheme != "sqlite":
        raise ValueError(f"Unsupported DATABASE_URL: {url}")
    path = unquote(url[len("sqlite:///"):]) if url.startswith("sqlite:///") else ""
    return path or ":memory:"


def _connect() -> sqlite3.Connection:
    global _memory_conn
    path = _db_path()
    if path == ":memory:":
        with _lock:
            if _memory_conn is None:
                _memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                _memory_conn.row_factory = sqlite3.Row
            return _memory_conn
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def get_db():
    conn = _connect()
    is_memory = conn is _memory_conn
    try:
        with _lock if is_memory else _NullLock():
            conn.executescript(SCHEMA)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(products)")}
            if "seller_id" not in cols:
                conn.execute("ALTER TABLE products ADD COLUMN seller_id INTEGER REFERENCES users(id)")
            if "archived" not in cols:
                conn.execute("ALTER TABLE products ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            order_cols ={r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
            for col, ddl in (
                ("subtotal", "REAL"),
                ("discount", "REAL NOT NULL DEFAULT 0"),
                ("tax", "REAL NOT NULL DEFAULT 0"),
            ):
                if col not in order_cols:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
            yield conn
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if not is_memory:
            conn.close()


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
