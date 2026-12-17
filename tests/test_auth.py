import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def anon(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 't.db'}")
    from app.main import app
    return TestClient(app)


def login(c, name, pw="pw"):
    c.post("/auth/register", json={"username": name, "password": pw})
    tok = c.post("/auth/login", json={"username": name, "password": pw}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_register_login(anon):
    r = anon.post("/auth/register", json={"username": "bob", "password": "pw"})
    assert r.status_code == 201 and set(r.json()) == {"id", "username"} and r.json()["username"] == "bob"
    assert anon.post("/auth/register", json={"username": "bob", "password": "x"}).status_code == 409
    r = anon.post("/auth/login", json={"username": "bob", "password": "pw"})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer" and r.json()["access_token"]
    assert anon.post("/auth/login", json={"username": "bob", "password": "bad"}).status_code == 401
    assert anon.post("/auth/login", json={"username": "nobody", "password": "pw"}).status_code == 401


def test_requires_token(anon):
    for h in ({}, {"Authorization": "Bearer junk"}, {"Authorization": "Basic abc"}):
        assert anon.get("/tasks", headers=h).status_code == 401
        assert anon.post("/tasks", json={"title": "a"}, headers=h).status_code == 401
        assert anon.get("/tasks/1", headers=h).status_code == 401
        assert anon.patch("/tasks/1", json={"title": "a"}, headers=h).status_code == 401
        assert anon.delete("/tasks/1", headers=h).status_code == 401
    good = login(anon, "bob")
    tampered = {"Authorization": good["Authorization"][:-2] + "xx"}
    assert anon.get("/tasks", headers=tampered).status_code == 401


def test_isolation(anon):
    a, b = login(anon, "alice"), login(anon, "bob")
    t = anon.post("/tasks", json={"title": "secret"}, headers=a).json()
    assert anon.get("/tasks", headers=b).json() == []
    assert anon.get("/tasks", headers=a).json() == [t]
    assert anon.get(f"/tasks/{t['id']}", headers=b).status_code == 404
    assert anon.patch(f"/tasks/{t['id']}", json={"title": "x"}, headers=b).status_code == 404
    assert anon.delete(f"/tasks/{t['id']}", headers=b).status_code == 404
    assert anon.get(f"/tasks/{t['id']}", headers=a).json()["title"] == "secret"
