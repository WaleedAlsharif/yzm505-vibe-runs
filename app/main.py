import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from pydantic import BaseModel, Field, StringConstraints, field_validator

from .auth import CurrentUser, UserOut, current_user, is_admin, require_admin, router as auth_router
from .db import connect

app = FastAPI(title="Room Booking API")
app.include_router(auth_router)

RoomName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Capacity = Annotated[int, Field(ge=1, le=500)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MAX_DURATION = timedelta(hours=8)
MAX_UPCOMING = 5

TS_FMT = "%Y-%m-%dT%H:%M:%S.%f"  # fixed-width UTC, sortable as text


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ser(dt: datetime) -> str:
    return to_utc(dt).strftime(TS_FMT)


def de(s: str) -> datetime:
    return datetime.strptime(s, TS_FMT).replace(tzinfo=timezone.utc)


class BuildingIn(BaseModel):
    name: RoomName


class BuildingOut(BaseModel):
    id: int
    name: str


class RoomIn(BaseModel):
    name: RoomName
    capacity: Capacity
    building_id: Optional[int] = None


class RoomPatch(BaseModel):
    name: Optional[RoomName] = None
    capacity: Optional[Capacity] = None
    building_id: Optional[int] = None


class RoomOut(BaseModel):
    id: int
    name: str
    capacity: int
    building_id: Optional[int] = None


class BookingIn(BaseModel):
    room_id: int
    title: Title
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v):
        return to_utc(v)


class BookingPatch(BaseModel):
    title: Optional[Title] = None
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
    status: str = "confirmed"
    attendees: list[str] = []


