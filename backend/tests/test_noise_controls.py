"""Noise controls (#61): snooze with expiry, maintenance windows, flaky detection."""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.core import notify
from app.core.flakiness import flaky_check_ids, flip_stats
from app.core.runner import run_check
from app.core.snooze import snooze_expired
from app.core.windows import in_window
from app.db import init_db, session_factory
from app.models import (
    Check,
    CheckRun,
    Connection,
    Dataset,
    ExceptionEvent,
    ExceptionRecord,
    Incident,
    NotificationRule,
    TableKnowledge,
    utcnow,
)

Q = "/api/v1"
ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]


# ---------------------------------------------------------------- fixtures ---
def _items(resp):
    body = resp.json()
    return body["items"] if isinstance(body, dict) else body


@pytest.fixture(scope="module")
def failing(client, admin_headers, source_db):
    """A dataset + failing not_null check with captured exceptions (admin-owned)."""
    h = admin_headers
    conn = client.post(f"{Q}/connections", json={"name": f"noise-{uuid4().hex}", "dsn": source_db}, headers=h).json()
    ds = client.post(
        f"{Q}/datasets/register",
        json={"connection_id": conn["id"], "tables": [{"table_name": "people"}]},
        headers=h,
    ).json()[0]
    check = client.post(
        f"{Q}/checks",
        json={"dataset_id": ds["id"], "check_type": "not_null", "column_name": "email",
              "name": f"noise-chk-{uuid4().hex[:8]}"},
        headers=h,
    ).json()
    run = client.post(f"{Q}/checks/{check['id']}/run", headers=h).json()
    ids = [e["id"] for e in _items(client.get(f"{Q}/exceptions?run_id={run['id']}", headers=h))]
    assert len(ids) >= 3
    return {"conn": conn, "ds": ds, "check": check, "ids": ids}


def _set_snooze(exc_id: int, until: datetime | None, status: str = "muted") -> None:
    with session_factory()() as db:
        e = db.get(ExceptionRecord, exc_id)
        e.status = status
        e.snoozed_until = until
        db.commit()


def _get(client, h, exc_id):
    return next(e for e in _items(client.get(f"{Q}/exceptions?limit=500", headers=h)) if e["id"] == exc_id)


# ------------------------------------------------------------------ snooze ---
def test_snooze_expired_boundary():
    now = datetime(2026, 7, 1, 12, 0, 0)
    e = ExceptionRecord(status="muted", snoozed_until=now + timedelta(seconds=1))
    assert not snooze_expired(e, now)  # just before expiry: still snoozed
    e.snoozed_until = now
    assert snooze_expired(e, now)  # boundary is inclusive
    e.snoozed_until = now - timedelta(seconds=1)
    assert snooze_expired(e, now)  # just after
    e.snoozed_until = None
    assert not snooze_expired(e, now)  # plain mute never lapses
    e.status, e.snoozed_until = "open", now - timedelta(days=1)
    assert not snooze_expired(e, now)  # only muted rows lapse


def test_triage_snooze_sets_expiry_and_event(client, admin_headers, failing):
    exc_id = failing["ids"][0]
    before = utcnow()
    r = client.post(f"{Q}/exceptions/triage",
                    json={"ids": [exc_id], "status": "muted", "snooze_hours": 48}, headers=admin_headers)
    assert r.status_code == 200, r.text
    out = r.json()[0]
    assert out["status"] == "muted"
    until = datetime.fromisoformat(out["snoozed_until"])
    assert before + timedelta(hours=48) <= until <= utcnow() + timedelta(hours=48)
    events = client.get(f"{Q}/exceptions/{exc_id}/events", headers=admin_headers).json()
    assert any(ev["kind"] == "system" and "snoozed until" in ev["comment"] for ev in events)

    # Any other status write clears the snooze.
    r = client.post(f"{Q}/exceptions/triage", json={"ids": [exc_id], "status": "acknowledged"},
                    headers=admin_headers)
    assert r.json()[0]["snoozed_until"] is None


