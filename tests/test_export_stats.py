import csv
import io
from datetime import datetime, timedelta, timezone

from test_bookings_limits import book, client, login, make_room  # noqa: F401


def test_export_and_stats(client):
    root, a, b = login(client, "root"), login(client, "ann"), login(client, "bob")
    room = make_room(client, root, "=Evil")
    s = datetime.now(timezone.utc) + timedelta(days=1)
    b1 = book(client, a, room, s, 2).json()["id"]
    b2 = book(client, a, room, s + timedelta(days=1), 1).json()["id"]
    book(client, b, room, s + timedelta(days=2), 1)
    client.delete(f"/bookings/{b2}", headers=a)

    r = client.get("/bookings/export.csv", headers=a)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["id", "room", "title", "start", "end", "status"]
    assert [(x[0], x[5]) for x in rows[1:]] == [(str(b1), "confirmed"), (str(b2), "cancelled")]
    assert rows[1][1] == "'=Evil"

    assert client.get("/stats", headers=a).json() == {
        "total": 1, "upcoming": 1, "cancelled": 1, "hours_booked": 2.0,
    }
    assert client.get("/stats", headers=login(client, "cat")).json() == {
        "total": 0, "upcoming": 0, "cancelled": 0, "hours_booked": 0.0,
    }
    assert client.get("/stats").status_code == 401
    assert client.get("/bookings/export.csv").status_code == 401
