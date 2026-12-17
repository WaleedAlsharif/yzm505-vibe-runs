import base64
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, StringConstraints, field_validator, model_validator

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
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    permission TEXT NOT NULL CHECK (permission IN ('view', 'edit')),
    PRIMARY KEY (task_id, user_id)
)
"""

TOKEN_TTL_SECONDS = 60 * 60 * 24
_FALLBACK_SECRET = secrets.token_bytes(32)


def _secret() -> bytes:
    key = os.environ.get("SECRET_KEY")
    return key.encode() if key else _FALLBACK_SECRET


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


@contextmanager
def db():
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(USERS_SCHEMA)
        conn.execute(PROJECTS_SCHEMA)
        conn.execute(SCHEMA)
        conn.execute(SHARES_SCHEMA)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)")]
        if "user_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN user_id INTEGER REFERENCES users(id)")
        if "project_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN project_id INTEGER REFERENCES projects(id)")
        if "priority" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'medium'")
        if "deleted_at" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN deleted_at TEXT")
        yield conn
        conn.commit()
    finally:
        conn.close()


class Status(str, Enum):
    todo = "todo"
    in_progress = "in_progress"
    done = "done"


class Priority(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


MAX_IN_PROGRESS = 3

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
    def _due_not_past(cls, v):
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

    @model_validator(mode="after")
    def _no_null_required(self):
        for f in ("title", "status", "priority"):
            if f in self.model_fields_set and getattr(self, f) is None:
                raise ValueError(f"{f} cannot be null")
        return self


class ShareCreate(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    permission: Literal["view", "edit"]


class ShareOut(BaseModel):
    task_id: int
    username: str
    permission: Literal["view", "edit"]


class Task(BaseModel):
    id: int
    title: str
    description: Optional[str]
    status: Status
    priority: Priority
    due_date: Optional[date]
    created_at: datetime
    project_id: Optional[int] = None


ProjectName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ProjectCreate(BaseModel):
    name: ProjectName


class Project(BaseModel):
    id: int
    name: str


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${h.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    salt_hex, h_hex = stored.split("$")
    h = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(h, bytes.fromhex(h_hex))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _make_token(user_id: int) -> str:
    payload = _b64(json.dumps({"sub": user_id, "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def _read_token(token: str) -> Optional[int]:
    try:
        payload, sig = token.split(".")
        expected = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(_unb64(payload))
        if data["exp"] < time.time():
            return None
        return int(data["sub"])
    except (ValueError, KeyError, TypeError):
        return None


bearer = HTTPBearer(auto_error=False)


def current_user_id(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
) -> int:
    unauthorized = HTTPException(
        status_code=401,
        detail="Invalid or missing token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if creds is None:
        raise unauthorized
    user_id = _read_token(creds.credentials)
    if user_id is None:
        raise unauthorized
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
            raise unauthorized
    return user_id


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class UserOut(BaseModel):
    id: int
    username: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


@app.post("/auth/register", response_model=UserOut, status_code=201)
def register(body: Credentials):
    with db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                (body.username, _hash_password(body.password)),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="Username already taken")
        return {"id": cur.lastrowid, "username": body.username}


@app.post("/auth/login", response_model=TokenOut)
def login(body: Credentials):
    with db() as conn:
        row = conn.execute(
            "SELECT id, password_hash FROM users WHERE username = ?", (body.username,)
        ).fetchone()
    if row is None or not _verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {"access_token": _make_token(row["id"]), "token_type": "bearer"}


def _get(conn, task_id: int, user_id: int, trashed: bool = False) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND user_id = ? AND deleted_at IS "
        + ("NOT NULL" if trashed else "NULL"),
        (task_id, user_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return row


def _get_accessible(conn, task_id: int, user_id: int) -> tuple[sqlite3.Row, str]:
    """Return (task, permission) where permission is 'owner', 'edit' or 'view'."""
    row = conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND deleted_at IS NULL", (task_id,)
    ).fetchone()
    if row is not None:
        if row["user_id"] == user_id:
            return row, "owner"
        share = conn.execute(
            "SELECT permission FROM task_shares WHERE task_id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
        if share is not None:
            return row, share["permission"]
    raise HTTPException(status_code=404, detail="Task not found")


def _check_project(conn, project_id: Optional[int], user_id: int) -> None:
    if project_id is None:
        return
    row = conn.execute(
        "SELECT 1 FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=422, detail="project_id is not one of your projects")


def _check_in_progress_limit(conn, user_id: int, exclude_task_id: Optional[int] = None) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    count = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND status = 'in_progress' AND deleted_at IS NULL AND id IS NOT ?",
        (user_id, exclude_task_id),
    ).fetchone()[0]
    if count >= MAX_IN_PROGRESS:
        raise HTTPException(
            status_code=409,
            detail=f"At most {MAX_IN_PROGRESS} tasks can be in progress at once",
        )


@app.post("/projects", response_model=Project, status_code=201)
def create_project(body: ProjectCreate, user_id: int = Depends(current_user_id)):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO projects (name, user_id) VALUES (?, ?)", (body.name, user_id)
        )
        return {"id": cur.lastrowid, "name": body.name}


@app.get("/projects", response_model=list[Project])
def list_projects(user_id: int = Depends(current_user_id)):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, name FROM projects WHERE user_id = ? ORDER BY id", (user_id,)
        )
        return [dict(r) for r in rows]


def _get_project(conn, project_id: int, user_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return row


@app.get("/projects/{project_id}", response_model=Project)
def get_project(project_id: int, user_id: int = Depends(current_user_id)):
    with db() as conn:
        return dict(_get_project(conn, project_id, user_id))


@app.delete("/projects/{project_id}", status_code=204)
def delete_project(
    project_id: int, force: bool = False, user_id: int = Depends(current_user_id)
):
    with db() as conn:
        _get_project(conn, project_id, user_id)
        count = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE project_id = ? AND deleted_at IS NULL",
            (project_id,),
        ).fetchone()[0]
        if count and not force:
            raise HTTPException(status_code=409, detail="Project still has tasks")
        conn.execute(
            "DELETE FROM task_shares WHERE task_id IN (SELECT id FROM tasks WHERE project_id = ?)",
            (project_id,),
        )
        conn.execute("DELETE FROM tasks WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    return Response(status_code=204)


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate, user_id: int = Depends(current_user_id)):
    with db() as conn:
        _check_project(conn, body.project_id, user_id)
        if body.status == Status.in_progress:
            _check_in_progress_limit(conn, user_id)
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, priority, due_date, created_at,"
            " user_id, project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                body.title,
                body.description,
                body.status.value,
                body.priority.value,
                body.due_date.isoformat() if body.due_date else None,
                datetime.now(timezone.utc).isoformat(),
                user_id,
                body.project_id,
            ),
        )
        return dict(_get(conn, cur.lastrowid, user_id))


def _is_admin(conn, user_id: int) -> bool:
    admin = os.environ.get("ADMIN_USERNAME")
    if not admin:
        return False
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and row["username"] == admin


@app.get("/admin/users", response_model=list[UserOut])
def admin_list_users(user_id: int = Depends(current_user_id)):
    with db() as conn:
        if not _is_admin(conn, user_id):
            raise HTTPException(status_code=403, detail="Admin only")
        return [dict(r) for r in conn.execute("SELECT id, username FROM users ORDER BY id")]


@app.get("/tasks", response_model=list[Task])
def list_tasks(
    response: Response,
    all: bool = False,
    status: Optional[Status] = None,
    q: Optional[str] = None,
    due_before: Optional[date] = None,
    project_id: Optional[int] = None,
    shared: bool = False,
    sort: Optional[Literal["priority"]] = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user_id: int = Depends(current_user_id),
):
    if all and shared:
        raise HTTPException(status_code=422, detail="all and shared cannot be combined")
    with db() as conn:
        clauses, params = ["deleted_at IS NULL"], []
        if shared:
            clauses.append("id IN (SELECT task_id FROM task_shares WHERE user_id = ?)")
            params.append(user_id)
        elif all:
            if not _is_admin(conn, user_id):
                raise HTTPException(status_code=403, detail="Admin only")
        else:
            clauses.append("user_id = ?")
            params.append(user_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR COALESCE(description, '') LIKE ? ESCAPE '\\')"
            )
            params += [f"%{escaped}%"] * 2
        if due_before is not None:
            clauses.append("due_date IS NOT NULL AND due_date < ?")
            params.append(due_before.isoformat())
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        total = conn.execute(f"SELECT COUNT(*) FROM tasks{where}", params).fetchone()[0]
        order = "id"
        if sort == "priority":
            order = (
                "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,"
                " due_date IS NULL, due_date, id"
            )
        rows = conn.execute(
            f"SELECT * FROM tasks{where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        response.headers["X-Total-Count"] = str(total)
        return [dict(r) for r in rows]


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in "=+-@\t\r":
        return "'" + text
    return text


@app.get("/tasks/export.csv")
def export_tasks(user_id: int = Depends(current_user_id)):
    with db() as conn:
        rows = conn.execute(
            "SELECT t.id, t.title, t.status, t.priority, t.due_date, p.name AS project"
            " FROM tasks t LEFT JOIN projects p ON p.id = t.project_id"
            " WHERE t.user_id = ? AND t.deleted_at IS NULL ORDER BY t.id",
            (user_id,),
        ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["id", "title", "status", "priority", "due_date", "project"])
    for r in rows:
        writer.writerow(
            [r["id"], _csv_safe(r["title"]), r["status"], r["priority"],
             r["due_date"] or "", _csv_safe(r["project"])]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="tasks.csv"'},
    )


@app.get("/stats")
def stats(user_id: int = Depends(current_user_id)):
    with db() as conn:
        by_status = {s.value: 0 for s in Status}
        for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks"
            " WHERE user_id = ? AND deleted_at IS NULL GROUP BY status",
            (user_id,),
        ):
            by_status[r["status"]] = r["n"]
        overdue = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND deleted_at IS NULL"
            " AND status != 'done' AND due_date IS NOT NULL AND due_date < ?",
            (user_id, date.today().isoformat()),
        ).fetchone()[0]
    return {"total": sum(by_status.values()), "by_status": by_status, "overdue": overdue}


@app.get("/tasks/trash", response_model=list[Task])
def list_trash(user_id: int = Depends(current_user_id)):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND deleted_at IS NOT NULL ORDER BY id",
            (user_id,),
        )
        return [dict(r) for r in rows]


@app.post("/tasks/{task_id}/restore", response_model=Task)
def restore_task(task_id: int, user_id: int = Depends(current_user_id)):
    with db() as conn:
        task = _get(conn, task_id, user_id, trashed=True)
        if task["status"] == Status.in_progress.value:
            _check_in_progress_limit(conn, user_id, exclude_task_id=task_id)
        conn.execute("UPDATE tasks SET deleted_at = NULL WHERE id = ?", (task_id,))
        return dict(_get(conn, task_id, user_id))


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int, user_id: int = Depends(current_user_id)):
    with db() as conn:
        return dict(_get_accessible(conn, task_id, user_id)[0])


@app.post("/tasks/{task_id}/share", response_model=ShareOut, status_code=201)
def share_task(
    task_id: int, body: ShareCreate, user_id: int = Depends(current_user_id)
):
    with db() as conn:
        _get(conn, task_id, user_id)
        target = conn.execute(
            "SELECT id FROM users WHERE username = ?", (body.username,)
        ).fetchone()
        if target is None:
            raise HTTPException(status_code=404, detail="User not found")
        if target["id"] == user_id:
            raise HTTPException(status_code=422, detail="Cannot share a task with yourself")
        conn.execute(
            "INSERT INTO task_shares (task_id, user_id, permission) VALUES (?, ?, ?)"
            " ON CONFLICT(task_id, user_id) DO UPDATE SET permission = excluded.permission",
            (task_id, target["id"], body.permission),
        )
        return {"task_id": task_id, "username": body.username, "permission": body.permission}


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(
    task_id: int, body: TaskUpdate, user_id: int = Depends(current_user_id)
):
    with db() as conn:
        current, permission = _get_accessible(conn, task_id, user_id)
        if permission == "view":
            raise HTTPException(status_code=403, detail="Read-only access to this task")
        owner_id = current["user_id"]
        if "project_id" in body.model_fields_set:
            _check_project(conn, body.project_id, owner_id)
        if body.status == Status.in_progress and current["status"] != Status.in_progress.value:
            _check_in_progress_limit(conn, owner_id, exclude_task_id=task_id)
        values = {}
        for f in body.model_fields_set:
            v = getattr(body, f)
            if isinstance(v, Enum):
                v = v.value
            elif isinstance(v, date):
                v = v.isoformat()
            values[f] = v
        if values:
            cols = ", ".join(f"{c} = ?" for c in values)
            conn.execute(
                f"UPDATE tasks SET {cols} WHERE id = ?", (*values.values(), task_id)
            )
        return dict(_get_accessible(conn, task_id, user_id)[0])


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(
    task_id: int, permanent: bool = False, user_id: int = Depends(current_user_id)
):
    with db() as conn:
        admin = _is_admin(conn, user_id)
        where = "id = ?" if admin else "id = ? AND user_id = ?"
        args = (task_id,) if admin else (task_id, user_id)
        row = conn.execute(f"SELECT deleted_at FROM tasks WHERE {where}", args).fetchone()
        if row is None:
            shared = conn.execute(
                "SELECT 1 FROM task_shares s JOIN tasks t ON t.id = s.task_id"
                " WHERE s.task_id = ? AND s.user_id = ? AND t.deleted_at IS NULL",
                (task_id, user_id),
            ).fetchone()
            if shared is not None:
                raise HTTPException(status_code=403, detail="Only the owner can delete this task")
        if row is None or (row["deleted_at"] is not None and not permanent):
            raise HTTPException(status_code=404, detail="Task not found")
        if permanent:
            conn.execute("DELETE FROM task_shares WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        else:
            conn.execute(
                "UPDATE tasks SET deleted_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), task_id),
            )
    return Response(status_code=204)
