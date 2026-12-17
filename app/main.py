from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from .db import connect

app = FastAPI(title="Room Booking API")

TS_FMT = "%Y-%m-%dT%H:%M:%S.%f"  # fixed-width UTC, sortable as text


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ser(dt: datetime) -> str:
    return to_utc(dt).strftime(TS_FMT)


def de(s: str) -> datetime:
    return datetime.strptime(s, TS_FMT).replace(tzinfo=timezone.utc)


class RoomIn(BaseModel):
    name: str = Field(min_length=1)
    capacity: int = Field(ge=1)


class RoomPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1)
    capacity: Optional[int] = Field(default=None, ge=1)


class RoomOut(BaseModel):
    id: int
    name: str
    capacity: int


class BookingIn(BaseModel):
    room_id: int
    title: str = Field(min_length=1)
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v):
        return to_utc(v)


class BookingPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1)
    start: Optional[datetime] = None
    end: Optional[datetime] = None

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v):
        return to_utc(v) if v is not None else v


class BookingOut(BaseModel):
    id: int
    room_id: int
    title: str
    start: datetime
    end: datetime
    created_at: datetime


def booking_out(row) -> BookingOut:
    return BookingOut(
        id=row["id"], room_id=row["room_id"], title=row["title"],
        start=de(row["start"]), end=de(row["end"]), created_at=de(row["created_at"]),
    )


# ---- rooms ----

def _get_room(db, room_id: int):
    row = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Room not found")
    return row


@app.post("/rooms", status_code=201, response_model=RoomOut)
def create_room(body: RoomIn):
    with connect() as db:
        cur = db.execute("INSERT INTO rooms (name, capacity) VALUES (?, ?)", (body.name, body.capacity))
        return {"id": cur.lastrowid, **body.model_dump()}


@app.get("/rooms", response_model=list[RoomOut])
def list_rooms():
    with connect() as db:
        return [dict(r) for r in db.execute("SELECT * FROM rooms ORDER BY id")]


@app.get("/rooms/{room_id}", response_model=RoomOut)
def get_room(room_id: int):
    with connect() as db:
        return dict(_get_room(db, room_id))


@app.patch("/rooms/{room_id}", response_model=RoomOut)
def patch_room(room_id: int, body: RoomPatch):
    with connect() as db:
        room = dict(_get_room(db, room_id))
        room.update(body.model_dump(exclude_none=True))
        db.execute("UPDATE rooms SET name = ?, capacity = ? WHERE id = ?", (room["name"], room["capacity"], room_id))
        return room


@app.delete("/rooms/{room_id}", status_code=204)
def delete_room(room_id: int):
    with connect() as db:
        _get_room(db, room_id)
        db.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    return Response(status_code=204)


# ---- bookings ----

def _check_slot(db, room_id: int, start: datetime, end: datetime, exclude_id: Optional[int] = None):
    if end <= start:
        raise HTTPException(422, "end must be after start")
    clash = db.execute(
        'SELECT id FROM bookings WHERE room_id = ? AND start < ? AND "end" > ? AND id != ?',
        (room_id, ser(end), ser(start), exclude_id or -1),
    ).fetchone()
    if clash:
        raise HTTPException(409, "Room is already booked for an overlapping time slot")


def _get_booking(db, booking_id: int):
    row = db.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Booking not found")
    return row


@app.post("/bookings", status_code=201, response_model=BookingOut)
def create_booking(body: BookingIn):
    with connect() as db:
        _get_room(db, body.room_id)
        _check_slot(db, body.room_id, body.start, body.end)
        cur = db.execute(
            'INSERT INTO bookings (room_id, title, start, "end", created_at) VALUES (?, ?, ?, ?, ?)',
            (body.room_id, body.title, ser(body.start), ser(body.end), ser(datetime.now(timezone.utc))),
        )
        return booking_out(_get_booking(db, cur.lastrowid))


@app.get("/bookings", response_model=list[BookingOut])
def list_bookings():
    with connect() as db:
        return [booking_out(r) for r in db.execute("SELECT * FROM bookings ORDER BY id")]


@app.get("/bookings/{booking_id}", response_model=BookingOut)
def get_booking(booking_id: int):
    with connect() as db:
        return booking_out(_get_booking(db, booking_id))


@app.patch("/bookings/{booking_id}", response_model=BookingOut)
def patch_booking(booking_id: int, body: BookingPatch):
    with connect() as db:
        cur = booking_out(_get_booking(db, booking_id))
        data = body.model_dump(exclude_none=True)
        title = data.get("title", cur.title)
        start = data.get("start", cur.start)
        end = data.get("end", cur.end)
        _check_slot(db, cur.room_id, start, end, exclude_id=booking_id)
        db.execute(
            'UPDATE bookings SET title = ?, start = ?, "end" = ? WHERE id = ?',
            (title, ser(start), ser(end), booking_id),
        )
        return booking_out(_get_booking(db, booking_id))


@app.delete("/bookings/{booking_id}", status_code=204)
def delete_booking(booking_id: int):
    with connect() as db:
        _get_booking(db, booking_id)
        db.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
    return Response(status_code=204)