@pytest.mark.parametrize("body", [
    {"status": "acknowledged", "snooze_hours": 4},  # snooze without mute
    {"status": "muted", "snooze_hours": 721},  # over the 30-day cap
    {"status": "muted", "snooze_hours": 0},
])
def test_triage_snooze_validation(client, admin_headers, failing, body):
    r = client.post(f"{Q}/exceptions/triage", json={"ids": [failing["ids"][1]], **body}, headers=admin_headers)
    assert r.status_code == 422, r.text


def test_snooze_lapses_at_read_time_without_worker(client, admin_headers, failing):
    exc_id = failing["ids"][1]
    # Just before expiry: still muted on read.
    _set_snooze(exc_id, utcnow() + timedelta(minutes=5))
    assert _get(client, admin_headers, exc_id)["status"] == "muted"
    # Just after expiry: the list read lapses it to open and records why.
    _set_snooze(exc_id, utcnow() - timedelta(seconds=1))
    row = _get(client, admin_headers, exc_id)
    assert row["status"] == "open"
    assert row["snoozed_until"] is None
    events = client.get(f"{Q}/exceptions/{exc_id}/events", headers=admin_headers).json()
    lapsed = [ev for ev in events if ev["comment"] == "snooze expired"]
    assert len(lapsed) == 1 and lapsed[0]["from_status"] == "muted" and lapsed[0]["to_status"] == "open"


def test_expired_snooze_is_not_suppressed_by_runner(client, admin_headers, failing):
    exc_id = failing["ids"][2]
    _set_snooze(exc_id, utcnow() - timedelta(seconds=1))
    with session_factory()() as db:
        check = db.get(Check, failing["check"]["id"])
        run = run_check(db, check)
        rec = db.get(ExceptionRecord, exc_id)
        assert rec.status == "open"  # re-sighted after expiry -> open, not silently muted
        assert rec.snoozed_until is None
        assert rec.last_run_id == run.id
        assert db.query(ExceptionEvent).filter(
            ExceptionEvent.exception_id == exc_id, ExceptionEvent.comment == "snooze expired"
        ).count() == 1


