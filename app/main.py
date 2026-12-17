import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, StringConstraints, field_validator

app = FastAPI(title="Task Manager")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'todo',
    due_date TEXT,
    created_at TEXT NOT NULL
)
"""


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


def _db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must start with sqlite:///")
    return url[len(prefix):]


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    return conn


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(**dict(row))


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate):
    created_at = datetime.now(timezone.utc).isoformat()
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, due_date, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                body.title,
                body.description,
                body.status.value,
                body.due_date.isoformat() if body.due_date else None,
                created_at,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_task(row)


@app.get("/tasks", response_model=list[Task])
def list_tasks():
    with closing(_connect()) as conn:
        rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    return [_row_to_task(r) for r in rows]


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Task not found")
    return _row_to_task(row)


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(task_id: int, body: TaskUpdate):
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
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                (*changes.values(), task_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(404, "Task not found")
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Task not found")
    return _row_to_task(row)


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int):
    with closing(_connect()) as conn, conn:
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "Task not found")
    return Response(status_code=204)
