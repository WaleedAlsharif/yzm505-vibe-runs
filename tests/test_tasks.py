import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    from app.main import app
    c = TestClient(app)
    c.post("/auth/register", json={"username": "alice", "password": "pw"})
    token = c.post("/auth/login", json={"username": "alice", "password": "pw"}).json()["access_token"]
    c.headers["Authorization"] = f"Bearer {token}"
    return c


def test_crud(client):
    r = client.post("/tasks", json={"title": "a", "due_date": "2999-01-02"})
    assert r.status_code == 201
    t = r.json()
    assert t["status"] == "todo" and t["description"] is None and t["created_at"]
    assert client.get("/tasks").json() == [t]
    assert client.get(f"/tasks/{t['id']}").json() == t

    r = client.patch(f"/tasks/{t['id']}", json={"status": "done", "due_date": None})
    assert r.status_code == 200
    assert r.json()["status"] == "done" and r.json()["due_date"] is None
    assert r.json()["title"] == "a"

    assert client.delete(f"/tasks/{t['id']}").status_code == 204
    assert client.get(f"/tasks/{t['id']}").status_code == 404
    assert client.patch("/tasks/999", json={"title": "x"}).status_code == 404
    assert client.delete("/tasks/999").status_code == 404


def test_validation(client):
    assert client.post("/tasks", json={"title": ""}).status_code == 422
    assert client.post("/tasks", json={"title": "a", "status": "bad"}).status_code == 422
    t = client.post("/tasks", json={"title": "a"}).json()
    assert client.patch(f"/tasks/{t['id']}", json={"title": None}).status_code == 422


def test_title_rules(client):
    r = client.post("/tasks", json={"title": "  hi  "})
    assert r.status_code == 201 and r.json()["title"] == "hi"
    assert client.post("/tasks", json={"title": "   "}).status_code == 422
    assert client.post("/tasks", json={"title": "x" * 200}).status_code == 201
    r = client.post("/tasks", json={"title": "x" * 201})
    assert r.status_code == 422 and "detail" in r.json()
    tid = r.json() and client.post("/tasks", json={"title": "a"}).json()["id"]
    assert client.patch(f"/tasks/{tid}", json={"title": "y" * 201}).status_code == 422
    assert client.patch(f"/tasks/{tid}", json={"title": "  "}).status_code == 422
    assert client.patch(f"/tasks/{tid}", json={"status": "bad"}).status_code == 422
    assert client.patch(f"/tasks/{tid}", json={"title": " b "}).json()["title"] == "b"


def test_due_date_past(client):
    r = client.post("/tasks", json={"title": "a", "due_date": "2000-01-01"})
    assert r.status_code == 422 and "detail" in r.json()
    from datetime import date
    assert client.post("/tasks", json={"title": "a", "due_date": date.today().isoformat()}).status_code == 201
    tid = client.post("/tasks", json={"title": "a"}).json()["id"]
    assert client.patch(f"/tasks/{tid}", json={"due_date": "2000-01-01"}).status_code == 200
