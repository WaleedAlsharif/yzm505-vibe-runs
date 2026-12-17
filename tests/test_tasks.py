import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    from app.main import app
    return TestClient(app)


def test_crud(client):
    r = client.post("/tasks", json={"title": "a", "due_date": "2026-01-02"})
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
