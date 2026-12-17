import base64
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Annotated, Iterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints, field_validator

app = FastAPI(title="Room Booking API")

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
    capacity INTEGER NOT NULL,
    building_id INTEGER REFERENCES buildings(id)
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    "end" TEXT NOT NULL,
    created_at TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'confirmed'
);
CREATE INDEX IF NOT EXISTS idx_bookings_room ON bookings(room_id, start, "end");
CREATE TABLE IF NOT EXISTS attendees (
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (booking_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_attendees_user ON attendees(user_id);
"""


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(bookings)")]
    if "user_id" not in cols:
        # Databases from before accounts existed: old bookings have no owner and stay hidden.
        conn.execute("ALTER TABLE bookings ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
    if "status" not in cols:
        conn.execute("ALTER TABLE bookings ADD COLUMN status TEXT NOT NULL DEFAULT 'confirmed'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(user_id)")
    room_cols = [r[1] for r in conn.execute("PRAGMA table_info(rooms)")]
    if "building_id" not in room_cols:
        conn.execute("ALTER TABLE rooms ADD COLUMN building_id INTEGER REFERENCES buildings(id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rooms_building ON rooms(building_id)")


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
            _init_schema(_memory_conn)
        return _memory_conn
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    _init_schema(conn)
    return conn


def get_db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        if conn is not _memory_conn:
            conn.close()


# ---------- auth ----------

# Set SECRET_KEY in production; the random fallback invalidates tokens on restart
# and differs between worker processes.
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
TOKEN_TTL = timedelta(hours=24)
bearer = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt_hex, dk_hex = stored.split("$")
    dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(dk.hex(), dk_hex)


_DUMMY_HASH = hash_password("dummy")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).digest())


def create_token(user_id: int) -> str:
    exp = int((datetime.now(timezone.utc) + TOKEN_TTL).timestamp())
    payload = _b64(json.dumps({"sub": user_id, "exp": exp}).encode())
    return f"{payload}.{_sign(payload)}"


def decode_token(token: str) -> int | None:
    try:
        payload, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        data = json.loads(_unb64(payload))
        if data["exp"] < datetime.now(timezone.utc).timestamp():
            return None
        return int(data["sub"])
    except (ValueError, KeyError, TypeError):
        return None


def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    conn: sqlite3.Connection = Depends(get_db),
) -> int:
    unauthorized = HTTPException(
        401, "Not authenticated", headers={"WWW-Authenticate": "Bearer"}
    )
    if creds is None:
        raise unauthorized
    user_id = decode_token(creds.credentials)
    if user_id is None or not conn.execute(
        "SELECT 1 FROM users WHERE id = ?", (user_id,)
    ).fetchone():
        raise unauthorized
    return user_id


def is_admin(conn: sqlite3.Connection, user_id: int) -> bool:
    admin_username = os.environ.get("ADMIN_USERNAME")
    if not admin_username:
        return False
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return bool(row) and row["username"] == admin_username


def require_admin(
    user_id: int = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> int:
    if not is_admin(conn, user_id):
        raise HTTPException(403, "Admin only")
    return user_id


Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
Password = Annotated[str, StringConstraints(min_length=1, max_length=128)]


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
def register(body: Credentials, conn: sqlite3.Connection = Depends(get_db)):
    try:
        cur = conn.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (body.username, hash_password(body.password)),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Username already taken")
    return UserOut(id=cur.lastrowid, username=body.username)


@app.post("/auth/login", response_model=Token)
def login(body: Credentials, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute(
        "SELECT id, password_hash FROM users WHERE username = ?", (body.username,)
    ).fetchone()
    ok = verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
    if not row or not ok:
        raise HTTPException(401, "Invalid username or password")
    return Token(access_token=create_token(row["id"]))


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
MAX_UPCOMING = 5


class BuildingIn(BaseModel):
    name: RoomName


class Building(BaseModel):
    id: int
    name: str


class RoomIn(BaseModel):
    name: RoomName
    capacity: int = Field(ge=1, le=500)
    building_id: int | None = None


class RoomPatch(BaseModel):
    name: RoomName | None = None
    capacity: int | None = Field(default=None, ge=1, le=500)
    building_id: int | None = None


class Room(BaseModel):
    id: int
    name: str
    capacity: int
    building_id: int | None = None


class BookingIn(BaseModel):
    room_id: int
    title: BookingTitle
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return to_utc(v)


class AttendeeIn(BaseModel):
    username: Username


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
    status: Literal["confirmed", "cancelled"] = "confirmed"


def booking_out(row: sqlite3.Row) -> Booking:
    return Booking(
        status=row["status"],
        id=row["id"],
        room_id=row["room_id"],
        title=row["title"],
        start=parse(row["start"]),
        end=parse(row["end"]),
        created_at=parse(row["created_at"]),
    )


def room_out(row: sqlite3.Row) -> Room:
    return Room(
        id=row["id"], name=row["name"], capacity=row["capacity"], building_id=row["building_id"]
    )


def reject_nulls(patch: BaseModel) -> dict:
    data = patch.model_dump(exclude_unset=True)
    for k, v in data.items():
        if v is None and k != "building_id":
            raise HTTPException(422, f"{k} must not be null")
    return data


def check_building(conn, building_id: int | None):
    if building_id is not None and not conn.execute(
        "SELECT 1 FROM buildings WHERE id = ?", (building_id,)
    ).fetchone():
        raise HTTPException(422, "building_id does not refer to an existing building")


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
        'SELECT id FROM bookings WHERE status = \'confirmed\' AND room_id = ? AND start < ? AND "end" > ? AND id != ?',
        (room_id, fmt(end), fmt(start), exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row:
        raise HTTPException(409, "Room is already booked for that time slot")


def is_attendee(conn, booking_id: int, user_id: int) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM attendees WHERE booking_id = ? AND user_id = ?", (booking_id, user_id)
        ).fetchone()
    )


def check_user_limit(conn, user_id: int, start: datetime, exclude_id: int | None):
    if start <= now_utc():
        return
    count = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE status = 'confirmed' AND user_id = ? AND start > ? AND id != ?",
        (user_id, fmt(now_utc()), exclude_id if exclude_id is not None else -1),
    ).fetchone()[0]
    if count >= MAX_UPCOMING:
        raise HTTPException(409, f"You can have at most {MAX_UPCOMING} upcoming bookings")


# ---------- rooms ----------

@app.get("/admin/users", response_model=list[UserOut], dependencies=[Depends(require_admin)])
def list_users(conn: sqlite3.Connection = Depends(get_db)):
    return [
        UserOut(id=r["id"], username=r["username"])
        for r in conn.execute("SELECT id, username FROM users ORDER BY id")
    ]


@app.post("/rooms", response_model=Room, status_code=201, dependencies=[Depends(require_admin)])
def create_room(body: RoomIn, conn: sqlite3.Connection = Depends(get_db)):
    conn.execute("BEGIN IMMEDIATE")
    try:
        check_unique_name(conn, body.name, None)
        check_building(conn, body.building_id)
        cur = conn.execute(
            "INSERT INTO rooms (name, capacity, building_id) VALUES (?, ?, ?)",
            (body.name, body.capacity, body.building_id),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Room(
        id=cur.lastrowid, name=body.name, capacity=body.capacity, building_id=body.building_id
    )


@app.get("/rooms", response_model=list[Room], dependencies=[Depends(current_user)])
def list_rooms(
    min_capacity: int | None = None,
    building_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
):
    where, params = [], []
    if min_capacity is not None:
        where.append("capacity >= ?")
        params.append(min_capacity)
    if building_id is not None:
        where.append("building_id = ?")
        params.append(building_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    rows = conn.execute(f"SELECT * FROM rooms {clause} ORDER BY id", params)
    return [room_out(r) for r in rows]


@app.get("/rooms/{room_id}", response_model=Room, dependencies=[Depends(current_user)])
def get_room(room_id: int, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Room not found")
    return room_out(row)


@app.patch("/rooms/{room_id}", response_model=Room, dependencies=[Depends(require_admin)])
def update_room(room_id: int, body: RoomPatch, conn: sqlite3.Connection = Depends(get_db)):
    data = reject_nulls(body)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Room not found")
        if "name" in data:
            check_unique_name(conn, data["name"], room_id)
        if "building_id" in data:
            check_building(conn, data["building_id"])
        if data:
            sets = ", ".join(f"{k} = ?" for k in data)
            conn.execute(f"UPDATE rooms SET {sets} WHERE id = ?", (*data.values(), room_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_room(room_id, conn)


@app.delete("/rooms/{room_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_room(room_id: int, conn: sqlite3.Connection = Depends(get_db)):
    cur = conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "Room not found")
    return Response(status_code=204)


# ---------- buildings ----------

@app.post("/buildings", response_model=Building, status_code=201, dependencies=[Depends(require_admin)])
def create_building(body: BuildingIn, conn: sqlite3.Connection = Depends(get_db)):
    cur = conn.execute("INSERT INTO buildings (name) VALUES (?)", (body.name,))
    return Building(id=cur.lastrowid, name=body.name)


@app.get("/buildings", response_model=list[Building], dependencies=[Depends(current_user)])
def list_buildings(conn: sqlite3.Connection = Depends(get_db)):
    return [
        Building(id=r["id"], name=r["name"])
        for r in conn.execute("SELECT * FROM buildings ORDER BY id")
    ]


@app.get("/buildings/{building_id}", response_model=Building, dependencies=[Depends(current_user)])
def get_building(building_id: int, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM buildings WHERE id = ?", (building_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Building not found")
    return Building(id=row["id"], name=row["name"])


@app.delete("/buildings/{building_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_building(
    building_id: int, force: bool = False, conn: sqlite3.Connection = Depends(get_db)
):
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM buildings WHERE id = ?", (building_id,)).fetchone():
            raise HTTPException(404, "Building not found")
        has_rooms = conn.execute(
            "SELECT 1 FROM rooms WHERE building_id = ?", (building_id,)
        ).fetchone()
        if has_rooms and not force:
            raise HTTPException(409, "Building still has rooms; use force=true to delete them too")
        conn.execute("DELETE FROM rooms WHERE building_id = ?", (building_id,))
        conn.execute("DELETE FROM buildings WHERE id = ?", (building_id,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Response(status_code=204)


# ---------- bookings ----------

@app.post("/bookings",response_model=Booking, status_code=201)
def create_booking(
    body: BookingIn,
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    if body.start < now_utc():
        raise HTTPException(422, "start must not be in the past")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM rooms WHERE id = ?", (body.room_id,)).fetchone():
            raise HTTPException(404, "Room not found")
        check_slot(conn, body.room_id, body.start, body.end, None)
        check_user_limit(conn, user_id, body.start, None)
        created = now_utc()
        cur = conn.execute(
            'INSERT INTO bookings (room_id, title, start, "end", created_at, user_id) VALUES (?, ?, ?, ?, ?, ?)',
            (body.room_id, body.title, fmt(body.start), fmt(body.end), fmt(created), user_id),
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
def list_bookings(
    response: Response,
    all: bool = False,
    attending: bool = False,
    include_cancelled: bool = False,
    room_id: int | None = None,
    q: str | None = None,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    where, params = [], []
    if all:
        if not is_admin(conn, user_id):
            raise HTTPException(403, "Admin only")
    elif not attending:
        where.append("user_id = ?")
        params.append(user_id)
    if attending:
        where.append("id IN (SELECT booking_id FROM attendees WHERE user_id = ?)")
        params.append(user_id)
    if not include_cancelled:
        where.append("status = 'confirmed'")
    if room_id is not None:
        where.append("room_id = ?")
        params.append(room_id)
    if q:
        conn.create_function("casefold", 1, lambda s: s.casefold(), deterministic=True)
        where.append("instr(casefold(title), ?) > 0")
        params.append(q.casefold())
    if from_ is not None:
        where.append('"end" > ?')
        params.append(fmt(from_))
    if to is not None:
        where.append("start < ?")
        params.append(fmt(to))
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    total = conn.execute(f"SELECT COUNT(*) FROM bookings {clause}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM bookings {clause} ORDER BY id LIMIT ? OFFSET ?", (*params, limit, offset)
    )
    response.headers["X-Total-Count"] = str(total)
    return [booking_out(r) for r in rows]


def iso_z(s: str) -> str:
    return parse(s).isoformat().replace("+00:00", "Z")


@app.get("/bookings/export.csv")
def export_bookings(
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    rows = conn.execute(
        'SELECT b.id, r.name AS room, b.title, b.start, b."end", b.status '
        "FROM bookings b JOIN rooms r ON r.id = b.room_id WHERE b.user_id = ? ORDER BY b.id",
        (user_id,),
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "room", "title", "start", "end", "status"])
    for r in rows:
        writer.writerow(
            [r["id"], r["room"], r["title"], iso_z(r["start"]), iso_z(r["end"]), r["status"]]
        )
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="bookings.csv"'},
    )


class Stats(BaseModel):
    total: int
    upcoming: int
    cancelled: int
    hours_booked: float


@app.get("/stats", response_model=Stats)
def stats(
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    now = fmt(now_utc())
    total = upcoming = cancelled = 0
    seconds = 0.0
    for r in conn.execute(
        'SELECT start, "end", status FROM bookings WHERE user_id = ?', (user_id,)
    ):
        if r["status"] == "cancelled":
            cancelled += 1
            continue
        total += 1
        if r["start"] > now:
            upcoming += 1
        seconds += (parse(r["end"]) - parse(r["start"])).total_seconds()
    return Stats(total=total, upcoming=upcoming, cancelled=cancelled, hours_booked=seconds / 3600)


@app.get("/bookings/{booking_id}", response_model=Booking)
def get_booking(
    booking_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    row = conn.execute(
        "SELECT * FROM bookings WHERE id = ? AND (user_id = ? OR id IN "
        "(SELECT booking_id FROM attendees WHERE user_id = ?))",
        (booking_id, user_id, user_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Booking not found")
    return booking_out(row)


@app.post("/bookings/{booking_id}/attendees", response_model=UserOut, status_code=201)
def add_attendee(
    booking_id: int,
    body: AttendeeIn,
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    conn.execute("BEGIN IMMEDIATE")
    try:
        booking = conn.execute(
            "SELECT status, room_id FROM bookings WHERE id = ? AND user_id = ?",
            (booking_id, user_id),
        ).fetchone()
        if not booking:
            raise HTTPException(404, "Booking not found")
        if booking["status"] == "cancelled":
            raise HTTPException(409, "Cannot add attendees to a cancelled booking")
        invitee = conn.execute(
            "SELECT id, username FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if not invitee:
            raise HTTPException(404, "User not found")
        if invitee["id"] == user_id or is_attendee(conn, booking_id, invitee["id"]):
            raise HTTPException(409, "User is already part of this booking")
        capacity = conn.execute(
            "SELECT capacity FROM rooms WHERE id = ?", (booking["room_id"],)
        ).fetchone()["capacity"]
        count = conn.execute(
            "SELECT COUNT(*) FROM attendees WHERE booking_id = ?", (booking_id,)
        ).fetchone()[0]
        if 1 + count + 1 > capacity:
            raise HTTPException(409, "Room capacity exceeded")
        conn.execute(
            "INSERT INTO attendees (booking_id, user_id) VALUES (?, ?)", (booking_id, invitee["id"])
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return UserOut(id=invitee["id"], username=invitee["username"])


@app.patch("/bookings/{booking_id}", response_model=Booking)
def update_booking(
    booking_id: int,
    body: BookingPatch,
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    data = reject_nulls(body)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM bookings WHERE id = ? AND user_id = ? AND status = 'confirmed'",
            (booking_id, user_id),
        ).fetchone()
        if not row:
            if is_attendee(conn, booking_id, user_id):
                raise HTTPException(403, "Attendees cannot modify a booking")
            raise HTTPException(404, "Booking not found")
        start = data.get("start", parse(row["start"]))
        end = data.get("end", parse(row["end"]))
        if "start" in data or "end" in data:
            check_slot(conn, row["room_id"], start, end, booking_id)
            check_user_limit(conn, user_id, start, booking_id)
        title = data.get("title", row["title"])
        conn.execute(
            'UPDATE bookings SET title = ?, start = ?, "end" = ? WHERE id = ?',
            (title, fmt(start), fmt(end), booking_id),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_booking(booking_id, conn, user_id)


@app.delete("/bookings/{booking_id}", status_code=204)
def delete_booking(
    booking_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    user_id: int = Depends(current_user),
):
    conn.execute("BEGIN IMMEDIATE")
    try:
        if is_admin(conn, user_id):
            row = conn.execute(
                "SELECT start FROM bookings WHERE id = ? AND status = 'confirmed'", (booking_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT start FROM bookings WHERE id = ? AND user_id = ? AND status = 'confirmed'",
                (booking_id, user_id),
            ).fetchone()
        if not row:
            if is_attendee(conn, booking_id, user_id):
                raise HTTPException(403, "Attendees cannot cancel a booking")
            raise HTTPException(404, "Booking not found")
        if parse(row["start"]) <= now_utc():
            raise HTTPException(409, "A booking that has already started cannot be cancelled")
        conn.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Response(status_code=204)
