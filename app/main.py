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
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

app = FastAPI(title="Task Manager")

_FALLBACK_SECRET = secrets.token_bytes(32)
TOKEN_TTL_SECONDS = 3600

USERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
)
"""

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


def db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must be a sqlite:/// URL")
    return url[len(prefix):]


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(USERS_SCHEMA)
    conn.execute(SCHEMA)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)")]
    if "user_id" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN user_id INTEGER REFERENCES users(id)")
    return conn


def secret_key() -> bytes:
    env = os.environ.get("SECRET_KEY")
    return env.encode() if env else _FALLBACK_SECRET


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$")
    digest = hashlib.scrypt(
        password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1
    )
    return hmac.compare_digest(digest, bytes.fromhex(digest_hex))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def create_token(user_id: int) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {"sub": str(user_id), "exp": int(time.time()) + TOKEN_TTL_SECONDS}
        ).encode()
    )
    sig = hmac.new(secret_key(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(sig)}"


def decode_token(token: str) -> Optional[int]:
    try:
        header, payload, sig = token.split(".")
        expected = hmac.new(
            secret_key(), f"{header}.{payload}".encode(), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            return None
        data = json.loads(_unb64(payload))
        if data["exp"] < time.time():
            return None
        return int(data["sub"])
    except (ValueError, KeyError, TypeError):
        return None


def current_user_id(request: Request) -> int:
    unauthorized = HTTPException(
        status_code=401,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise unauthorized
    user_id = decode_token(token.strip())
    if user_id is None:
        raise unauthorized
    with closing(connect()) as conn:
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
            raise unauthorized
    return user_id


class Status(str, Enum):
    todo = "todo"
    in_progress = "in_progress"
    done = "done"


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class UserOut(BaseModel):
    id: int
    username: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class TaskCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    description: Optional[str] = None
    status: Status = Status.todo
    due_date: Optional[date] = None

    @field_validator("due_date")
    @classmethod
    def due_date_not_past(cls, v):
        if v is not None and v < date.today():
            raise ValueError("due_date cannot be in the past")
        return v


class TaskUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = None
    status: Optional[Status] = None
    due_date: Optional[date] = None

    @model_validator(mode="after")
    def no_null_required(self):
        for f in ("title", "status"):
            if f in self.model_fields_set and getattr(self, f) is None:
                raise ValueError(f"{f} cannot be null")
        return self


class Task(BaseModel):
    id: int
    title: str
    description: Optional[str]
    status: Status
    due_date: Optional[date]
    created_at: datetime


@app.post("/auth/register", response_model=UserOut, status_code=201)
def register(body: Credentials):
    with closing(connect()) as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                (body.username, hash_password(body.password)),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="Username already taken")
        conn.commit()
        return {"id": cur.lastrowid, "username": body.username}


@app.post("/auth/login", response_model=TokenOut)
def login(body: Credentials):
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (body.username,)
        ).fetchone()
    if row is None or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {"access_token": create_token(row["id"]), "token_type": "bearer"}


def get_row(conn: sqlite3.Connection, task_id: int, user_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return row


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, due_date, created_at, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                body.title,
                body.description,
                body.status.value,
                body.due_date.isoformat() if body.due_date else None,
                datetime.now(timezone.utc).isoformat(),
                user_id,
            ),
        )
        conn.commit()
        return dict(get_row(conn, cur.lastrowid, user_id))


@app.get("/tasks", response_model=list[Task])
def list_tasks(user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tasks WHERE user_id = ? ORDER BY id", (user_id,)
            )
        ]


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        return dict(get_row(conn, task_id, user_id))


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(
    task_id: int, body: TaskUpdate, user_id: int = Depends(current_user_id)
):
    with closing(connect()) as conn:
        get_row(conn, task_id, user_id)
        changes = {}
        for field in body.model_fields_set:
            value = getattr(body, field)
            if isinstance(value, Enum):
                value = value.value
            elif isinstance(value, date):
                value = value.isoformat()
            changes[field] = value
        if changes:
            cols = ", ".join(f"{c} = ?" for c in changes)
            conn.execute(
                f"UPDATE tasks SET {cols} WHERE id = ?", (*changes.values(), task_id)
            )
            conn.commit()
        return dict(get_row(conn, task_id, user_id))


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, user_id: int = Depends(current_user_id)):
    with closing(connect()) as conn:
        get_row(conn, task_id, user_id)
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
    return Response(status_code=204)
