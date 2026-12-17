import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    monkeypatch.setenv("ADMIN_USERNAME", "root")
    from app.main import app
    return TestClient(app)


def login(client, name):
    client.post("/auth/register", json={"username": name, "password": "pw"})
    tok = client.post("/auth/login", json={"username": name, "password": "pw"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def users(client):
    return {n: login(client, n) for n in ("alice", "bob", "carol", "root")}


def share(client, users, tid, who, perm, by="alice"):
    return client.post(f"/tasks/{tid}/share", json={"username": who, "permission": perm}, headers=users[by])


def test_share_rules(client, users):
    tid = client.post("/tasks", json={"title": "a"}, headers=users["alice"]).json()["id"]
    r = share(client, users, tid, "bob", "view")
    assert r.status_code == 201 and r.json()["permission"] == "view"
    assert share(client, users, tid, "nobody", "view").status_code == 404
    assert share(client, users, tid, "bob", "bogus").status_code == 422
    assert share(client, users, tid, "alice", "view").status_code == 422
    assert share(client, users, 999, "bob", "view").status_code == 404
    assert share(client, users, tid, "carol", "view", by="bob").status_code == 404
    assert share(client, users, tid, "carol", "view", by="carol").status_code == 404
    assert share(client, users, tid, "carol", "view", by="root").status_code == 404
    assert client.post(f"/tasks/{tid}/share", json={"username": "bob", "permission": "view"}).status_code == 401


def test_view_permission(client, users):
    t = client.post("/tasks", json={"title": "a"}, headers=users["alice"]).json()
    assert client.get(f"/tasks/{t['id']}", headers=users["bob"]).status_code == 404
    share(client, users, t["id"], "bob", "view")
    assert client.get(f"/tasks/{t['id']}", headers=users["bob"]).json() == t
    assert client.get(f"/tasks/{t['id']}", headers=users["carol"]).status_code == 404
    assert client.patch(f"/tasks/{t['id']}", json={"title": "x"}, headers=users["bob"]).status_code == 403
    assert client.patch(f"/tasks/{t['id']}", json={"title": "x"}, headers=users["carol"]).status_code == 404
    assert client.delete(f"/tasks/{t['id']}", headers=users["bob"]).status_code == 403
    assert client.delete(f"/tasks/{t['id']}", params={"permanent": "true"}, headers=users["bob"]).status_code == 403
    assert client.get(f"/tasks/{t['id']}", headers=users["alice"]).json()["title"] == "a"


def test_edit_permission_and_upgrade(client, users):
    t = client.post("/tasks", json={"title": "a"}, headers=users["alice"]).json()
    share(client, users, t["id"], "bob", "view")
    assert share(client, users, t["id"], "bob", "edit").status_code == 201
    r = client.patch(f"/tasks/{t['id']}", json={"title": "x", "status": "done"}, headers=users["bob"])
    assert r.status_code == 200 and r.json()["title"] == "x" and r.json()["id"] == t["id"]
    assert client.get(f"/tasks/{t['id']}", headers=users["alice"]).json()["status"] == "done"
    assert client.delete(f"/tasks/{t['id']}", headers=users["bob"]).status_code == 403
    share(client, users, t["id"], "bob", "view")
    assert client.patch(f"/tasks/{t['id']}", json={"title": "y"}, headers=users["bob"]).status_code == 403


def test_edit_uses_owner_context(client, users):
    p = client.post("/projects", json={"name": "p"}, headers=users["alice"]).json()["id"]
    t = client.post("/tasks", json={"title": "a"}, headers=users["alice"]).json()["id"]
    for i in range(3):
        client.post("/tasks", json={"title": f"w{i}", "status": "in_progress"}, headers=users["alice"])
    share(client, users, t, "bob", "edit")
    r = client.patch(f"/tasks/{t}", json={"project_id": p}, headers=users["bob"])
    assert r.status_code == 200 and r.json()["project_id"] == p
    assert client.patch(f"/tasks/{t}", json={"status": "in_progress"}, headers=users["bob"]).status_code == 409
    client.post("/tasks", json={"title": "b1", "status": "in_progress"}, headers=users["bob"])


def test_owner_and_admin_delete(client, users):
    t = client.post("/tasks", json={"title": "a"}, headers=users["alice"]).json()["id"]
    share(client, users, t, "bob", "edit")
    assert client.delete(f"/tasks/{t}", headers=users["root"]).status_code == 204
    assert client.get(f"/tasks/{t}", headers=users["bob"]).status_code == 404
    assert client.get("/tasks", params={"shared": "true"}, headers=users["bob"]).json() == []
    t2 = client.post("/tasks", json={"title": "b"}, headers=users["alice"]).json()["id"]
    share(client, users, t2, "bob", "view")
    assert client.delete(f"/tasks/{t2}", headers=users["alice"]).status_code == 204
    assert client.get(f"/tasks/{t2}", headers=users["bob"]).status_code == 404


def test_list_shared(client, users):
    mine = client.post("/tasks", json={"title": "bobs"}, headers=users["bob"]).json()
    a1 = client.post("/tasks", json={"title": "one", "status": "done"}, headers=users["alice"]).json()
    a2 = client.post("/tasks", json={"title": "two"}, headers=users["alice"]).json()
    client.post("/tasks", json={"title": "private"}, headers=users["alice"])
    share(client, users, a1["id"], "bob", "view")
    share(client, users, a2["id"], "bob", "edit")
    r = client.get("/tasks", params={"shared": "true"}, headers=users["bob"])
    assert [t["id"] for t in r.json()] == [a1["id"], a2["id"]] and r.headers["X-Total-Count"] == "2"
    r = client.get("/tasks", params={"shared": "true", "status": "done"}, headers=users["bob"])
    assert [t["id"] for t in r.json()] == [a1["id"]]
    assert [t["id"] for t in client.get("/tasks", headers=users["bob"]).json()] == [mine["id"]]
    assert client.get("/tasks", params={"shared": "true"}, headers=users["carol"]).json() == []
    assert client.get("/tasks", params={"shared": "true", "all": "true"}, headers=users["root"]).status_code == 422
