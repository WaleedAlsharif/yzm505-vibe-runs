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
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, StringConstraints, field_validator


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


class ShareCreate(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    permission: Literal["view", "edit"]


class Share(BaseModel):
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
    project_id: Optional[int]


class Stats(BaseModel):
    total: int
    by_status: dict[Status, int]
    overdue: int


class ProjectCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class Project(BaseModel):
    id: int
    name: str


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class UserOut(BaseModel):
    id: int
    username: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


TOKEN_TTL_SECONDS = 24 * 3600


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def get_db():
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL
        )"""
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'todo',
            due_date TEXT,
            created_at TEXT NOT NULL,
            user_id INTEGER REFERENCES users(id)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            user_id INTEGER NOT NULL REFERENCES users(id)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS task_shares (
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            permission TEXT NOT NULL,
            PRIMARY KEY (task_id, user_id)
        )"""
    )
    task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "user_id" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN user_id INTEGER REFERENCES users(id)")
    if "priority" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'medium'")
    if "project_id" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN project_id INTEGER REFERENCES projects(id)")
    if "deleted_at" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN deleted_at TEXT")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


app = FastAPI(title="Task Manager")


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$")
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(digest, bytes.fromhex(digest_hex))


_DUMMY_HASH = _hash_password("dummy")


def _secret(db: sqlite3.Connection) -> bytes:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env.encode()
    db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('secret', ?)", (secrets.token_hex(32),))
    db.commit()
    return db.execute("SELECT value FROM meta WHERE key = 'secret'").fetchone()["value"].encode()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _sign(db: sqlite3.Connection, payload: str) -> str:
    return _b64(hmac.new(_secret(db), payload.encode(), hashlib.sha256).digest())


