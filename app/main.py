import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, StringConstraints, field_validator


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
    description: Optional[str]
    status: Status
    due_date: Optional[date]
    created_at: datetime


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
        """CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'todo',
            due_date TEXT,
            created_at TEXT NOT NULL
        )"""
    )
    try:
        yield conn
    finally:
        conn.close()


app = FastAPI(title="Task Manager")


def _get_row(db: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return row


@app.post("/tasks", response_model=Task, status_code=201)
def create_task(body: TaskCreate, db: sqlite3.Connection = Depends(get_db)):
    cur = db.execute(
        "INSERT INTO tasks (title, description, status, due_date, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            body.title,
            body.description,
            body.status.value,
            body.due_date.isoformat() if body.due_date else None,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    db.commit()
    return dict(_get_row(db, cur.lastrowid))


@app.get("/tasks", response_model=list[Task])
def list_tasks(db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT * FROM tasks ORDER BY id")]


@app.get("/tasks/{task_id}", response_model=Task)
def get_task(task_id: int, db: sqlite3.Connection = Depends(get_db)):
    return dict(_get_row(db, task_id))


@app.patch("/tasks/{task_id}", response_model=Task)
def update_task(task_id: int, body: TaskUpdate, db: sqlite3.Connection = Depends(get_db)):
    _get_row(db, task_id)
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
        db.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*changes.values(), task_id))
        db.commit()
    return dict(_get_row(db, task_id))


@app.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, db: sqlite3.Connection = Depends(get_db)):
    _get_row(db, task_id)
    db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    db.commit()
    return Response(status_code=204)
