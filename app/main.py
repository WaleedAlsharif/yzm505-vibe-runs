import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, StringConstraints, field_validator

app = FastAPI(title="Task Manager")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'todo',
    due_date TEXT,
    created_at TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id)
)
"""

USERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
)
"""

META_SCHEMA = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

TOKEN_TTL_SECONDS = 24 * 3600


class Status(str, Enum):
    todo = "todo"
    in_progress = "in_progress"
    done = "done"


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class TaskCreate(BaseModel):
    title: Title
    description: Optional[str] = None
    status: Status = Status.todo
    due_date: Optional[date] = None

    @field_validator("due_date")
    @classmethod
    def not_in_past(cls, v):
        if v is not None and v < date.today():
            raise ValueError("due_date cannot be in the past")
        return v


class TaskUpdate(BaseModel):
    title: Optional[Title] = None
    description: Optional[str] = None
    status: Optional[Status] = None
    due_date: Optional[date] = None

    @field_validator("title", "status")
    @classmethod
    def not_null(cls, v):
        if v is None:
            raise ValueError("must not be null")
        return v


class Task(BaseModel):
    id: int
    title: str
    description: Optional[str] = None
    status: Status
    due_date: Optional[date] = None
    created_at: datetime


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class UserOut(BaseModel):
    id: int
    username: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(USERS_SCHEMA)
    conn.execute(META_SCHEMA)
    conn.execute(SCHEMA)
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)")]
    if "user_id" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN user_id INTEGER REFERENCES users(id)")
    return conn


def _row_to_task(row: sqlite3.Row) -> Task:
    data = dict(row)
    data.pop("user_id", None)
    return Task(**data)


def _secret(conn: sqlite3.Connection) -> bytes:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env.encode()
    conn.execute(
        "INSERT OR IGNORE INTO meta (key, value) VALUES ('secret', ?)",
        (secrets.token_hex(32),),
    )
    conn.commit()
    return conn.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()["value"].encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_scrypt(password, salt).hex()}"


def _verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt_hex)), bytes.fromhex(digest_hex))


def _sign(conn: sqlite3.Connection, payload: str) -> str:
    return _b64(hmac.new(_secret(conn), payload.encode(), hashlib.sha256).digest())


def _make_token(conn: sqlite3.Connection, user_id: int) -> str:
    claims = {"sub": user_id, "exp": int(time.time()) + TOKEN_TTL_SECONDS}
    payload = _b64(json.dumps(claims).encode())
    return f"{payload}.{_sign(conn, payload)}"


def _decode_token(conn: sqlite3.Connection, token: str) -> Optional[int]:
    try:
        payload, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(conn, payload)):
            return None
        claims = json.loads(_unb64(payload))
        if claims["exp"] < time.time():
            return None
        return int(claims["sub"])
    except (ValueError, KeyError, TypeError):
        return None


bearer = HTTPBearer(auto_error=False)


def current_user_id(creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> int:
    unauthorized = HTTPException(401, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    if creds is None:
        raise unauthorized
    with closing(_connect()) as conn:
        user_id = _decode_token(conn, creds.credentials)
        if user_id is None:
            raise unauthorized
        exists = conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone()
    if exists is None:
        raise unauthorized
    return user_id


def _is_admin(user_id: int) -> bool:
    admin_username = os.environ.get("ADMIN_USERNAME")
    if not admin_username:
        return False
    with closing(_connect()) as conn:
        row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and hmac.compare_digest(row["username"].encode(), admin_username.encode())


def require_admin(user_id: int = Depends(current_user_id)) -> int:
    if not _is_admin(user_id):
        raise HTTPException(403, "Admin only")
    return user_id


@app.get("/admin/users", response_model=list[UserOut])
def list_users(_: int = Depends(require_admin)):
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT id, username FROM users ORDER BY id").fetchall()
    return [UserOut(**dict(r)) for r in rows]


@app.post("/auth/register", response_model=UserOut, status_code=201)
def register(body: Credentials):
    password_hash = _hash_password(body.password)
    try:
        with closing(_connect()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                (body.username, password_hash),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Username already taken")
    return UserOut(id=cur.lastrowid, username=body.username)


@app.post("/auth/login", response_model=TokenOut)
def login(body: Credentials):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT id, password_hash FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if row is None or not _verify_password(body.password, row["password_hash"]):
            raise HTTPException(401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"})
        token = _make_token(conn, row["id"])
    return TokenOut(access_token=token)


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate, user_id: int = Depends(current_user_id)):
    created_at = datetime.now(timezone.utc).isoformat()
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, due_date, created_at, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                body.title,
                body.description,
                body.status.value,
                body.due_date.isoformat() if body.due_date else None,
                created_at,
                user_id,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_task(row)


@app.get("/tasks", response_model=list[Task])
def list_tasks(
    response: Response,
    all: bool = False,
    status: Optional[Status] = None,
    q: Optional[str] = None,
    due_before: Optional[date] = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user_id: int = Depends(current_user_id),
):
    if all and not _is_admin(user_id):
        raise HTTPException(403, "Admin only")
    where, params = [], []
    if not all:
        where.append("user_id = ?")
        params.append(user_id)
    if status is not None:
        where.append("status = ?")
        params.append(status.value)
    if q:
        pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')")
        params.extend([pattern, pattern])
    if due_before is not None:
        where.append("due_date < ?")
        params.append(due_before.isoformat())
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with closing(_connect()) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM tasks{clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM tasks{clause} ORDER BY id LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return [_row_to_task(r) for r in rows]


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int, user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Task not found")
    return _row_to_task(row)


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(task_id: int, body: TaskUpdate, user_id: int = Depends(current_user_id)):
    changes = {}
    for name in body.model_fields_set:
        value = getattr(body, name)
        if isinstance(value, Enum):
            value = value.value
        elif isinstance(value, date):
            value = value.isoformat()
        changes[name] = value
    with closing(_connect()) as conn, conn:
        if changes:
            assignments = ", ".join(f"{k} = ?" for k in changes)
            cur = conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ? AND user_id = ?",
                (*changes.values(), task_id, user_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(404, "Task not found")
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Task not found")
    return _row_to_task(row)


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, user_id: int = Depends(current_user_id)):
    admin = _is_admin(user_id)
    with closing(_connect()) as conn, conn:
        if admin:
            cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        else:
            cur = conn.execute(
                "DELETE FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
            )
    if cur.rowcount == 0:
        raise HTTPException(404, "Task not found")
    return Response(status_code=204)
