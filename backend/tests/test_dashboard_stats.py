"""Dashboard numbers: participants are people, finished responses stay counted, all time by default."""

from datetime import datetime, timedelta, timezone

from app.db import SessionLocal
from app.models import Response

from .conftest import SUPER_ID, auth
from .test_timing import answer, finish, make, start

ADMIN = auth(SUPER_ID, "Admin")
A = auth(7301, "Ali")
B = auth(7302, "Vali")
C = auth(7303, "Gani")


def dash(client, **params):
    r = client.get("/api/admin/dashboard", params=params, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def move_back(token, days):
    with SessionLocal() as db:
        resp = db.query(Response).filter_by(token=token).one()
        shift = timedelta(days=days)
        resp.started_at = resp.started_at - shift
        if resp.completed_at:
            resp.completed_at = resp.completed_at - shift
        db.commit()


def test_participants_are_people_and_completed_is_real(client):
    sid, qids = make(client, allow_repeat=True, max_attempts=5)

    # A finishes twice, B finishes once, C only starts
    for _ in range(2):
        t = start(client, sid, A).json()["token"]
        assert finish(client, t, qids, A).status_code == 200
    tb = start(client, sid, B).json()["token"]
    assert finish(client, tb, qids, B).status_code == 200
    tc = start(client, sid, C).json()["token"]
    assert answer(client, tc, qids[0], C).status_code == 200

    d = dash(client)
    assert d["all_time"] is True
    assert d["kpi"]["participants"] == 3  # people, not 4 attempts
    assert d["kpi"]["completed"] == 3
    assert d["kpi"]["today"] == 3
    row = d["surveys"][0]
    assert (row["participants"], row["completed"], row["completion_rate"]) == (3, 3, 66.7)
    res = client.get(f"/api/admin/surveys/{sid}/results", headers=ADMIN).json()
    assert (res["participants"], res["completed"], res["in_progress"], res["completion_rate"]) == (3, 3, 1, 66.7)

    # B's response is older than 30 days: still counted on the dashboard (all time),
    # left out of a period that doesn't include it
    move_back(tb, 45)
    d = dash(client)
    assert d["kpi"]["participants"] == 3 and d["kpi"]["completed"] == 3 and d["kpi"]["today"] == 2
    today = datetime.now(timezone.utc).date()
    d = dash(client, date_from=(today - timedelta(days=7)).isoformat(), date_to=today.isoformat())
    assert d["all_time"] is False
    assert d["kpi"]["participants"] == 2 and d["kpi"]["completed"] == 2
    assert d["surveys"][0]["completion_rate"] == 50.0  # A finished, C didn't
    # the survey card agrees with the dashboard
    card = next(s for s in client.get("/api/admin/surveys", headers=ADMIN).json() if s["id"] == sid)
    assert card["completed_count"] == 3


def test_response_being_edited_stays_completed(client):
    sid, qids = make(client, allow_edit=True)
    t = start(client, sid, A).json()["token"]
    assert finish(client, t, qids, A).status_code == 200
    assert dash(client)["kpi"]["completed"] == 1

    # A reopens the submitted answers to change them: the response is still finished
    r = start(client, sid, A, edit=True)
    assert r.status_code == 200 and r.json()["status"] == "in_progress"
    d = dash(client)
    assert d["kpi"]["completed"] == 1 and d["kpi"]["participants"] == 1 and d["kpi"]["today"] == 1
    res = client.get(f"/api/admin/surveys/{sid}/results", headers=ADMIN).json()
    assert (res["completed"], res["in_progress"]) == (1, 0)
    rows = client.get(f"/api/admin/surveys/{sid}/responses?status=completed", headers=ADMIN).json()
    assert rows["total"] == 1 and rows["items"][0]["status"] == "completed"
    assert client.get(f"/api/admin/surveys/{sid}/responses?status=in_progress", headers=ADMIN).json()["total"] == 0


def test_anonymous_and_several_surveys(client):
    s1, q1 = make(client, survey_type="anonymous")
    s2, q2 = make(client)
    for user in (A, B):
        t = start(client, s1, user).json()["token"]
        assert finish(client, t, q1, user).status_code == 200
    t = start(client, s2, A).json()["token"]
    assert finish(client, t, q2, A).status_code == 200

    d = dash(client)
    # two anonymous responses (two people, nothing links them) + A again in the named survey
    assert d["kpi"]["participants"] == 3 and d["kpi"]["completed"] == 3
    assert {r["id"]: r["participants"] for r in d["surveys"]} == {s1: 2, s2: 1}
    one = dash(client, survey_id=s2)
    assert one["kpi"]["total_surveys"] == 1 and one["kpi"]["participants"] == 1
