import csv
import hashlib
import hmac
import io
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from datetime import timedelta
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints, field_validator

app = FastAPI(title="Room Booking API")

SCHEMA = """
CREATE TABLE IF NOT EXISTS buildings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL,
    building_id INTEGER REFERENCES buildings(id)
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    "end" TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed'
);
CREATE INDEX IF NOT EXISTS idx_bookings_room_start ON bookings(room_id, start);
CREATE TABLE IF NOT EXISTS attendees (
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (booking_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_attendees_user ON attendees(user_id);
"""

RoomName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
BuildingName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
BookingTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MAX_DURATION = timedelta(hours=8)
MAX_UPCOMING = 5
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=50)]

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
    conn.create_function("fold", 1, lambda s: s.casefold() if s is not None else None, deterministic=True)
    conn.executescript(SCHEMA)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(bookings)")]
    if "user_id" not in cols:
        conn.execute("ALTER TABLE bookings ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
        conn.commit()
    if "status" not in cols:
        conn.execute("ALTER TABLE bookings ADD COLUMN status TEXT NOT NULL DEFAULT 'confirmed'")
        conn.commit()
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(user_id)")
    room_cols = [r["name"] for r in conn.execute("PRAGMA table_info(rooms)")]
    if "building_id" not in room_cols:
        conn.execute("ALTER TABLE rooms ADD COLUMN building_id INTEGER REFERENCES buildings(id)")
        conn.commit()
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rooms_building ON rooms(building_id)")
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

class BuildingCreate(BaseModel):
    name: BuildingName


class Building(BaseModel):
    id: int
    name: str


class RoomCreate(BaseModel):
    name: RoomName
    capacity: int = Field(ge=1, le=500)
    building_id: Optional[int] = None


class RoomUpdate(BaseModel):
    name: Optional[RoomName] = None
    capacity: Optional[int] = Field(default=None, ge=1, le=500)
    building_id: Optional[int] = None


class Room(BaseModel):
    id: int
    name: str
    capacity: int
    building_id: Optional[int] = None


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


class AttendeeAdd(BaseModel):
    username: Username


class Booking(BaseModel):
    id: int
    room_id: int
    title: str
    start: datetime
    end: datetime
    created_at: datetime
    status: str


def booking_out(row: sqlite3.Row) -> Booking:
    return Booking(
        id=row["id"],
        room_id=row["room_id"],
        title=row["title"],
        start=from_db(row["start"]),
        end=from_db(row["end"]),
        created_at=from_db(row["created_at"]),
        status=row["status"],
    )


# ---------- auth ----------

TOKEN_TTL = timedelta(hours=12)
bearer = HTTPBearer(auto_error=False)


class Credentials(BaseModel):
    username: str
    password: str


class Register(BaseModel):
    username: Username
    password: str = Field(min_length=8, max_length=128)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + "$" + h.hex()


def verify_password(password: str, stored: str) -> bool:
    salt_hex, h_hex = stored.split("$")
    h = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(h, bytes.fromhex(h_hex))


DUMMY_HASH = hash_password("dummy-password")


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> sqlite3.Row:
    unauthorized = HTTPException(401, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    if creds is None or creds.scheme.lower() != "bearer":
        raise unauthorized
    row = db.execute(
        "SELECT u.id, u.username, t.expires_at FROM tokens t JOIN users u ON u.id = t.user_id "
        "WHERE t.token_hash = ?",
        (token_digest(creds.credentials),),
    ).fetchone()
    if row is None or from_db(row["expires_at"]) <= datetime.now(timezone.utc):
        raise unauthorized
    return row


def is_admin(user: sqlite3.Row) -> bool:
    admin = os.environ.get("ADMIN_USERNAME")
    return bool(admin) and user["username"] == admin


def require_admin(user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    if not is_admin(user):
        raise HTTPException(403, "Admin only")
    return user


@app.get("/admin/users")
def list_users(db: sqlite3.Connection = Depends(get_db), _: sqlite3.Row = Depends(require_admin)):
    return [dict(r) for r in db.execute("SELECT id, username FROM users ORDER BY id")]


@app.post("/auth/register", status_code=201)
def register(body: Register, db: sqlite3.Connection = Depends(get_db)):
    try:
        cur = db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (body.username, hash_password(body.password)),
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        raise HTTPException(409, "Username already taken")
    return {"id": cur.lastrowid, "username": body.username}


@app.post("/auth/login")
def login(body: Credentials, db: sqlite3.Connection = Depends(get_db)):
    row = db.execute("SELECT * FROM users WHERE username = ?", (body.username.strip(),)).fetchone()
    ok = verify_password(body.password, row["password_hash"] if row else DUMMY_HASH)
    if row is None or not ok:
        raise HTTPException(401, "Invalid username or password", headers={"WWW-Authenticate": "Bearer"})
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    db.execute("DELETE FROM tokens WHERE expires_at <= ?", (to_db(now),))
    db.execute(
        "INSERT INTO tokens (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
        (token_digest(token), row["id"], to_db(now + TOKEN_TTL)),
    )
    db.commit()
    return {"access_token": token, "token_type": "bearer"}


# ---------- buildings ----------

def get_building_row(db: sqlite3.Connection, building_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM buildings WHERE id = ?", (building_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Building not found")
    return row


@app.post("/buildings", response_model=Building, status_code=201, dependencies=[Depends(require_admin)])
def create_building(body: BuildingCreate, db: sqlite3.Connection = Depends(get_db)):
    cur = db.execute("INSERT INTO buildings (name) VALUES (?)", (body.name,))
    db.commit()
    return dict(get_building_row(db, cur.lastrowid))


@app.get("/buildings", response_model=list[Building], dependencies=[Depends(current_user)])
def list_buildings(db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT * FROM buildings ORDER BY id")]


@app.get("/buildings/{building_id}", response_model=Building, dependencies=[Depends(current_user)])
def get_building(building_id: int, db: sqlite3.Connection = Depends(get_db)):
    return dict(get_building_row(db, building_id))


@app.delete("/buildings/{building_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_building(building_id: int, force: bool = False, db: sqlite3.Connection = Depends(get_db)):
    get_building_row(db, building_id)
    db.execute("BEGIN IMMEDIATE")
    try:
        has_rooms = db.execute("SELECT 1 FROM rooms WHERE building_id = ?", (building_id,)).fetchone()
        if has_rooms and not force:
            raise HTTPException(409, "Building still has rooms; use force=true to delete them too")
        db.execute("DELETE FROM rooms WHERE building_id = ?", (building_id,))
        db.execute("DELETE FROM buildings WHERE id = ?", (building_id,))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return Response(status_code=204)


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


def check_building_exists(db, building_id: Optional[int]):
    if building_id is None:
        return
    if db.execute("SELECT 1 FROM buildings WHERE id = ?", (building_id,)).fetchone() is None:
        raise HTTPException(422, "building_id does not refer to an existing building")


@app.post("/rooms", response_model=Room, status_code=201, dependencies=[Depends(require_admin)])
def create_room(body: RoomCreate, db: sqlite3.Connection = Depends(get_db)):
    db.execute("BEGIN IMMEDIATE")
    try:
        check_name_free(db, body.name)
        check_building_exists(db, body.building_id)
        cur = db.execute(
            "INSERT INTO rooms (name, capacity, building_id) VALUES (?, ?, ?)",
            (body.name, body.capacity, body.building_id),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return dict(get_room_row(db, cur.lastrowid))


@app.get("/rooms", response_model=list[Room], dependencies=[Depends(current_user)])
def list_rooms(
    min_capacity: Optional[int] = None,
    building_id: Optional[int] = None,
    db: sqlite3.Connection = Depends(get_db),
):
    where, params = [], []
    if min_capacity is not None:
        where.append("capacity >= ?")
        params.append(min_capacity)
    if building_id is not None:
        where.append("building_id = ?")
        params.append(building_id)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return [dict(r) for r in db.execute(f"SELECT * FROM rooms{clause} ORDER BY id", params)]


@app.get("/rooms/{room_id}", response_model=Room, dependencies=[Depends(current_user)])
def get_room(room_id: int, db: sqlite3.Connection = Depends(get_db)):
    return dict(get_room_row(db, room_id))


@app.patch("/rooms/{room_id}", response_model=Room, dependencies=[Depends(require_admin)])
def update_room(room_id: int, body: RoomUpdate, db: sqlite3.Connection = Depends(get_db)):
    row = get_room_row(db, room_id)
    data = body.model_dump(exclude_unset=True)
    if any(v is None for k, v in data.items() if k != "building_id"):
        raise HTTPException(422, "Fields cannot be null")
    name = data.get("name", row["name"])
    capacity = data.get("capacity", row["capacity"])
    building_id = data.get("building_id", row["building_id"])
    db.execute("BEGIN IMMEDIATE")
    try:
        check_name_free(db, name, exclude_id=room_id)
        check_building_exists(db, building_id)
        db.execute(
            "UPDATE rooms SET name = ?, capacity = ?, building_id = ? WHERE id = ?",
            (name, capacity, building_id, room_id),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return dict(get_room_row(db, room_id))


@app.delete("/rooms/{room_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_room(room_id: int, db: sqlite3.Connection = Depends(get_db)):
    get_room_row(db, room_id)
    db.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    db.commit()
    return Response(status_code=204)


# ---------- bookings ----------

def get_booking_row(
    db: sqlite3.Connection, booking_id: int, user_id: Optional[int], include_cancelled: bool = False
) -> sqlite3.Row:
    sql, params = "SELECT * FROM bookings WHERE id = ?", [booking_id]
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(user_id)
    if not include_cancelled:
        sql += " AND status != 'cancelled'"
    row = db.execute(sql, params).fetchone()
    if row is None:
        raise HTTPException(404, "Booking not found")
    return row


def is_attendee(db: sqlite3.Connection, booking_id: int, user_id: int) -> bool:
    return db.execute(
        "SELECT 1 FROM attendees WHERE booking_id = ? AND user_id = ?", (booking_id, user_id)
    ).fetchone() is not None


def get_owned_booking_row(db: sqlite3.Connection, booking_id: int, user_id: int) -> sqlite3.Row:
    """Owner-only lookup; invited attendees get 403, everyone else 404."""
    try:
        return get_booking_row(db, booking_id, user_id)
    except HTTPException:
        if is_attendee(db, booking_id, user_id):
            raise HTTPException(403, "Only the booking owner can do this")
        raise


def check_slot(db, room_id: int, start: datetime, end: datetime, exclude_id: Optional[int] = None):
    if end <= start:
        raise HTTPException(422, "end must be after start")
    if end - start > MAX_DURATION:
        raise HTTPException(422, "A booking can last at most 8 hours")
    clash = db.execute(
        "SELECT 1 FROM bookings WHERE status = 'confirmed' AND room_id = ? AND start < ? AND \"end\" > ? AND id != ?",
        (room_id, to_db(end), to_db(start), exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if clash:
        raise HTTPException(409, "Room is already booked for that time slot")


def check_upcoming_limit(db, user_id: int, exclude_id: Optional[int] = None):
    count = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status != 'cancelled' AND user_id = ? AND start > ? AND id != ?",
        (user_id, to_db(datetime.now(timezone.utc)), exclude_id if exclude_id is not None else -1),
    ).fetchone()[0]
    if count >= MAX_UPCOMING:
        raise HTTPException(409, f"You can have at most {MAX_UPCOMING} upcoming bookings")


@app.post("/bookings", response_model=Booking, status_code=201)
def create_booking(
    body: BookingCreate,
    db: sqlite3.Connection = Depends(get_db),
    user: sqlite3.Row = Depends(current_user),
):
    get_room_row(db, body.room_id)
    if body.start < datetime.now(timezone.utc):
        raise HTTPException(422, "start cannot be in the past")
    db.execute("BEGIN IMMEDIATE")
    try:
        check_slot(db, body.room_id, body.start, body.end)
        check_upcoming_limit(db, user["id"])
        cur = db.execute(
            'INSERT INTO bookings (user_id, room_id, title, start, "end", created_at) VALUES (?, ?, ?, ?, ?, ?)',
            (user["id"], body.room_id, body.title, to_db(body.start), to_db(body.end),
             to_db(datetime.now(timezone.utc))),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return booking_out(get_booking_row(db, cur.lastrowid, user["id"]))


@app.get("/bookings", response_model=list[Booking])
def list_bookings(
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
    db: sqlite3.Connection = Depends(get_db),
    user: sqlite3.Row = Depends(current_user),
):
    if from_ is not None:
        from_ = to_utc(from_)
    if to is not None:
        to = to_utc(to)
    where, params = [], []
    if not include_cancelled:
        where.append("status != 'cancelled'")
    if all and not is_admin(user):
        raise HTTPException(403, "Admin only")
    if attending:
        where.append("id IN (SELECT booking_id FROM attendees WHERE user_id = ?)")
        params.append(user["id"])
    elif not all:
        where.append("user_id = ?")
        params.append(user["id"])
    if room_id is not None:
        where.append("room_id = ?")
        params.append(room_id)
    if q:
        where.append("instr(fold(title), ?) > 0")
        params.append(q.casefold())
    if from_ is not None:
        where.append('"end" > ?')
        params.append(to_db(from_))
    if to is not None:
        where.append("start < ?")
        params.append(to_db(to))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = db.execute(f"SELECT COUNT(*) FROM bookings{clause}", params).fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM bookings{clause} ORDER BY id LIMIT ? OFFSET ?", [*params, limit, offset]
    ).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return [booking_out(r) for r in rows]


def csv_safe(value: str) -> str:
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@app.get("/bookings/export.csv")
def export_bookings(db: sqlite3.Connection = Depends(get_db), user: sqlite3.Row = Depends(current_user)):
    rows = db.execute(
        'SELECT b.id, r.name AS room, b.title, b.start, b."end", b.status FROM bookings b '
        "JOIN rooms r ON r.id = b.room_id WHERE b.user_id = ? ORDER BY b.id",
        (user["id"],),
    ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["id", "room", "title", "start", "end", "status"])
    for r in rows:
        writer.writerow([
            r["id"], csv_safe(r["room"]), csv_safe(r["title"]),
            from_db(r["start"]).isoformat(), from_db(r["end"]).isoformat(), r["status"],
        ])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="bookings.csv"'},
    )


@app.get("/stats")
def stats(db: sqlite3.Connection = Depends(get_db), user: sqlite3.Row = Depends(current_user)):
    now = datetime.now(timezone.utc)
    total = upcoming = cancelled = 0
    hours = 0.0
    for r in db.execute('SELECT start, "end", status FROM bookings WHERE user_id = ?', (user["id"],)):
        if r["status"] == "cancelled":
            cancelled += 1
            continue
        start, end = from_db(r["start"]), from_db(r["end"])
        total += 1
        hours += (end - start).total_seconds() / 3600
        if start > now:
            upcoming += 1
    return {"total": total, "upcoming": upcoming, "cancelled": cancelled, "hours_booked": hours}


@app.get("/bookings/{booking_id}", response_model=Booking)
def get_booking(
    booking_id: int, db: sqlite3.Connection = Depends(get_db), user: sqlite3.Row = Depends(current_user)
):
    try:
        row = get_booking_row(db, booking_id, user["id"], include_cancelled=True)
    except HTTPException:
        if not is_attendee(db, booking_id, user["id"]):
            raise
        row = get_booking_row(db, booking_id, None, include_cancelled=True)
    return booking_out(row)


@app.post("/bookings/{booking_id}/attendees", status_code=201)
def add_attendee(
    booking_id: int,
    body: AttendeeAdd,
    db: sqlite3.Connection = Depends(get_db),
    user: sqlite3.Row = Depends(current_user),
):
    db.execute("BEGIN IMMEDIATE")
    try:
        row = get_booking_row(db, booking_id, user["id"], include_cancelled=True)
        invitee = db.execute("SELECT id, username FROM users WHERE username = ?", (body.username,)).fetchone()
        if invitee is None:
            raise HTTPException(404, "User not found")
        if row["status"] == "cancelled":
            raise HTTPException(409, "Cannot add attendees to a cancelled booking")
        if invitee["id"] == user["id"] or is_attendee(db, booking_id, invitee["id"]):
            raise HTTPException(409, "User is already part of this booking")
        capacity = get_room_row(db, row["room_id"])["capacity"]
        count = db.execute("SELECT COUNT(*) FROM attendees WHERE booking_id = ?", (booking_id,)).fetchone()[0]
        if 1 + count + 1 > capacity:
            raise HTTPException(409, "Room capacity exceeded")
        db.execute("INSERT INTO attendees (booking_id, user_id) VALUES (?, ?)", (booking_id, invitee["id"]))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return {"booking_id": booking_id, "username": invitee["username"]}


@app.patch("/bookings/{booking_id}", response_model=Booking)
def update_booking(
    booking_id: int,
    body: BookingUpdate,
    db: sqlite3.Connection = Depends(get_db),
    user: sqlite3.Row = Depends(current_user),
):
    row = get_owned_booking_row(db, booking_id, user["id"])
    data = body.model_dump(exclude_unset=True)
    if any(v is None for v in data.values()):
        raise HTTPException(422, "Fields cannot be null")
    title = data.get("title", row["title"])
    start = data.get("start", from_db(row["start"]))
    end = data.get("end", from_db(row["end"]))
    db.execute("BEGIN IMMEDIATE")
    try:
        check_slot(db, row["room_id"], start, end, exclude_id=booking_id)
        if start > datetime.now(timezone.utc):
            check_upcoming_limit(db, user["id"], exclude_id=booking_id)
        db.execute(
            'UPDATE bookings SET title = ?, start = ?, "end" = ? WHERE id = ?',
            (title, to_db(start), to_db(end), booking_id),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return booking_out(get_booking_row(db, booking_id, user["id"]))


@app.delete("/bookings/{booking_id}", status_code=204)
def delete_booking(
    booking_id: int, db: sqlite3.Connection = Depends(get_db), user: sqlite3.Row = Depends(current_user)
):
    db.execute("BEGIN IMMEDIATE")
    try:
        if is_admin(user):
            row = get_booking_row(db, booking_id, None)
        else:
            row = get_owned_booking_row(db, booking_id, user["id"])
        if from_db(row["start"]) <= datetime.now(timezone.utc):
            raise HTTPException(409, "A booking that has already started cannot be cancelled")
        db.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return Response(status_code=204)
