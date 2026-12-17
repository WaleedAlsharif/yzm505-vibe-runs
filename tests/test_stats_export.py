import csv
import io
import sqlite3

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    from app.main import app
    c = TestClient(app)
    c.db_path = str(db)
    return c


def login(client, name):
    client.post("/auth/register", json={"username": name, "password": "pw"})
    tok = client.post("/auth/login", json={"username": name, "password": "pw"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_export_csv(client):
    a, b = login(client, "alice"), login(client, "bob")
    p = client.post("/projects", json={"name": "Work, Inc"}, headers=a).json()["id"]
    client.post("/tasks", json={"title": 'Say "hi", ok', "project_id": p, "priority": "high",
                                "due_date": "2999-01-01"}, headers=a)
    client.post("/tasks", json={"title": "=cmd", "status": "done"}, headers=a)
    gone = client.post("/tasks", json={"title": "trashed"}, headers=a).json()["id"]
    client.delete(f"/tasks/{gone}", headers=a)
    client.post("/tasks", json={"title": "bobs"}, headers=b)
    r = client.get("/tasks/export.csv", headers=a)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["id", "title", "status", "priority", "due_date", "project"]
    assert rows[1][1:] == ['Say "hi", ok', "todo", "high", "2999-01-01", "Work, Inc"]
    assert rows[2][1:] == ["'=cmd", "done", "medium", "", ""]
    assert len(rows) == 3
    assert client.get("/tasks/export.csv").status_code == 401
    empty = list(csv.reader(io.StringIO(client.get("/tasks/export.csv", headers=login(client, "eve")).text)))
    assert empty == [["id", "title", "status", "priority", "due_date", "project"]]


def test_stats(client):
    a, b = login(client, "alice"), login(client, "bob")
    assert client.get("/stats", headers=a).json() == {
        "total": 0, "by_status": {"todo": 0, "in_progress": 0, "done": 0}, "overdue": 0}
    ids = [client.post("/tasks", json={"title": t, "status": s}, headers=a).json()["id"]
           for t, s in [("1", "todo"), ("2", "todo"), ("3", "in_progress"), ("4", "done"), ("5", "todo")]]
    client.post("/tasks", json={"title": "bobs"}, headers=b)
    with sqlite3.connect(client.db_path) as conn:
        conn.execute("UPDATE tasks SET due_date = '2000-01-01' WHERE id IN (?, ?, ?)", (ids[0], ids[2], ids[3]))
    client.delete(f"/tasks/{ids[1]}", headers=a)
    r = client.get("/stats", headers=a)
    assert r.json() == {"total": 4, "by_status": {"todo": 2, "in_progress": 1, "done": 1}, "overdue": 2}
    assert client.get("/stats").status_code == 401
