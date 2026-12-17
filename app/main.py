import base64
import csv
import hashlib
import io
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
    priority TEXT NOT NULL DEFAULT 'medium',
    due_date TEXT,
    created_at TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id),
    project_id INTEGER REFERENCES projects(id),
    deleted_at TEXT
)
"""

PROJECTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id)
)
"""

USERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
)
"""

SHARES_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_shares (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    permission TEXT NOT NULL,
    PRIMARY KEY (task_id, user_id)
)
"""

META_SCHEMA ="CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

TOKEN_TTL_SECONDS = 24 * 3600
MAX_IN_PROGRESS = 3


class Status(str, Enum):
    todo = "todo"
    in_progress = "in_progress"
    done = "done"


class Priority(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


class SortBy(str, Enum):
    priority = "priority"


class Permission(str, Enum):
    view = "view"
    edit = "edit"


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class TaskCreate(BaseModel):
    title: Title
    description: Optional[str] = None
    status: Status = Status.todo
    priority: Priority = Priority.medium
    due_date: Optional[date] = None
    project_id: Optional[int] = None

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
    priority: Optional[Priority] = None
    due_date: Optional[date] = None
    project_id: Optional[int] = None

    @field_validator("title", "status", "priority")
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
    priority: Priority
    due_date: Optional[date] = None
    created_at: datetime
    project_id: Optional[int] = None


ProjectName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ProjectCreate(BaseModel):
    name: ProjectName


class Project(BaseModel):
    id: int
    name: str


class ShareCreate(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    permission: Permission


class Share(BaseModel):
    task_id: int
    username: str
    permission: Permission


class Stats(BaseModel):
    total: int
    by_status: dict[str, int]
    overdue: int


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
    conn.execute(PROJECTS_SCHEMA)
    conn.execute(SCHEMA)
    conn.execute(SHARES_SCHEMA)
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)")]
    if "user_id" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN user_id INTEGER REFERENCES users(id)")
    if "project_id" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN project_id INTEGER REFERENCES projects(id)")
    if "priority" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'medium'")
    if "deleted_at" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN deleted_at TEXT")
    return conn


def _check_project(conn: sqlite3.Connection, project_id: Optional[int], user_id: int) -> None:
    if project_id is None:
        return
    row = conn.execute(
        "SELECT 1 FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(422, "project_id must be one of your own projects")


def _check_in_progress_limit(conn: sqlite3.Connection, user_id: int) -> None:
    count = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND status = 'in_progress' AND deleted_at IS NULL", (user_id,)
    ).fetchone()[0]
    if count >= MAX_IN_PROGRESS:
        raise HTTPException(409, f"At most {MAX_IN_PROGRESS} tasks can be in_progress at once")


def _task_access(conn: sqlite3.Connection, task_id: int, user_id: int):
    """Return (row, role) with role 'owner', 'edit' or 'view'; (None, None) if no access."""
    row = conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND deleted_at IS NULL", (task_id,)
    ).fetchone()
    if row is None:
        return None, None
    if row["user_id"] == user_id:
        return row, "owner"
    share = conn.execute(
        "SELECT permission FROM task_shares WHERE task_id = ? AND user_id = ?", (task_id, user_id)
    ).fetchone()
    if share is None:
        return None, None
    return row, share["permission"]


def _row_to_task(row: sqlite3.Row) -> Task:
    data = dict(row)
    data.pop("user_id", None)
    data.pop("deleted_at", None)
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


@app.post("/projects", response_model=Project, status_code=201)
def create_project(body: ProjectCreate, user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO projects (name, user_id) VALUES (?, ?)", (body.name, user_id)
        )
    return Project(id=cur.lastrowid, name=body.name)