def _make_token(db: sqlite3.Connection, user_id: int) -> str:
    payload = _b64(json.dumps({"sub": user_id, "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode())
    return f"{payload}.{_sign(db, payload)}"


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"})


def current_user_id(
    authorization: Optional[str] = Header(default=None),
    db: sqlite3.Connection = Depends(get_db),
) -> int:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    try:
        payload_b64, sig = token.split(".")
        if not hmac.compare_digest(sig, _sign(db, payload_b64)):
            raise ValueError
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
        if payload["exp"] < time.time():
            raise ValueError
        user_id = int(payload["sub"])
    except (ValueError, KeyError, TypeError):
        raise _unauthorized()
    if db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
        raise _unauthorized()
    return user_id


@app.post("/auth/register", response_model=UserOut, status_code=201)
def register(body: Credentials, db: sqlite3.Connection = Depends(get_db)):
    try:
        cur = db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (body.username, _hash_password(body.password)),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Username already taken")
    db.commit()
    return {"id": cur.lastrowid, "username": body.username}


@app.post("/auth/login", response_model=TokenOut)
def login(body: Credentials, db: sqlite3.Connection = Depends(get_db)):
    row = db.execute("SELECT * FROM users WHERE username = ?", (body.username,)).fetchone()
    ok = _verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
    if row is None or not ok:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return {"access_token": _make_token(db, row["id"]), "token_type": "bearer"}


def _is_admin(db: sqlite3.Connection, user_id: int) -> bool:
    admin_name = os.environ.get("ADMIN_USERNAME")
    if not admin_name:
        return False
    row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and row["username"] == admin_name


def require_admin(
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
) -> int:
    if not _is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="Admin only")
    return user_id


@app.get("/admin/users", response_model=list[UserOut])
def list_users(_: int = Depends(require_admin), db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT id, username FROM users ORDER BY id")]


def _get_row(db: sqlite3.Connection, task_id: int, user_id: int, trashed: bool = False) -> sqlite3.Row:
    null_check = "IS NOT NULL" if trashed else "IS NULL"
    row = db.execute(
        f"SELECT * FROM tasks WHERE id = ? AND user_id = ? AND deleted_at {null_check}", (task_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return row


def _get_row_with_access(db: sqlite3.Connection, task_id: int, user_id: int) -> tuple[sqlite3.Row, str]:
    row = db.execute("SELECT * FROM tasks WHERE id = ? AND deleted_at IS NULL", (task_id,)).fetchone()
    if row is not None:
        if row["user_id"] == user_id:
            return row, "owner"
        share = db.execute(
            "SELECT permission FROM task_shares WHERE task_id = ? AND user_id = ?", (task_id, user_id)
        ).fetchone()
        if share is not None:
            return row, share["permission"]
    raise HTTPException(status_code=404, detail="Task not found")


def _check_project(db: sqlite3.Connection, project_id: Optional[int], user_id: int) -> None:
    if project_id is None:
        return
    row = db.execute(
        "SELECT 1 FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=422, detail="project_id must be one of your own projects")


def _check_in_progress_limit(db: sqlite3.Connection, user_id: int, exclude_task_id: Optional[int] = None) -> None:
    count = db.execute(
        "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND status = 'in_progress' AND deleted_at IS NULL AND id IS NOT ?",
        (user_id, exclude_task_id),
    ).fetchone()[0]
    if count >= MAX_IN_PROGRESS:
        raise HTTPException(
            status_code=409, detail=f"You can have at most {MAX_IN_PROGRESS} tasks in progress"
        )


@app.post("/projects", response_model=Project, status_code=201)
def create_project(
    body: ProjectCreate,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    cur = db.execute("INSERT INTO projects (name, user_id) VALUES (?, ?)", (body.name, user_id))
    db.commit()
    return {"id": cur.lastrowid, "name": body.name}


@app.get("/projects", response_model=list[Project])
def list_projects(
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    rows = db.execute("SELECT id, name FROM projects WHERE user_id = ? ORDER BY id", (user_id,))
    return [dict(r) for r in rows]


def _get_project(db: sqlite3.Connection, project_id: int, user_id: int) -> sqlite3.Row:
    row = db.execute(
        "SELECT id, name FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return row


@app.get("/projects/{project_id}", response_model=Project)
def get_project(
    project_id: int,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    return dict(_get_project(db, project_id, user_id))


@app.delete("/projects/{project_id}", status_code=204)
def delete_project(
    project_id: int,
    force: bool = False,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    _get_project(db, project_id, user_id)
    has_tasks = db.execute(
        "SELECT 1 FROM tasks WHERE project_id = ? AND deleted_at IS NULL", (project_id,)
    ).fetchone()
    if has_tasks and not force:
        raise HTTPException(status_code=409, detail="Project still has tasks; use force=true to delete them too")
    db.execute("DELETE FROM task_shares WHERE task_id IN (SELECT id FROM tasks WHERE project_id = ?)", (project_id,))
    db.execute("DELETE FROM tasks WHERE project_id = ?", (project_id,))
    db.execute("DELETE FROM projects WHERE id = ? AND user_id = ?", (project_id, user_id))
    db.commit()
    return Response(status_code=204)


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(
    body: TaskCreate,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    _check_project(db, body.project_id, user_id)
    if body.status == Status.in_progress:
        _check_in_progress_limit(db, user_id)
    cur = db.execute(
        "INSERT INTO tasks (title, description, status, priority, due_date, created_at, user_id, project_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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
    db.commit()
    return dict(_get_row(db, cur.lastrowid, user_id))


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
    db: sqlite3.Connection = Depends(get_db),
):
    conditions, params = ["deleted_at IS NULL"], []
    if shared:
        if all:
            raise HTTPException(status_code=422, detail="shared and all cannot be combined")
        conditions.append("id IN (SELECT task_id FROM task_shares WHERE user_id = ?)")
        params.append(user_id)
    elif all:
        if not _is_admin(db, user_id):
            raise HTTPException(status_code=403, detail="Admin only")
    else:
        conditions.append("user_id = ?")
        params.append(user_id)
    if status is not None:
        conditions.append("status = ?")
        params.append(status.value)
    if q:
        needle = q.casefold()
        db.create_function(
            "contains_ci", 2, lambda text, n: text is not None and n in text.casefold(), deterministic=True
        )
        conditions.append("(contains_ci(title, ?) OR contains_ci(description, ?))")
        params.extend([needle, needle])
    if due_before is not None:
        conditions.append("due_date < ?")
        params.append(due_before.isoformat())
    if project_id is not None:
        conditions.append("project_id = ?")
        params.append(project_id)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    total = db.execute(f"SELECT COUNT(*) FROM tasks {where}", params).fetchone()[0]
    order = "id"
    if sort == "priority":
        order = (
            "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
            "due_date IS NULL, due_date, id"
        )
    rows = db.execute(
        f"SELECT * FROM tasks {where} ORDER BY {order} LIMIT ? OFFSET ?", (*params, limit, offset)
    )
    response.headers["X-Total-Count"] = str(total)
    return [dict(r) for r in rows]


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@app.get("/tasks/export.csv")
def export_tasks_csv(
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    rows = db.execute(
        "SELECT t.id, t.title, t.status, t.priority, t.due_date, p.name AS project "
        "FROM tasks t LEFT JOIN projects p ON p.id = t.project_id "
        "WHERE t.user_id = ? AND t.deleted_at IS NULL ORDER BY t.id",
        (user_id,),
    )
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["id", "title", "status", "priority", "due_date", "project"])
    for r in rows:
        writer.writerow(
            [r["id"], _csv_safe(r["title"]), r["status"], r["priority"], r["due_date"] or "", _csv_safe(r["project"])]
        )
    return Response(content=buf.getvalue(), media_type="text/csv")


@app.get("/stats", response_model=Stats)
def stats(
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    by_status = {s.value: 0 for s in Status}
    for r in db.execute(
        "SELECT status, COUNT(*) AS n FROM tasks WHERE user_id = ? AND deleted_at IS NULL GROUP BY status",
        (user_id,),
    ):
        by_status[r["status"]] = r["n"]
    overdue = db.execute(
        "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND deleted_at IS NULL "
        "AND status != 'done' AND due_date IS NOT NULL AND due_date < ?",
        (user_id, date.today().isoformat()),
    ).fetchone()[0]
    return {"total": sum(by_status.values()), "by_status": by_status, "overdue": overdue}


@app.get("/tasks/trash", response_model=list[Task])
def list_trash(
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    rows = db.execute(
        "SELECT * FROM tasks WHERE user_id = ? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC, id",
        (user_id,),
    )
    return [dict(r) for r in rows]


@app.post("/tasks/{task_id}/restore", response_model=Task)
def restore_task(
    task_id: int,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    row = _get_row(db, task_id, user_id, trashed=True)
    if row["status"] == Status.in_progress.value:
        _check_in_progress_limit(db, user_id)
    db.execute("UPDATE tasks SET deleted_at = NULL WHERE id = ? AND user_id = ?", (task_id, user_id))
    db.commit()
    return dict(_get_row(db, task_id, user_id))


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(
    task_id: int,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    row, _ = _get_row_with_access(db, task_id, user_id)
    return dict(row)


@app.post("/tasks/{task_id}/share", response_model=Share, status_code=201)
def share_task(
    task_id: int,
    body: ShareCreate,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    _get_row(db, task_id, user_id)
    target = db.execute("SELECT id, username FROM users WHERE username = ?", (body.username,)).fetchone()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == user_id:
        raise HTTPException(status_code=422, detail="You cannot share a task with yourself")
    db.execute(
        "INSERT INTO task_shares (task_id, user_id, permission) VALUES (?, ?, ?) "
        "ON CONFLICT(task_id, user_id) DO UPDATE SET permission = excluded.permission",
        (task_id, target["id"], body.permission),
    )
    db.commit()
    return {"task_id": task_id, "username": target["username"], "permission": body.permission}


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(
    task_id: int,
    body: TaskUpdate,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    task, access = _get_row_with_access(db, task_id, user_id)
    if access == "view":
        raise HTTPException(status_code=403, detail="You only have view access to this task")
    user_id = task["user_id"]
    if body.status == Status.in_progress:
        _check_in_progress_limit(db, user_id, exclude_task_id=task_id)
    changes = {}
    for field in body.model_fields_set:
        value = getattr(body, field)
        if isinstance(value, Enum):
            value = value.value
        elif isinstance(value, date):
            value = value.isoformat()
        changes[field] = value
    if "project_id" in changes:
        _check_project(db, changes["project_id"], user_id)
    if changes:
        cols = ", ".join(f"{c} = ?" for c in changes)
        db.execute(
            f"UPDATE tasks SET {cols} WHERE id = ? AND user_id = ?",
            (*changes.values(), task_id, user_id),
        )
        db.commit()
    return dict(_get_row(db, task_id, user_id))


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(
    task_id: int,
    permanent: bool = False,
    user_id: int = Depends(current_user_id),
    db: sqlite3.Connection = Depends(get_db),
):
    if _is_admin(db, user_id):
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None or (row["deleted_at"] is not None and not permanent):
            raise HTTPException(status_code=404, detail="Task not found")
    elif permanent:
        row = db.execute("SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)).fetchone()
        if row is None:
            _get_row_with_access(db, task_id, user_id)
            raise HTTPException(status_code=403, detail="Only the owner can delete this task")
    else:
        row = _get_row_with_access(db, task_id, user_id)[0]
    if row["user_id"] != user_id and not _is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="Only the owner can delete this task")
    if permanent:
        db.execute("DELETE FROM task_shares WHERE task_id = ?", (task_id,))
        db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    else:
        db.execute(
            "UPDATE tasks SET deleted_at = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), task_id),
        )
    db.commit()
    return Response(status_code=204)
