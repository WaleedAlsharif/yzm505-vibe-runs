import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    from app.main import app

    return TestClient(app)


def test_crud_flow(client):
    r = client.post("/tasks", json={"title": "a", "due_date": "2999-01-02"})
    assert r.status_code == 201
    task = r.json()
    assert task["status"] == "todo"
    assert task["description"] is None
    assert task["due_date"] == "2999-01-02"
    assert task["created_at"]

    r = client.patch(f"/tasks/{task['id']}", json={"status": "done", "description": "x"})
    assert r.status_code == 200
    assert r.json()["status"] == "done"
    assert r.json()["title"] == "a"

    assert client.get("/tasks").json()[0]["description"] == "x"
    assert client.get(f"/tasks/{task['id']}").status_code == 200

    assert client.delete(f"/tasks/{task['id']}").status_code == 204
    assert client.get(f"/tasks/{task['id']}").status_code == 404
    assert client.delete(f"/tasks/{task['id']}").status_code == 404
    assert client.patch(f"/tasks/{task['id']}", json={"title": "b"}).status_code == 404


def test_validation(client):
    assert client.post("/tasks", json={}).status_code == 422
    assert client.post("/tasks", json={"title": "a", "status": "bad"}).status_code == 422
    tid = client.post("/tasks", json={"title": "a"}).json()["id"]
    assert client.patch(f"/tasks/{tid}", json={"title": None}).status_code == 422


def test_title_rules(client):
    assert client.post("/tasks", json={"title": "   "}).status_code == 422
    r = client.post("/tasks", json={"title": "  hi  "})
    assert r.status_code == 201 and r.json()["title"] == "hi"
    assert client.post("/tasks", json={"title": "x" * 200}).status_code == 201
    r = client.post("/tasks", json={"title": "x" * 201})
    assert r.status_code == 422 and "detail" in r.json()
    tid = r.json() and client.post("/tasks", json={"title": "a"}).json()["id"]
    assert client.patch(f"/tasks/{tid}", json={"title": " "}).status_code == 422
    assert client.patch(f"/tasks/{tid}", json={"title": "x" * 201}).status_code == 422
    assert client.patch(f"/tasks/{tid}", json={"status": "bad"}).status_code == 422


def test_due_date_past(client):
    r = client.post("/tasks", json={"title": "a", "due_date": "2000-01-01"})
    assert r.status_code == 422 and "detail" in r.json()
    tid = client.post("/tasks", json={"title": "a"}).json()["id"]
    assert client.patch(f"/tasks/{tid}", json={"due_date": "2000-01-01"}).status_code == 200
