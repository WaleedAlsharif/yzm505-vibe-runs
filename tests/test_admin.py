import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    from app.main import app
    return TestClient(app)


def login(c, name, pw="pw"):
    c.post("/auth/register", json={"username": name, "password": pw})
    tok = c.post("/auth/login", json={"username": name, "password": pw}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_admin_users(client):
    root, bob = login(client, "root"), login(client, "bob")
    r = client.get("/admin/users", headers=root)
    assert r.status_code == 200
    assert [(u["username"]) for u in r.json()] == ["root", "bob"]
    assert all(set(u) == {"id", "username"} for u in r.json())
    assert client.get("/admin/users", headers=bob).status_code == 403
    assert client.get("/admin/users").status_code == 401


def test_admin_all_tasks(client):
    root, bob, eve = login(client, "root"), login(client, "bob"), login(client, "eve")
    client.post("/tasks", json={"title": "b"}, headers=bob)
    client.post("/tasks", json={"title": "e"}, headers=eve)
    assert len(client.get("/tasks?all=true", headers=root).json()) == 2
    assert client.get("/tasks", headers=root).json() == []
    assert client.get("/tasks?all=true", headers=bob).status_code == 403


def test_admin_delete_any(client):
    root, bob, eve = login(client, "root"), login(client, "bob"), login(client, "eve")
    t = client.post("/tasks", json={"title": "b"}, headers=bob).json()
    assert client.delete(f"/tasks/{t['id']}", headers=eve).status_code == 404
    assert client.delete(f"/tasks/{t['id']}", headers=root).status_code == 204
    assert client.get("/tasks", headers=bob).json() == []
    assert client.delete(f"/tasks/{t['id']}", headers=root).status_code == 404


def test_no_admin_when_unset(client, monkeypatch):
    monkeypatch.delenv("ADMIN_USERNAME")
    root = login(client, "root")
    assert client.get("/admin/users", headers=root).status_code == 403
