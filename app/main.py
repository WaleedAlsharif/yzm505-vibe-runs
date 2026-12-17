import os
import sqlite3
from datetime import datetime, timezone
from datetime import timedelta
from typing import Annotated, Optional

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
"""

RoomName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
BookingTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MAX_DURATION = timedelta(hours=8)

TS_FMT = "%Y-%m-%dT%H:%M:%S.%f"


def db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def get_db():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    try:
        yield conn
    finally:
        conn.close()


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_db(dt: datetime) -> str:
    return to_utc(dt).strftime(TS_FMT)


def from_db(s: str) -> datetime:
    return datetime.strptime(s, TS_FMT).replace(tzinfo=timezone.utc)


# ---------- schemas ----------

class RoomCreate(BaseModel):
    name: RoomName
    capacity: int = Field(ge=1, le=500)


class RoomUpdate(BaseModel):
    name: Optional[RoomName] = None
    capacity: Optional[int] = Field(default=None, ge=1, le=500)


class Room(BaseModel):
    id: int
    name: str
    capacity: int


class BookingCreate(BaseModel):
    room_id: int
    title: BookingTitle
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return to_utc(v)


class BookingUpdate(BaseModel):
    title: Optional[BookingTitle] = None
    start: Optional[datetime] = None
    end: Optional[datetime] = None

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v):
        return None if v is None else to_utc(v)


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
        start=from_db(row["start"]),
        end=from_db(row["end"]),
        created_at=from_db(row["created_at"]),
    )


# ---------- rooms ----------

def get_room_row(db: sqlite3.Connection, room_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Room not found")
    return row


def check_name_free(db, name: str, exclude_id: Optional[int] = None):
    clash = db.execute(
        "SELECT 1 FROM rooms WHERE name = ? AND id != ?",
        (name, exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if clash:
        raise HTTPException(409, "A room with that name already exists")


@app.post("/rooms", response_model=Room, status_code=201)
def create_room(body: RoomCreate, db: sqlite3.Connection = Depends(get_db)):
    db.execute("BEGIN IMMEDIATE")
    try:
        check_name_free(db, body.name)
        cur = db.execute(
            "INSERT INTO rooms (name, capacity) VALUES (?, ?)", (body.name, body.capacity)
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return dict(get_room_row(db, cur.lastrowid))


@app.get("/rooms", response_model=list[Room])
def list_rooms(db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT * FROM rooms ORDER BY id")]


@app.get("/rooms/{room_id}", response_model=Room)
def get_room(room_id: int, db: sqlite3.Connection = Depends(get_db)):
    return dict(get_room_row(db, room_id))


@app.patch("/rooms/{room_id}", response_model=Room)
def update_room(room_id: int, body: RoomUpdate, db: sqlite3.Connection = Depends(get_db)):
    row = get_room_row(db, room_id)
    data = body.model_dump(exclude_unset=True)
    if any(v is None for v in data.values()):
        raise HTTPException(422, "Fields cannot be null")
    name = data.get("name", row["name"])
    capacity = data.get("capacity", row["capacity"])
    db.execute("BEGIN IMMEDIATE")
    try:
        check_name_free(db, name, exclude_id=room_id)
        db.execute("UPDATE rooms SET name = ?, capacity = ? WHERE id = ?", (name, capacity, room_id))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return dict(get_room_row(db, room_id))


@app.delete("/rooms/{room_id}", status_code=204)
def delete_room(room_id: int, db: sqlite3.Connection = Depends(get_db)):
    get_room_row(db, room_id)
    db.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    db.commit()
    return Response(status_code=204)


# ---------- bookings ----------

def get_booking_row(db: sqlite3.Connection, booking_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Booking not found")
    return row


def check_slot(db, room_id: int, start: datetime, end: datetime, exclude_id: Optional[int] = None):
    if end <= start:
        raise HTTPException(422, "end must be after start")
    if end - start > MAX_DURATION:
        raise HTTPException(422, "A booking can last at most 8 hours")
    clash = db.execute(
        'SELECT 1 FROM bookings WHERE room_id = ? AND start < ? AND "end" > ? AND id != ?',
        (room_id, to_db(end), to_db(start), exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if clash:
        raise HTTPException(409, "Room is already booked for that time slot")


@app.post("/bookings", response_model=Booking, status_code=201)
def create_booking(body: BookingCreate, db: sqlite3.Connection = Depends(get_db)):
    get_room_row(db, body.room_id)
    if body.start < datetime.now(timezone.utc):
        raise HTTPException(422, "start cannot be in the past")
    db.execute("BEGIN IMMEDIATE")
    try:
        check_slot(db, body.room_id, body.start, body.end)
        cur = db.execute(
            'INSERT INTO bookings (room_id, title, start, "end", created_at) VALUES (?, ?, ?, ?, ?)',
            (body.room_id, body.title, to_db(body.start), to_db(body.end),
             to_db(datetime.now(timezone.utc))),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return booking_out(get_booking_row(db, cur.lastrowid))


@app.get("/bookings", response_model=list[Booking])
def list_bookings(db: sqlite3.Connection = Depends(get_db)):
    return [booking_out(r) for r in db.execute("SELECT * FROM bookings ORDER BY id")]


@app.get("/bookings/{booking_id}", response_model=Booking)
def get_booking(booking_id: int, db: sqlite3.Connection = Depends(get_db)):
    return booking_out(get_booking_row(db, booking_id))


@app.patch("/bookings/{booking_id}", response_model=Booking)
def update_booking(booking_id: int, body: BookingUpdate, db: sqlite3.Connection = Depends(get_db)):
    row = get_booking_row(db, booking_id)
    data = body.model_dump(exclude_unset=True)
    if any(v is None for v in data.values()):
        raise HTTPException(422, "Fields cannot be null")
    title = data.get("title", row["title"])
    start = data.get("start", from_db(row["start"]))
    end = data.get("end", from_db(row["end"]))
    db.execute("BEGIN IMMEDIATE")
    try:
        check_slot(db, row["room_id"], start, end, exclude_id=booking_id)
        db.execute(
            'UPDATE bookings SET title = ?, start = ?, "end" = ? WHERE id = ?',
            (title, to_db(start), to_db(end), booking_id),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return booking_out(get_booking_row(db, booking_id))


@app.delete("/bookings/{booking_id}", status_code=204)
def delete_booking(booking_id: int, db: sqlite3.Connection = Depends(get_db)):
    get_booking_row(db, booking_id)
    db.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
    db.commit()
    return Response(status_code=204)
