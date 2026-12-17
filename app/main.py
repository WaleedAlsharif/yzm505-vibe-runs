import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from enum import Enum
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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


def db_path() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./app.db")
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("DATABASE_URL must be a sqlite:/// URL")
    return url[len(prefix):]


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    return conn


class Status(str, Enum):
    todo = "todo"
    in_progress = "in_progress"
    done = "done"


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


def get_row(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return row


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate):
    with closing(connect()) as conn:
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
        conn.commit()
        return dict(get_row(conn, cur.lastrowid))


@app.get("/tasks", response_model=list[Task])
def list_tasks():
    with closing(connect()) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id")]


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int):
    with closing(connect()) as conn:
        return dict(get_row(conn, task_id))


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(task_id: int, body: TaskUpdate):
    with closing(connect()) as conn:
        get_row(conn, task_id)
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
        return dict(get_row(conn, task_id))


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int):
    with closing(connect()) as conn:
        get_row(conn, task_id)
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
    return Response(status_code=204)
