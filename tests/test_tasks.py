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


def test_search_filter_paging(client):
    for i in range(25):
        client.post("/tasks", json={"title": f"Task {i}", "description": "Büyük Note" if i == 3 else None,
                                    "status": "done" if i % 5 == 0 else "todo",
                                    "due_date": "2999-01-01" if i < 10 else "2999-06-01"})
    r = client.get("/tasks")
    assert len(r.json()) == 20 and r.headers["X-Total-Count"] == "25"
    r = client.get("/tasks", params={"limit": 10, "offset": 20})
    assert len(r.json()) == 5 and r.headers["X-Total-Count"] == "25"
    assert client.get("/tasks", params={"offset": 100}).json() == []
    assert client.get("/tasks", params={"limit": 100}).status_code == 200
    for bad in ({"limit": 101}, {"limit": 0}, {"offset": -1}, {"status": "x"}, {"due_before": "nope"}):
        assert client.get("/tasks", params=bad).status_code == 422
    r = client.get("/tasks", params={"status": "done"})
    assert r.headers["X-Total-Count"] == "5"
    r = client.get("/tasks", params={"q": "TASK 1"})
    assert r.headers["X-Total-Count"] == "11"
    r = client.get("/tasks", params={"q": "büyük"})
    assert [t["title"] for t in r.json()] == ["Task 3"]
    assert client.get("/tasks", params={"q": "%"}).headers["X-Total-Count"] == "0"
    r = client.get("/tasks", params={"due_before": "2999-06-01"})
    assert r.headers["X-Total-Count"] == "10"
    r = client.get("/tasks", params={"due_before": "2999-06-01", "status": "done", "q": "task"})
    assert r.headers["X-Total-Count"] == "2"


def test_priority(client):
    t = client.post("/tasks", json={"title": "a"}).json()
    assert t["priority"] == "medium"
    assert client.post("/tasks", json={"title": "a", "priority": "urgent"}).status_code == 422
    assert client.patch(f"/tasks/{t['id']}", json={"priority": "bad"}).status_code == 422
    assert client.patch(f"/tasks/{t['id']}", json={"priority": None}).status_code == 422
    assert client.patch(f"/tasks/{t['id']}", json={"priority": "high"}).json()["priority"] == "high"


def test_sort_priority(client):
    def mk(title, priority, due=None):
        return client.post("/tasks", json={"title": title, "priority": priority, "due_date": due}).json()["title"]
    mk("low-early", "low", "2999-01-01")
    mk("high-none", "high")
    mk("high-late", "high", "2999-06-01")
    mk("high-early", "high", "2999-01-01")
    mk("med", "medium", "2999-03-01")
    r = client.get("/tasks", params={"sort": "priority"})
    assert [t["title"] for t in r.json()] == ["high-early", "high-late", "high-none", "med", "low-early"]
    assert client.get("/tasks", params={"sort": "bogus"}).status_code == 422


def test_in_progress_limit(client):
    ids = [client.post("/tasks", json={"title": f"t{i}", "status": "in_progress"}).json()["id"] for i in range(3)]
    assert client.post("/tasks", json={"title": "x", "status": "in_progress"}).status_code == 409
    other = client.post("/tasks", json={"title": "y"}).json()["id"]
    assert client.patch(f"/tasks/{other}", json={"status": "in_progress"}).status_code == 409
    assert client.patch(f"/tasks/{ids[0]}", json={"status": "in_progress", "title": "same"}).status_code == 200
    assert client.patch(f"/tasks/{ids[0]}", json={"status": "done"}).status_code == 200
    assert client.patch(f"/tasks/{other}", json={"status": "in_progress"}).status_code == 200


def test_trash_and_restore(client):
    t = client.post("/tasks", json={"title": "a", "status": "in_progress"}).json()
    assert client.delete(f"/tasks/{t['id']}").status_code == 204
    assert client.get("/tasks").json() == []
    assert client.get("/tasks").headers["X-Total-Count"] == "0"
    assert client.get(f"/tasks/{t['id']}").status_code == 404
    assert client.patch(f"/tasks/{t['id']}", json={"title": "x"}).status_code == 404
    assert client.delete(f"/tasks/{t['id']}").status_code == 404
    assert client.get("/tasks/trash").json() == [t]
    assert client.post("/tasks/999/restore").status_code == 404

    for i in range(3):
        client.post("/tasks", json={"title": f"p{i}", "status": "in_progress"})
    assert client.post(f"/tasks/{t['id']}/restore").status_code == 409

    ids = [x["id"] for x in client.get("/tasks").json()]
    client.delete(f"/tasks/{ids[0]}")
    r = client.post(f"/tasks/{t['id']}/restore")
    assert r.status_code == 200 and r.json() == t
    assert client.post(f"/tasks/{t['id']}/restore").status_code == 404
    assert client.get(f"/tasks/{t['id']}").json() == t


def test_permanent_delete(client):
    a = client.post("/tasks", json={"title": "a"}).json()["id"]
    b = client.post("/tasks", json={"title": "b"}).json()["id"]
    assert client.delete(f"/tasks/{a}", params={"permanent": "true"}).status_code == 204
    assert client.get(f"/tasks/{a}").status_code == 404
    client.delete(f"/tasks/{b}")
    assert client.delete(f"/tasks/{b}", params={"permanent": "true"}).status_code == 204
    assert client.get("/tasks/trash").json() == []
    assert client.post(f"/tasks/{b}/restore").status_code == 404


def test_trash_is_per_user_and_ignored_by_projects(client):
    p = client.post("/projects", json={"name": "p"}).json()["id"]
    t = client.post("/tasks", json={"title": "a", "project_id": p}).json()["id"]
    client.delete(f"/tasks/{t}")
    assert client.delete(f"/projects/{p}").status_code == 204

    t2 = client.post("/tasks", json={"title": "b"}).json()["id"]
    client.delete(f"/tasks/{t2}")
    client.post("/auth/register", json={"username": "bob", "password": "pw"})
    tok = client.post("/auth/login", json={"username": "bob", "password": "pw"}).json()["access_token"]
    bob = {"Authorization": f"Bearer {tok}"}
    assert client.get("/tasks/trash", headers=bob).json() == []
    assert client.post(f"/tasks/{t2}/restore", headers=bob).status_code == 404
    assert client.delete(f"/tasks/{t2}", params={"permanent": "true"}, headers=bob).status_code == 404
