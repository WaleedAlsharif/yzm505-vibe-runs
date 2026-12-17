import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    from app.main import app

    c = TestClient(app)
    c.post("/auth/register", json={"username": "alice", "password": "pw"})
    r = c.post("/auth/login", json={"username": "alice", "password": "pw"})
    c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    return c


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


def _login(client, name):
    client.post("/auth/register", json={"username": name, "password": "pw"})
    tok = client.post("/auth/login", json={"username": name, "password": "pw"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_register_login(client):
    r = client.post("/auth/register", json={"username": "bob", "password": "pw"})
    assert r.status_code == 201 and set(r.json()) == {"id", "username"}
    dup = client.post("/auth/register", json={"username": "bob", "password": "x"})
    assert dup.status_code == 409
    r = client.post("/auth/login", json={"username": "bob", "password": "pw"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer"
    bad = client.post("/auth/login", json={"username": "bob", "password": "no"})
    assert bad.status_code == 401
    none = client.post("/auth/login", json={"username": "nobody", "password": "pw"})
    assert none.status_code == 401


def test_auth_required(client):
    client.headers.pop("Authorization")
    assert client.get("/tasks").status_code == 401
    assert client.post("/tasks", json={"title": "a"}).status_code == 401
    for bad in ("Bearer junk", "Basic abc", "Bearer "):
        assert client.get("/tasks", headers={"Authorization": bad}).status_code == 401


def test_isolation(client):
    tid = client.post("/tasks", json={"title": "mine"}).json()["id"]
    other = _login(client, "bob")
    assert client.get("/tasks", headers=other).json() == []
    assert client.get(f"/tasks/{tid}", headers=other).status_code == 404
    assert client.patch(f"/tasks/{tid}", json={"title": "x"}, headers=other).status_code == 404
    assert client.delete(f"/tasks/{tid}", headers=other).status_code == 404
    assert client.get(f"/tasks/{tid}").json()["title"] == "mine"