@app.get("/projects", response_model=list[Project])
def list_projects(user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT id, name FROM projects WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()
    return [Project(**dict(r)) for r in rows]


@app.get("/projects/{project_id}", response_model=Project)
def get_project(project_id: int, user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT id, name FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Project not found")
    return Project(**dict(row))


@app.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: int, force: bool = False, user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn, conn:
        row = conn.execute(
            "SELECT 1 FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Project not found")
        count = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE project_id = ? AND deleted_at IS NULL", (project_id,)
        ).fetchone()[0]
        if count and not force:
            raise HTTPException(409, "Project still has tasks; use force=true to delete them too")
        conn.execute(
            "DELETE FROM task_shares WHERE task_id IN (SELECT id FROM tasks WHERE project_id = ?)",
            (project_id,),
        )
        conn.execute("DELETE FROM tasks WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    return Response(status_code=204)


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate, user_id: int = Depends(current_user_id)):
    created_at = datetime.now(timezone.utc).isoformat()
    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_project(conn, body.project_id, user_id)
        if body.status == Status.in_progress:
            _check_in_progress_limit(conn, user_id)
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, priority, due_date, created_at, user_id, project_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                body.title,
                body.description,
                body.status.value,
                body.priority.value,
                body.due_date.isoformat() if body.due_date else None,
                created_at,
                user_id,
                body.project_id,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_task(row)


@app.get("/tasks", response_model=list[Task])
def list_tasks(
    response: Response,
    all: bool = False,
    shared: bool = False,
    status: Optional[Status] = None,
    q: Optional[str] = None,
    due_before: Optional[date] = None,
    project_id: Optional[int] = None,
    sort: Optional[SortBy] = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user_id: int = Depends(current_user_id),
):
    if all and not _is_admin(user_id):
        raise HTTPException(403, "Admin only")
    if all and shared:
        raise HTTPException(422, "all and shared cannot be combined")
    where, params = ["deleted_at IS NULL"], []
    if shared:
        where.append("id IN (SELECT task_id FROM task_shares WHERE user_id = ?)")
        params.append(user_id)
    elif not all:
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
    if project_id is not None:
        where.append("project_id = ?")
        params.append(project_id)
    clause = " WHERE " + " AND ".join(where)
    order = "id"
    if sort == SortBy.priority:
        order = (
            "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
            "due_date IS NULL, due_date, id"
        )
    with closing(_connect()) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM tasks{clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM tasks{clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return [_row_to_task(r) for r in rows]


@app.get("/tasks/trash", response_model=list[Task])
def list_trash(user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND deleted_at IS NOT NULL "
            "ORDER BY deleted_at DESC, id",
            (user_id,),
        ).fetchall()
    return [_row_to_task(r) for r in rows]


def _csv_safe(value: Optional[str]) -> str:
    if value is None:
        return ""
    if value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@app.get("/tasks/export.csv")
def export_tasks_csv(user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT t.id, t.title, t.status, t.priority, t.due_date, p.name AS project "
            "FROM tasks t LEFT JOIN projects p ON p.id = t.project_id "
            "WHERE t.user_id = ? AND t.deleted_at IS NULL ORDER BY t.id",
            (user_id,),
        ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "title", "status", "priority", "due_date", "project"])
    for r in rows:
        writer.writerow([
            r["id"],
            _csv_safe(r["title"]),
            r["status"],
            r["priority"],
            r["due_date"] or "",
            _csv_safe(r["project"]),
        ])
    return Response(content=buf.getvalue(), media_type="text/csv")


@app.get("/stats", response_model=Stats)
def stats(user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        counts = {
            r["status"]: r["n"]
            for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM tasks "
                "WHERE user_id = ? AND deleted_at IS NULL GROUP BY status",
                (user_id,),
            )
        }
        overdue = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND deleted_at IS NULL "
            "AND status != 'done' AND due_date IS NOT NULL AND due_date < ?",
            (user_id, date.today().isoformat()),
        ).fetchone()[0]
    by_status = {s.value: counts.get(s.value, 0) for s in Status}
    return Stats(total=sum(by_status.values()), by_status=by_status, overdue=overdue)


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int, user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn:
        row, _ = _task_access(conn, task_id, user_id)
    if row is None:
        raise HTTPException(404, "Task not found")
    return _row_to_task(row)


@app.post("/tasks/{task_id}/share", response_model=Share, status_code=201)
def share_task(task_id: int, body: ShareCreate, user_id: int = Depends(current_user_id)):
    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row, role = _task_access(conn, task_id, user_id)
        if role != "owner":
            raise HTTPException(404, "Task not found")
        target = conn.execute(
            "SELECT id, username FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if target is None:
            raise HTTPException(404, "User not found")
        if target["id"] == user_id:
            raise HTTPException(422, "Cannot share a task with yourself")
        conn.execute(
            "INSERT INTO task_shares (task_id, user_id, permission) VALUES (?, ?, ?) "
            "ON CONFLICT(task_id, user_id) DO UPDATE SET permission = excluded.permission",
            (task_id, target["id"], body.permission.value),
        )
    return Share(task_id=task_id, username=target["username"], permission=body.permission)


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
        conn.execute("BEGIN IMMEDIATE")
        current, role = _task_access(conn, task_id, user_id)
        if current is None:
            raise HTTPException(404, "Task not found")
        if role == "view":
            raise HTTPException(403, "Read-only access to this task")
        owner_id = current["user_id"]
        _check_project(conn, changes.get("project_id"), owner_id)
        if changes.get("status") == Status.in_progress.value:
            if current["status"] != Status.in_progress.value:
                _check_in_progress_limit(conn, owner_id)
        if changes:
            assignments = ", ".join(f"{k} = ?" for k in changes)
            conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                (*changes.values(), task_id),
            )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_task(row)


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, permanent: bool = False, user_id: int = Depends(current_user_id)):
    admin = _is_admin(user_id)
    owner = "" if admin else " AND user_id = ?"
    owner_params = () if admin else (user_id,)
    with closing(_connect()) as conn, conn:
        if permanent:
            conn.execute(
                f"DELETE FROM task_shares WHERE task_id IN (SELECT id FROM tasks WHERE id = ?{owner})",
                (task_id, *owner_params),
            )
            cur = conn.execute(f"DELETE FROM tasks WHERE id = ?{owner}", (task_id, *owner_params))
        else:
            cur = conn.execute(
                f"UPDATE tasks SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL{owner}",
                (datetime.now(timezone.utc).isoformat(), task_id, *owner_params),
            )
        if cur.rowcount == 0:
            shared = conn.execute(
                "SELECT 1 FROM task_shares WHERE task_id = ? AND user_id = ?", (task_id, user_id)
            ).fetchone()
            if shared is not None:
                raise HTTPException(403, "Only the owner can delete this task")
            raise HTTPException(404, "Task not found")
    return Response(status_code=204)


@app.post("/tasks/{task_id}/restore", response_model=Task)
def restore_task(task_id: int, user_id: int = Depends(current_user_id)):
    admin = _is_admin(user_id)
    owner = "" if admin else " AND user_id = ?"
    owner_params = () if admin else (user_id,)
    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"SELECT * FROM tasks WHERE id = ? AND deleted_at IS NOT NULL{owner}",
            (task_id, *owner_params),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Task not found")
        if row["status"] == Status.in_progress.value:
            _check_in_progress_limit(conn, row["user_id"])
        conn.execute("UPDATE tasks SET deleted_at = NULL WHERE id = ?", (task_id,))
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_task(row)