class AttendeeIn(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


def booking_out(db, row) -> BookingOut:
    names = db.execute(
        "SELECT u.username FROM attendees a JOIN users u ON u.id = a.user_id WHERE a.booking_id = ? ORDER BY u.username",
        (row["id"],),
    ).fetchall()
    return BookingOut(
        attendees=[n["username"] for n in names],
        status=row["status"],
        id=row["id"], room_id=row["room_id"], title=row["title"],
        start=de(row["start"]), end=de(row["end"]), created_at=de(row["created_at"]),
    )


# ---- rooms ----

def _get_room(db, room_id: int):
    row = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Room not found")
    return row


def _check_room_name(db, name: str, exclude_id: Optional[int] = None):
    dup = db.execute("SELECT id FROM rooms WHERE name = ? AND id != ?", (name, exclude_id or -1)).fetchone()
    if dup:
        raise HTTPException(409, "Room name already exists")


authed = [Depends(current_user)]
admin_only = [Depends(require_admin)]


@app.get("/admin/users", response_model=list[UserOut], dependencies=admin_only)
def list_users():
    with connect() as db:
        return [dict(r) for r in db.execute("SELECT id, username FROM users ORDER BY id")]


def _check_building(db, building_id: Optional[int]):
    if building_id is not None and db.execute("SELECT 1 FROM buildings WHERE id = ?", (building_id,)).fetchone() is None:
        raise HTTPException(422, "Building does not exist")


@app.post("/buildings", status_code=201, response_model=BuildingOut, dependencies=admin_only)
def create_building(body: BuildingIn):
    with connect() as db:
        cur = db.execute("INSERT INTO buildings (name) VALUES (?)", (body.name,))
        return {"id": cur.lastrowid, "name": body.name}


@app.get("/buildings", response_model=list[BuildingOut], dependencies=authed)
def list_buildings():
    with connect() as db:
        return [dict(r) for r in db.execute("SELECT * FROM buildings ORDER BY id")]


@app.get("/buildings/{building_id}", response_model=BuildingOut, dependencies=authed)
def get_building(building_id: int):
    with connect() as db:
        row = db.execute("SELECT * FROM buildings WHERE id = ?", (building_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Building not found")
        return dict(row)


@app.delete("/buildings/{building_id}", status_code=204, dependencies=admin_only)
def delete_building(building_id: int, force: bool = False):
    with connect() as db:
        if db.execute("SELECT 1 FROM buildings WHERE id = ?", (building_id,)).fetchone() is None:
            raise HTTPException(404, "Building not found")
        has_rooms = db.execute("SELECT 1 FROM rooms WHERE building_id = ?", (building_id,)).fetchone()
        if has_rooms and not force:
            raise HTTPException(409, "Building still has rooms")
        db.execute("DELETE FROM rooms WHERE building_id = ?", (building_id,))
        db.execute("DELETE FROM buildings WHERE id = ?", (building_id,))
    return Response(status_code=204)


@app.post("/rooms", status_code=201, response_model=RoomOut, dependencies=admin_only)
def create_room(body: RoomIn):
    with connect() as db:
        _check_room_name(db, body.name)
        _check_building(db, body.building_id)
        cur = db.execute(
            "INSERT INTO rooms (name, capacity, building_id) VALUES (?, ?, ?)",
            (body.name, body.capacity, body.building_id),
        )
        return {"id": cur.lastrowid, **body.model_dump()}


@app.get("/rooms", response_model=list[RoomOut], dependencies=authed)
def list_rooms(min_capacity: Optional[int] = None, building_id: Optional[int] = None):
    where, params = [], []
    if min_capacity is not None:
        where.append("capacity >= ?")
        params.append(min_capacity)
    if building_id is not None:
        where.append("building_id = ?")
        params.append(building_id)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as db:
        return [dict(r) for r in db.execute(f"SELECT * FROM rooms{clause} ORDER BY id", params)]


@app.get("/rooms/{room_id}", response_model=RoomOut, dependencies=authed)
def get_room(room_id: int):
    with connect() as db:
        return dict(_get_room(db, room_id))


@app.patch("/rooms/{room_id}", response_model=RoomOut, dependencies=admin_only)
def patch_room(room_id: int, body: RoomPatch):
    with connect() as db:
        room = dict(_get_room(db, room_id))
        room.update(body.model_dump(exclude_none=True))
        _check_room_name(db, room["name"], exclude_id=room_id)
        _check_building(db, room["building_id"])
        db.execute(
            "UPDATE rooms SET name = ?, capacity = ?, building_id = ? WHERE id = ?",
            (room["name"], room["capacity"], room["building_id"], room_id),
        )
        return room


@app.delete("/rooms/{room_id}", status_code=204, dependencies=admin_only)
def delete_room(room_id: int):
    with connect() as db:
        _get_room(db, room_id)
        db.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    return Response(status_code=204)


# ---- bookings ----

def _check_slot(db, room_id: int, start: datetime, end: datetime, exclude_id: Optional[int] = None):
    if end <= start:
        raise HTTPException(422, "end must be after start")
    if end - start > MAX_DURATION:
        raise HTTPException(422, "booking cannot last more than 8 hours")
    clash = db.execute(
        'SELECT id FROM bookings WHERE status = \'confirmed\' AND room_id = ? AND start < ? AND "end" > ? AND id != ?',
        (room_id, ser(end), ser(start), exclude_id or -1),
    ).fetchone()
    if clash:
        raise HTTPException(409, "Room is already booked for an overlapping time slot")


def _check_upcoming_limit(db, user_id: int):
    n = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status = 'confirmed' AND user_id = ? AND start > ?",
        (user_id, ser(datetime.now(timezone.utc))),
    ).fetchone()[0]
    if n >= MAX_UPCOMING:
        raise HTTPException(409, f"You can have at most {MAX_UPCOMING} upcoming bookings")


def _get_booking(db, booking_id: int, user_id: int, include_cancelled: bool = False, allow_attendee: bool = False):
    row = db.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Booking not found")
    if row["user_id"] != user_id:
        attending = db.execute(
            "SELECT 1 FROM attendees WHERE booking_id = ? AND user_id = ?", (booking_id, user_id)
        ).fetchone()
        if not attending:
            raise HTTPException(404, "Booking not found")
        if not allow_attendee:
            raise HTTPException(403, "Only the booking owner can do this")
    if row["status"] == "cancelled" and not include_cancelled:
        raise HTTPException(404, "Booking not found")
    return row


@app.post("/bookings", status_code=201, response_model=BookingOut)
def create_booking(body: BookingIn, user_id: CurrentUser):
    with connect() as db:
        _get_room(db, body.room_id)
        if body.start < datetime.now(timezone.utc):
            raise HTTPException(422, "start cannot be in the past")
        _check_slot(db, body.room_id, body.start, body.end)
        _check_upcoming_limit(db, user_id)
        cur = db.execute(
            'INSERT INTO bookings (room_id, user_id, title, start, "end", created_at) VALUES (?, ?, ?, ?, ?, ?)',
            (body.room_id, user_id, body.title, ser(body.start), ser(body.end), ser(datetime.now(timezone.utc))),
        )
        return booking_out(db, _get_booking(db, cur.lastrowid, user_id))


@app.post("/bookings/{booking_id}/attendees", status_code=201, response_model=BookingOut)
def add_attendee(booking_id: int, body: AttendeeIn, user_id: CurrentUser):
    with connect() as db:
        booking = db.execute(
            "SELECT * FROM bookings WHERE id = ? AND user_id = ?", (booking_id, user_id)
        ).fetchone()
        if booking is None:
            raise HTTPException(404, "Booking not found")
        if booking["status"] == "cancelled":
            raise HTTPException(409, "Booking is cancelled")
        invitee = db.execute("SELECT id FROM users WHERE username = ?", (body.username,)).fetchone()
        if invitee is None:
            raise HTTPException(404, "User not found")
        if invitee["id"] == user_id or db.execute(
            "SELECT 1 FROM attendees WHERE booking_id = ? AND user_id = ?", (booking_id, invitee["id"])
        ).fetchone():
            raise HTTPException(409, "User is already part of this booking")
        capacity = _get_room(db, booking["room_id"])["capacity"]
        count = db.execute("SELECT COUNT(*) FROM attendees WHERE booking_id = ?", (booking_id,)).fetchone()[0]
        if 1 + count + 1 > capacity:
            raise HTTPException(409, "Room capacity exceeded")
        db.execute("INSERT INTO attendees (booking_id, user_id) VALUES (?, ?)", (booking_id, invitee["id"]))
        return booking_out(db, booking)


@app.get("/bookings", response_model=list[BookingOut])
def list_bookings(
    user_id: CurrentUser,
    response: Response,
    all: bool = False,
    attending: bool = False,
    include_cancelled: bool = False,
    room_id: Optional[int] = None,
    q: Optional[str] = None,
    from_: Optional[datetime] = Query(None, alias="from"),
    to: Optional[datetime] = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    if all and not is_admin(user_id):
        raise HTTPException(403, "Admin only")
    where, params = [], []
    if not include_cancelled:
        where.append("status = 'confirmed'")
    if attending:
        where.append("id IN (SELECT booking_id FROM attendees WHERE user_id = ?)")
        params.append(user_id)
    elif not all:
        where.append("user_id = ?")
        params.append(user_id)
    if room_id is not None:
        where.append("room_id = ?")
        params.append(room_id)
    if q:
        where.append("instr(casefold(title), casefold(?)) > 0")
        params.append(q)
    if from_ is not None:
        where.append('"end" > ?')
        params.append(ser(from_))
    if to is not None:
        where.append("start < ?")
        params.append(ser(to))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as db:
        db.create_function("casefold", 1, lambda s: s.casefold() if s is not None else None)
        total = db.execute(f"SELECT COUNT(*) FROM bookings{clause}", params).fetchone()[0]
        rows = db.execute(
            f"SELECT * FROM bookings{clause} ORDER BY id LIMIT ? OFFSET ?", (*params, limit, offset)
        ).fetchall()
        result = [booking_out(db, r) for r in rows]
    response.headers["X-Total-Count"] = str(total)
    return result


def _csv_safe(s: str) -> str:
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _iso(s: str) -> str:
    return de(s).isoformat().replace("+00:00", "Z")


@app.get("/bookings/export.csv")
def export_bookings(user_id: CurrentUser):
    with connect() as db:
        rows = db.execute(
            'SELECT b.id, r.name AS room, b.title, b.start, b."end", b.status '
            "FROM bookings b JOIN rooms r ON r.id = b.room_id WHERE b.user_id = ? ORDER BY b.id",
            (user_id,),
        ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "room", "title", "start", "end", "status"])
    for r in rows:
        w.writerow([r["id"], _csv_safe(r["room"]), _csv_safe(r["title"]), _iso(r["start"]), _iso(r["end"]), r["status"]])
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="bookings.csv"'},
    )


@app.get("/stats")
def stats(user_id: CurrentUser):
    with connect() as db:
        rows = db.execute(
            'SELECT start, "end", status FROM bookings WHERE user_id = ?', (user_id,)
        ).fetchall()
    now = datetime.now(timezone.utc)
    total = upcoming = cancelled = 0
    hours = 0.0
    for r in rows:
        if r["status"] == "cancelled":
            cancelled += 1
            continue
        total += 1
        start = de(r["start"])
        if start > now:
            upcoming += 1
        hours += (de(r["end"]) - start).total_seconds() / 3600
    return {"total": total, "upcoming": upcoming, "cancelled": cancelled, "hours_booked": hours}


@app.get("/bookings/{booking_id}", response_model=BookingOut)
def get_booking(booking_id: int, user_id: CurrentUser):
    with connect() as db:
        return booking_out(db, _get_booking(db, booking_id, user_id, include_cancelled=True, allow_attendee=True))


@app.patch("/bookings/{booking_id}", response_model=BookingOut)
def patch_booking(booking_id: int, body: BookingPatch, user_id: CurrentUser):
    with connect() as db:
        cur = booking_out(db, _get_booking(db, booking_id, user_id))
        data = body.model_dump(exclude_none=True)
        title = data.get("title", cur.title)
        start = data.get("start", cur.start)
        end = data.get("end", cur.end)
        _check_slot(db, cur.room_id, start, end, exclude_id=booking_id)
        now = datetime.now(timezone.utc)
        if start > now and cur.start <= now:
            _check_upcoming_limit(db, user_id)
        db.execute(
            'UPDATE bookings SET title = ?, start = ?, "end" = ? WHERE id = ?',
            (title, ser(start), ser(end), booking_id),
        )
        return booking_out(db, _get_booking(db, booking_id, user_id))


@app.delete("/bookings/{booking_id}", status_code=204)
def delete_booking(booking_id: int, user_id: CurrentUser):
    admin = is_admin(user_id)
    with connect() as db:
        if admin:
            row = db.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
            if row is None or row["status"] == "cancelled":
                raise HTTPException(404, "Booking not found")
        else:
            row = _get_booking(db, booking_id, user_id)
        if de(row["start"]) <= datetime.now(timezone.utc):
            raise HTTPException(409, "A booking that has already started cannot be cancelled")
        db.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
    return Response(status_code=204)
