import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Annotated, Iterator

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, StringConstraints, field_validator

app = FastAPI(title="Room Booking API")

SCHEMA = """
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
"""


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):] or ":memory:"


_memory_conn: sqlite3.Connection | None = None


def _connect() -> sqlite3.Connection:
    global _memory_conn
    path = _db_path()
    if path == ":memory:":
        if _memory_conn is None:
            _memory_conn = sqlite3.connect(
                ":memory:", check_same_thread=False, isolation_level=None
            )
            _memory_conn.row_factory = sqlite3.Row
            _memory_conn.execute("PRAGMA foreign_keys = ON")
            _memory_conn.executescript(SCHEMA)
        return _memory_conn
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def get_db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        if conn is not _memory_conn:
            conn.close()


# ---------- helpers ----------

def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt(dt: datetime) -> str:
    # Fixed-width format so string comparison matches chronological order.
    return to_utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%f")


def parse(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------- models ----------

RoomName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
BookingTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MAX_DURATION = timedelta(hours=8)


class RoomIn(BaseModel):
    name: RoomName
    capacity: int = Field(ge=1, le=500)


class RoomPatch(BaseModel):
    name: RoomName | None = None
    capacity: int | None = Field(default=None, ge=1, le=500)


class Room(BaseModel):
    id: int
    name: str
    capacity: int


class BookingIn(BaseModel):
    room_id: int
    title: BookingTitle
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return to_utc(v)


class BookingPatch(BaseModel):
    title: BookingTitle | None = None
    start: datetime | None = None
    end: datetime | None = None

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return to_utc(v) if v is not None else None


class Booking(BaseModel):
    id: int
    room_id: int
    title: str
    start: datetime
    end: datetime
    created_at: datetime


def booking_out(row: sqlite3.Row) -> Booking:
    return Booking(
        id=row["id"],
        room_id=row["room_id"],
        title=row["title"],
        start=parse(row["start"]),
        end=parse(row["end"]),
        created_at=parse(row["created_at"]),
    )


def room_out(row: sqlite3.Row) -> Room:
    return Room(id=row["id"], name=row["name"], capacity=row["capacity"])


def reject_nulls(patch: BaseModel) -> dict:
    data = patch.model_dump(exclude_unset=True)
    for k, v in data.items():
        if v is None:
            raise HTTPException(422, f"{k} must not be null")
    return data


def check_unique_name(conn, name: str, exclude_id: int | None):
    row = conn.execute(
        "SELECT id FROM rooms WHERE name = ? AND id != ?",
        (name, exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row:
        raise HTTPException(409, "A room with that name already exists")


def check_slot(conn, room_id: int, start: datetime, end: datetime, exclude_id: int | None):
    if end <= start:
        raise HTTPException(422, "end must be after start")
    if end - start > MAX_DURATION:
        raise HTTPException(422, "booking must not last more than 8 hours")
    row = conn.execute(
        'SELECT id FROM bookings WHERE room_id = ? AND start < ? AND "end" > ? AND id != ?',
        (room_id, fmt(end), fmt(start), exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row:
        raise HTTPException(409, "Room is already booked for that time slot")


# ---------- rooms ----------

@app.post("/rooms", response_model=Room, status_code=201)
def create_room(body: RoomIn, conn: sqlite3.Connection = Depends(get_db)):
    conn.execute("BEGIN IMMEDIATE")
    try:
        check_unique_name(conn, body.name, None)
        cur = conn.execute(
            "INSERT INTO rooms (name, capacity) VALUES (?, ?)", (body.name, body.capacity)
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Room(id=cur.lastrowid, name=body.name, capacity=body.capacity)


@app.get("/rooms", response_model=list[Room])
def list_rooms(conn: sqlite3.Connection = Depends(get_db)):
    return [room_out(r) for r in conn.execute("SELECT * FROM rooms ORDER BY id")]


@app.get("/rooms/{room_id}", response_model=Room)
def get_room(room_id: int, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Room not found")
    return room_out(row)


@app.patch("/rooms/{room_id}", response_model=Room)
def update_room(room_id: int, body: RoomPatch, conn: sqlite3.Connection = Depends(get_db)):
    data = reject_nulls(body)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Room not found")
        if "name" in data:
            check_unique_name(conn, data["name"], room_id)
        if data:
            sets = ", ".join(f"{k} = ?" for k in data)
            conn.execute(f"UPDATE rooms SET {sets} WHERE id = ?", (*data.values(), room_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_room(room_id, conn)


@app.delete("/rooms/{room_id}", status_code=204)
def delete_room(room_id: int, conn: sqlite3.Connection = Depends(get_db)):
    cur = conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "Room not found")
    return Response(status_code=204)


# ---------- bookings ----------

@app.post("/bookings", response_model=Booking, status_code=201)
def create_booking(body: BookingIn, conn: sqlite3.Connection = Depends(get_db)):
    if body.start < now_utc():
        raise HTTPException(422, "start must not be in the past")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM rooms WHERE id = ?", (body.room_id,)).fetchone():
            raise HTTPException(404, "Room not found")
        check_slot(conn, body.room_id, body.start, body.end, None)
        created = now_utc()
        cur = conn.execute(
            'INSERT INTO bookings (room_id, title, start, "end", created_at) VALUES (?, ?, ?, ?, ?)',
            (body.room_id, body.title, fmt(body.start), fmt(body.end), fmt(created)),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Booking(
        id=cur.lastrowid,
        room_id=body.room_id,
        title=body.title,
        start=body.start,
        end=body.end,
        created_at=created,
    )


@app.get("/bookings", response_model=list[Booking])
def list_bookings(conn: sqlite3.Connection = Depends(get_db)):
    return [booking_out(r) for r in conn.execute("SELECT * FROM bookings ORDER BY id")]


@app.get("/bookings/{booking_id}", response_model=Booking)
def get_booking(booking_id: int, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Booking not found")
    return booking_out(row)


@app.patch("/bookings/{booking_id}", response_model=Booking)
def update_booking(
    booking_id: int, body: BookingPatch, conn: sqlite3.Connection = Depends(get_db)
):
    data = reject_nulls(body)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Booking not found")
        start = data.get("start", parse(row["start"]))
        end = data.get("end", parse(row["end"]))
        if "start" in data or "end" in data:
            check_slot(conn, row["room_id"], start, end, booking_id)
        title = data.get("title", row["title"])
        conn.execute(
            'UPDATE bookings SET title = ?, start = ?, "end" = ? WHERE id = ?',
            (title, fmt(start), fmt(end), booking_id),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_booking(booking_id, conn)


@app.delete("/bookings/{booking_id}", status_code=204)
def delete_booking(booking_id: int, conn: sqlite3.Connection = Depends(get_db)):
    cur = conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "Booking not found")
    return Response(status_code=204)
