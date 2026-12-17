import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, StringConstraints, field_validator, model_validator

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
        conn.execute(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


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
    def _due_not_past(cls, v):
        if v is not None and v < date.today():
            raise ValueError("due_date cannot be in the past")
        return v


class TaskUpdate(BaseModel):
    title: Optional[Title] = None
    description: Optional[str] = None
    status: Optional[Status] = None
    due_date: Optional[date] = None

    @model_validator(mode="after")
    def _no_null_required(self):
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


def _get(conn, task_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return row


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, due_date, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                body.title,
                body.description,
                body.status.value,
                body.due_date.isoformat() if body.due_date else None,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        return dict(_get(conn, cur.lastrowid))


@app.get("/tasks", response_model=list[Task])
def list_tasks():
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id")]


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int):
    with db() as conn:
        return dict(_get(conn, task_id))


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(task_id: int, body: TaskUpdate):
    with db() as conn:
        _get(conn, task_id)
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
        return dict(_get(conn, task_id))


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int):
    with db() as conn:
        _get(conn, task_id)
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    return Response(status_code=204)