def test_snooze_requires_editor_on_connection(client, admin_headers, failing):
    email = f"noise-viewer-{uuid4().hex[:8]}@example.com"
    uid = client.post(f"{Q}/auth/users", json={"email": email, "password": "password1", "role": "editor"},
                      headers=admin_headers).json()["id"]
    r = client.post(f"{Q}/auth/users/{uid}/grants",
                    json={"connection_id": failing["conn"]["id"], "role": "viewer"}, headers=admin_headers)
    assert r.status_code == 201, r.text
    tok = client.post(f"{Q}/auth/login", json={"email": email, "password": "password1"}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    r = client.post(f"{Q}/exceptions/triage",
                    json={"ids": [failing["ids"][0]], "status": "muted", "snooze_hours": 2}, headers=h)
    assert r.status_code == 403, r.text
    # Maintenance windows are editor-on-connection too; invisible datasets 404.
    r = client.put(f"{Q}/datasets/{failing['ds']['id']}/knowledge",
                   json={"maintenance_windows": [{"days": [0], "start": "02:00", "end": "03:00"}]}, headers=h)
    assert r.status_code == 403, r.text
    other = client.post(f"{Q}/connections", json={"name": f"noise-other-{uuid4().hex}", "dsn": "sqlite://"},
                        headers=admin_headers).json()
    with session_factory()() as db:
        ds = Dataset(connection_id=other["id"], table_name="hidden", display_name="hidden")
        db.add(ds)
        db.commit()
        hidden_id = ds.id
    assert client.get(f"{Q}/datasets/{hidden_id}/knowledge", headers=h).status_code == 404
    assert client.put(f"{Q}/datasets/{hidden_id}/knowledge", json={}, headers=h).status_code == 404


# ------------------------------------------------------- maintenance windows ---
def test_in_window_basic_wrap_and_days():
    mon_0230 = datetime(2026, 7, 6, 2, 30)  # 2026-07-06 is a Monday
    w = [{"days": [0], "start": "02:00", "end": "04:30", "tz": "UTC"}]
    assert in_window(w, mon_0230)
    assert not in_window(w, datetime(2026, 7, 6, 4, 30))  # end is exclusive
    assert not in_window(w, datetime(2026, 7, 7, 2, 30))  # wrong day (Tuesday)
    assert not in_window([], mon_0230)
    assert not in_window(None, mon_0230)
    wrap = [{"days": [0], "start": "23:00", "end": "01:00", "tz": "UTC"}]
    assert in_window(wrap, datetime(2026, 7, 6, 23, 30))  # Monday evening
    assert in_window(wrap, datetime(2026, 7, 7, 0, 30))  # Tuesday early = Monday's window
    assert not in_window(wrap, datetime(2026, 7, 6, 0, 30))  # Monday early belongs to Sunday
    assert not in_window([{"days": [0], "start": "bad", "end": "01:00"}], mon_0230)  # garbage never suppresses


def test_in_window_non_utc_tracks_dst():
    w = [{"days": ALL_DAYS, "start": "02:00", "end": "03:00", "tz": "America/Chicago"}]
    # 02:30 Chicago = 07:30 UTC in summer (CDT, -5) but 08:30 UTC in winter (CST, -6).
    assert in_window(w, datetime(2026, 7, 6, 7, 30))
    assert not in_window(w, datetime(2026, 7, 6, 8, 30))
    assert in_window(w, datetime(2026, 1, 5, 8, 30))
    assert not in_window(w, datetime(2026, 1, 5, 7, 30))


def test_knowledge_windows_round_trip_and_validation(client, admin_headers, failing):
    url = f"{Q}/datasets/{failing['ds']['id']}/knowledge"
    win = {"days": [6, 0, 0], "start": "02:00", "end": "04:30", "tz": "America/Chicago"}
    r = client.put(url, json={"maintenance_windows": [win]}, headers=admin_headers)
    assert r.status_code == 200, r.text
    assert r.json()["maintenance_windows"] == [{**win, "days": [0, 6]}]
    assert client.get(url, headers=admin_headers).json()["maintenance_windows"][0]["tz"] == "America/Chicago"
    for bad in ({**win, "tz": "Mars/Olympus"}, {**win, "start": "25:00"}, {**win, "days": [7]}, {**win, "days": []}):
        r = client.put(url, json={"maintenance_windows": [bad]}, headers=admin_headers)
        assert r.status_code == 422, bad
    client.put(url, json={"maintenance_windows": []}, headers=admin_headers)


class _FakeChannel:
    def __init__(self, sink):
        self.sink = sink

    def send(self, subject, body, link):
        self.sink.append(subject)


def _window_around(now: datetime) -> dict:
    return {"days": ALL_DAYS, "start": (now - timedelta(hours=1)).strftime("%H:%M"),
            "end": (now + timedelta(hours=1)).strftime("%H:%M"), "tz": "UTC"}


@pytest.mark.parametrize("in_maintenance", [True, False])
def test_maintenance_window_holds_notifications_but_keeps_results(source_db, monkeypatch, in_maintenance):
    init_db()
    sent: list = []
    monkeypatch.setattr(notify, "_channel_for", lambda rule: _FakeChannel(sent))
    with session_factory()() as db:
        conn = Connection(name=f"noise-mw-{uuid4().hex}", kind="sqlite", dsn=source_db)
        db.add(conn)
        db.flush()
        ds = Dataset(connection_id=conn.id, table_name="people", display_name="people")
        db.add(ds)
        db.flush()
        windows = [_window_around(utcnow())] if in_maintenance else []
        db.add(TableKnowledge(dataset_id=ds.id, maintenance_windows=windows))
        db.add(NotificationRule(dataset_id=ds.id, min_severity="error", channel="slack",
                                target="https://hook.example/x", enabled=True))
        check = Check(dataset_id=ds.id, name="mw email", check_type="not_null", column_name="email",
                      params={"tolerance": 0}, severity="error", status="active", last_status="pass")
        db.add(check)
        db.commit()
        run = run_check(db, check)
        db.refresh(run)
        incident = db.query(Incident).filter(Incident.check_id == check.id).one()

        assert run.status == "fail"  # the result is never dropped
        assert run.violation_count > 0
        assert incident.status == "open"
        if in_maintenance:
            assert sent == []
            assert run.metrics.get("maintenance_window") is True
            assert incident.last_notified_at is None  # fires once the window ends
        else:
            assert len(sent) == 1
            assert "maintenance_window" not in (run.metrics or {})
            assert incident.last_notified_at is not None


# ------------------------------------------------------------------ flaky ---
def _check_with_history(statuses: list[str]) -> int:
    """statuses oldest -> newest."""
    with session_factory()() as db:
        conn = Connection(name=f"noise-fl-{uuid4().hex}", kind="sqlite", dsn="sqlite://")
        db.add(conn)
        db.flush()
        ds = Dataset(connection_id=conn.id, table_name="t", display_name="t")
        db.add(ds)
        db.flush()
        check = Check(dataset_id=ds.id, name="fl", check_type="not_null", column_name="x",
                      params={}, severity="error", status="active")
        db.add(check)
        db.flush()
        for s in statuses:
            db.add(CheckRun(check_id=check.id, dataset_id=ds.id, status=s))
            db.flush()  # monotonically increasing ids = run order
        db.commit()
        return check.id


def _flaky(cid: int) -> bool:
    with session_factory()() as db:
        return cid in flaky_check_ids(db, [cid])


def test_flaky_math_on_known_sequences():
    alternating = _check_with_history(["pass", "fail", "pass", "fail", "pass"])
    with session_factory()() as db:
        assert flip_stats(db, [alternating])[alternating] == (5, 4, 4)
    assert _flaky(alternating)
    assert not _flaky(_check_with_history(["fail"] * 8))  # consistently failing is not flaky
    assert not _flaky(_check_with_history(["pass", "fail", "pass"]))  # < 4 runs
    assert not _flaky(_check_with_history(["pass", "fail", "pass", "pass", "pass"]))  # 2 flips < 3
    assert _flaky(_check_with_history(["pass", "fail", "pass", "pass", "error"]))  # exactly 3 flips
    # warn/error count as "not pass": fail<->error is not a flip.
    assert not _flaky(_check_with_history(["fail", "error", "fail", "error", "warn"]))


def test_flaky_hysteresis():
    flapped = ["fail", "pass", "fail", "pass", "fail"]  # 4 flips -> flagged
    # 8 stable runs: the last 10 still hold 1 flip and the 20-run history met the
    # threshold, so the badge stays (no in/out flapping of the badge itself).
    assert _flaky(_check_with_history(flapped + ["pass"] * 8))
    # 10 consecutive stable runs clear it.
    assert not _flaky(_check_with_history(flapped + ["pass"] * 10))
    # A never-flagged check with 1-2 recent flips is not flaky.
    assert not _flaky(_check_with_history(["pass"] * 6 + ["fail", "pass"]))


def test_checks_endpoints_expose_flaky(client, admin_headers):
    cid = _check_with_history(["pass", "fail", "pass", "fail", "pass", "fail"])
    with session_factory()() as db:
        ds_id = db.get(Check, cid).dataset_id
    assert client.get(f"{Q}/checks/{cid}", headers=admin_headers).json()["flaky"] is True
    rows = client.get(f"{Q}/checks?dataset_id={ds_id}", headers=admin_headers).json()
    assert [r["flaky"] for r in rows if r["id"] == cid] == [True]
