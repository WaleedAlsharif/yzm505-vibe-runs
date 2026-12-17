import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buildings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    "end" TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_room ON bookings(room_id, start, "end");
CREATE TABLE IF NOT EXISTS attendees (
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (booking_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_attendees_user ON attendees(user_id);
"""


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    return url[len(prefix):] if url.startswith(prefix) else url


@contextmanager
def connect():
    """Yields a connection inside one write transaction; commits, or rolls back on error."""
    conn = sqlite3.connect(_db_path(), isolation_level=None, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        # Databases created before accounts existed lack bookings.user_id; those old rows stay ownerless.
        if not any(c["name"] == "user_id" for c in conn.execute("PRAGMA table_info(bookings)")):
            conn.execute("ALTER TABLE bookings ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(user_id)")
        if not any(c["name"] == "building_id" for c in conn.execute("PRAGMA table_info(rooms)")):
            conn.execute("ALTER TABLE rooms ADD COLUMN building_id INTEGER REFERENCES buildings(id)")
        if not any(c["name"] == "status" for c in conn.execute("PRAGMA table_info(bookings)")):
            conn.execute("ALTER TABLE bookings ADD COLUMN status TEXT NOT NULL DEFAULT 'confirmed'")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rooms_building ON rooms(building_id)")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()
