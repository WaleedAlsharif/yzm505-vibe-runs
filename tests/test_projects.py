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


def other_headers(client, name="bob"):
    client.post("/auth/register", json={"username": name, "password": "pw"})
    token = client.post("/auth/login", json={"username": name, "password": "pw"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_project_crud(client):
    r = client.post("/projects", json={"name": "  Home  "})
    assert r.status_code == 201 and r.json()["name"] == "Home"
    p = r.json()
    assert client.get("/projects").json() == [p]
    assert client.get(f"/projects/{p['id']}").json() == p
    assert client.delete(f"/projects/{p['id']}").status_code == 204
    assert client.get(f"/projects/{p['id']}").status_code == 404
    assert client.delete(f"/projects/{p['id']}").status_code == 404


def test_project_name_validation(client):
    assert client.post("/projects", json={"name": ""}).status_code == 422
    assert client.post("/projects", json={"name": "   "}).status_code == 422
    assert client.post("/projects", json={"name": "x" * 100}).status_code == 201
    assert client.post("/projects", json={"name": "x" * 101}).status_code == 422
    assert client.post("/projects", json={}).status_code == 422


def test_project_isolation(client):
    p = client.post("/projects", json={"name": "mine"}).json()
    bob = other_headers(client)
    assert client.get("/projects", headers=bob).json() == []
    assert client.get(f"/projects/{p['id']}", headers=bob).status_code == 404
    assert client.delete(f"/projects/{p['id']}", headers=bob).status_code == 404
    assert client.get(f"/projects/{p['id']}").status_code == 200


def test_projects_require_auth(client):
    client.headers.pop("Authorization")
    assert client.get("/projects").status_code == 401
    assert client.post("/projects", json={"name": "a"}).status_code == 401


def test_task_project_id(client):
    p = client.post("/projects", json={"name": "p"}).json()
    q = client.post("/projects", json={"name": "q"}).json()
    assert client.post("/tasks", json={"title": "none"}).json()["project_id"] is None
    t = client.post("/tasks", json={"title": "a", "project_id": p["id"]}).json()
    assert t["project_id"] == p["id"]
    client.post("/tasks", json={"title": "b", "project_id": q["id"]})
    client.post("/tasks", json={"title": "c"})

    r = client.get("/tasks", params={"project_id": p["id"]})
    assert [x["id"] for x in r.json()] == [t["id"]] and r.headers["X-Total-Count"] == "1"
    assert client.get("/tasks", params={"project_id": 999}).json() == []
    assert client.get("/tasks", params={"project_id": "x"}).status_code == 422

    r = client.patch(f"/tasks/{t['id']}", json={"project_id": q["id"]})
    assert r.status_code == 200 and r.json()["project_id"] == q["id"]
    r = client.patch(f"/tasks/{t['id']}", json={"project_id": None})
    assert r.status_code == 200 and r.json()["project_id"] is None
    assert client.patch(f"/tasks/{t['id']}", json={"title": "z"}).json()["project_id"] is None


def test_task_project_must_be_own(client):
    bob = other_headers(client)
    bp = client.post("/projects", json={"name": "bobs"}, headers=bob).json()
    assert client.post("/tasks", json={"title": "a", "project_id": bp["id"]}).status_code == 422
    assert client.post("/tasks", json={"title": "a", "project_id": 999}).status_code == 422
    tid = client.post("/tasks", json={"title": "a"}).json()["id"]
    assert client.patch(f"/tasks/{tid}", json={"project_id": bp["id"]}).status_code == 422
    assert client.patch(f"/tasks/{tid}", json={"project_id": 999}).status_code == 422
    assert client.get(f"/tasks/{tid}").json()["project_id"] is None


def test_delete_project_with_tasks(client):
    p = client.post("/projects", json={"name": "p"}).json()
    q = client.post("/projects", json={"name": "q"}).json()
    t = client.post("/tasks", json={"title": "a", "project_id": p["id"]}).json()
    keep = client.post("/tasks", json={"title": "keep", "project_id": q["id"]}).json()
    loose = client.post("/tasks", json={"title": "loose"}).json()

    assert client.delete(f"/projects/{p['id']}").status_code == 409
    assert client.delete(f"/projects/{p['id']}", params={"force": "false"}).status_code == 409
    assert client.get(f"/projects/{p['id']}").status_code == 200
    assert client.get(f"/tasks/{t['id']}").status_code == 200

    assert client.delete(f"/projects/{p['id']}", params={"force": "true"}).status_code == 204
    assert client.get(f"/projects/{p['id']}").status_code == 404
    assert client.get(f"/tasks/{t['id']}").status_code == 404
    assert client.get(f"/tasks/{keep['id']}").status_code == 200
    assert client.get(f"/tasks/{loose['id']}").status_code == 200


def test_delete_empty_project_with_force(client):
    p = client.post("/projects", json={"name": "p"}).json()
    assert client.delete(f"/projects/{p['id']}", params={"force": "true"}).status_code == 204
