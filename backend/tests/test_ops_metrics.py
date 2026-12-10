"""Operations analytics (#248): MTTA/MTTR, action rate, downtime, noise funnel and
check hygiene over seeded triage timelines with exactly-known answers.

The app DB is shared across the test session, so exact assertions run either on
``compute_summary`` scoped to this test's own dataset ids, or through the API with
a unique domain/team or a grant-limited user that can only see this test's rows.
"""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.core import ops_metrics
from app.db import session_factory
from app.models import (
    Check,
    CheckRun,
    Connection,
    Dataset,
    ExceptionRecord,
    Incident,
    IncidentEvent,
    TableKnowledge,
    User,
    utcnow,
)

API = "/api/v1/ops/summary"


def _u() -> str:
    return uuid4().hex[:12]


def _conn(db) -> Connection:
    c = Connection(name=f"ops-{_u()}", kind="sqlite", dsn="sqlite://")
    db.add(c)
    db.flush()
    return c


def _dataset(db, conn, *, domain=None, team=None) -> Dataset:
    ds = Dataset(connection_id=conn.id, table_name=f"t_{_u()}")
    db.add(ds)
    db.flush()
    if domain is not None or team is not None:
        db.add(TableKnowledge(dataset_id=ds.id, domain=domain or "", team=team or ""))
        db.flush()
    return ds


def _check(db, ds, name="chk", status="active") -> Check:
    c = Check(dataset_id=ds.id, name=f"{name}-{_u()}", check_type="not_null", status=status)
    db.add(c)
    db.flush()
    return c


def _run(db, chk, *, status="pass", violations=0, at=None) -> CheckRun:
    r = CheckRun(
        check_id=chk.id,
        dataset_id=chk.dataset_id,
        status=status,
        violation_count=violations,
        started_at=at or utcnow() - timedelta(hours=1),
    )
    db.add(r)
    db.flush()
    return r


def _incident(db, chk, *, first_seen, resolved_at=None) -> Incident:
    inc = Incident(
        dataset_id=chk.dataset_id,
        check_id=chk.id,
        dedupe_key=f"ops-{_u()}",
        title="ops incident",
        status="resolved" if resolved_at else "open",
        first_seen_at=first_seen,
        last_seen_at=first_seen,
        resolved_at=resolved_at,
    )
    db.add(inc)
    db.flush()
    return inc


def _event(db, inc, kind, at, user_id=None):
    db.add(IncidentEvent(incident_id=inc.id, kind=kind, user_id=user_id, created_at=at))
    db.flush()


def _user(db) -> User:
    u = User(email=f"ops-{_u()}@x.com", name="ops", password_hash="x", role="editor")
    db.add(u)
    db.flush()
    return u


def _exceptions(db, chk, run, statuses, *, first_seen=None):
    now = utcnow()
    for st in statuses:
        db.add(
            ExceptionRecord(
                run_id=run.id,
                check_id=chk.id,
                dataset_id=chk.dataset_id,
                status=st,
                marked_at=None if st == "open" else now - timedelta(minutes=5),
                first_seen_at=first_seen or now - timedelta(days=1),
            )
        )
    db.flush()


@pytest.fixture
def db(client):  # `client` ensures the app DB is initialised
    with session_factory()() as s:
        yield s
        s.commit()


# ------------------------------------------------------------ MTTA / MTTR ----
def test_mtta_mttr_and_action_rate_exact(db):
    conn = _conn(db)
    ds = _dataset(db, conn)
    chk = _check(db, ds)
    human = _user(db)
    now = utcnow()

    t1 = now - timedelta(days=2)
    i1 = _incident(db, chk, first_seen=t1, resolved_at=t1 + timedelta(minutes=60))
    _event(db, i1, "opened", t1)
    _event(db, i1, "acknowledged", t1 + timedelta(minutes=10), user_id=human.id)
    _event(db, i1, "acknowledged", t1 + timedelta(minutes=20), user_id=human.id)  # re-ack ignored
    _event(db, i1, "resolved", t1 + timedelta(minutes=60), user_id=human.id)

    # Never acknowledged, still open: changes count, not MTTA.
    _incident(db, chk, first_seen=now - timedelta(days=1))

    # Machine recovery (user_id None): counts for MTTR, not for human action.
    t3 = now - timedelta(days=3)
    i3 = _incident(db, chk, first_seen=t3, resolved_at=t3 + timedelta(minutes=30))
    _event(db, i3, "resolved", t3 + timedelta(minutes=30))

    # Opened before the window: excluded from every timing.
    t4 = now - timedelta(days=40)
    i4 = _incident(db, chk, first_seen=t4, resolved_at=t4 + timedelta(minutes=1))
    _event(db, i4, "acknowledged", t4 + timedelta(seconds=1), user_id=human.id)

    s = ops_metrics.compute_summary(db, [ds.id], 30)
    assert (s.mtta.count, s.mtta.measured) == (3, 1)
    assert s.mtta.mean_seconds == 600.0 and s.mtta.median_seconds == 600.0
    assert (s.mttr.count, s.mttr.measured) == (3, 2)
    assert s.mttr.mean_seconds == 2700.0 and s.mttr.median_seconds == 2700.0
    assert (s.action_rate.total, s.action_rate.actioned) == (3, 1)
    assert s.action_rate.rate == pytest.approx(0.3333)
    assert sum(p.incidents_opened for p in s.daily) == 3
    assert sum(p.incidents_resolved for p in s.daily) == 2


def test_empty_window_is_null_not_zero(db):
    ds = _dataset(db, _conn(db))
    s = ops_metrics.compute_summary(db, [ds.id], 30)
    assert s.mtta.count == 0 and s.mtta.measured == 0
    assert s.mtta.mean_seconds is None and s.mtta.median_seconds is None
    assert s.mttr.mean_seconds is None
    assert s.action_rate.rate is None
    f = s.funnel
    assert (f.created, f.triaged, f.suppressed, f.resolved, f.still_open) == (0, 0, 0, 0, 0)
    assert f.triaged_pct is None and f.suppressed_pct is None
    assert f.resolved_pct is None and f.still_open_pct is None
    assert s.downtime_total_minutes == 0 and s.downtime_top == []
    assert s.never_failed == [] and s.untriaged == [] and s.noisy == []
    # Zero-filled daily series: every UTC day the window touches (31 for 30d).
    assert len(s.daily) == 31
    assert all(p.incidents_opened == 0 and p.downtime_minutes == 0 for p in s.daily)


def test_days_is_clamped():
    assert ops_metrics.clamp_days(1) == 7
    assert ops_metrics.clamp_days(365) == 90
    assert ops_metrics.clamp_days(45) == 45


# -------------------------------------------------------------- downtime ----
def test_downtime_merge_and_daily_cap_pure():
    d0 = datetime(2026, 1, 10)
    ws, we = datetime(2026, 1, 1), datetime(2026, 2, 1)
    per_day = ops_metrics.merged_downtime_by_day(
        [
            (d0, d0 + timedelta(days=3)),  # 3 full days
            (d0 + timedelta(days=1), d0 + timedelta(days=1, hours=12)),  # inside: no double count
            (d0 + timedelta(days=2, hours=12), d0 + timedelta(days=3, hours=6)),  # +6h past
        ],
        ws,
        we,
    )
    assert [per_day[d0.date() + timedelta(days=i)] / 60 for i in range(4)] == [1440, 1440, 1440, 360]
    # Clipping: only the in-window part counts.
    clipped = ops_metrics.merged_downtime_by_day(
        [(ws - timedelta(days=5), ws + timedelta(hours=2))], ws, we
    )
    assert clipped == {ws.date(): 7200.0}


def test_downtime_via_summary(db):
    conn = _conn(db)
    ds = _dataset(db, conn)
    chk = _check(db, ds)
    now = utcnow()
    d0 = datetime.combine((now - timedelta(days=10)).date(), datetime.min.time())
    _incident(db, chk, first_seen=d0, resolved_at=d0 + timedelta(days=3))
    _incident(db, chk, first_seen=d0 + timedelta(days=1), resolved_at=d0 + timedelta(days=1, hours=12))
    _incident(
        db, chk, first_seen=d0 + timedelta(days=2, hours=12), resolved_at=d0 + timedelta(days=3, hours=6)
    )

    s = ops_metrics.compute_summary(db, [ds.id], 30)
    assert s.downtime_total_minutes == 4680.0
    assert s.downtime_top == [{"dataset_id": ds.id, "name": ds.table_name, "minutes": 4680.0}]
    by_day = {p.day: p.downtime_minutes for p in s.daily}
    assert [by_day[d0.date() + timedelta(days=i)] for i in range(4)] == [1440, 1440, 1440, 360]
    assert max(by_day.values()) <= 1440


# ---------------------------------------------------------------- funnel ----
def test_noise_funnel_exact_counts_and_percentages(db):
    ds = _dataset(db, _conn(db))
    chk = _check(db, ds)
    run = _run(db, chk, status="fail", violations=10)
    _exceptions(
        db,
        chk,
        run,
        ["expected", "expected", "muted", "resolved", "resolved", "resolved",
         "acknowledged", "acknowledged", "open", "open"],
    )
    _exceptions(db, chk, run, ["open"], first_seen=utcnow() - timedelta(days=40))  # outside

    f = ops_metrics.compute_summary(db, [ds.id], 30).funnel
    assert (f.created, f.triaged, f.suppressed, f.resolved, f.still_open) == (10, 8, 3, 3, 4)
    assert (f.triaged_pct, f.suppressed_pct, f.resolved_pct, f.still_open_pct) == (
        80.0, 30.0, 30.0, 40.0,
    )


# --------------------------------------------------------------- hygiene ----
def test_check_hygiene_lists(db):
    ds = _dataset(db, _conn(db))
    now = utcnow()
    c_pass = _check(db, ds, "pass")
    for h in (1, 2, 3):
        _run(db, c_pass, status="pass", at=now - timedelta(hours=h))
    c_fail = _check(db, ds, "fail")
    for h, (st, v) in enumerate([("pass", 0), ("fail", 4), ("fail", 6), ("fail", 10)], start=1):
        _run(db, c_fail, status=st, violations=v, at=now - timedelta(hours=h))
    c_zero = _check(db, ds, "zero")  # never run: in no list
    c_unread = _check(db, ds, "unread")
    run = _run(db, c_unread, status="fail", violations=12)
    _exceptions(db, c_unread, run, ["open"] * 12)
    c_read = _check(db, ds, "read")  # 12 exceptions but one triaged -> not "unread"
    run2 = _run(db, c_read, status="fail", violations=0)
    _exceptions(db, c_read, run2, ["open"] * 11 + ["resolved"])
    c_disabled = _check(db, ds, "disabled", status="disabled")
    _run(db, c_disabled, status="pass")

    s = ops_metrics.compute_summary(db, [ds.id], 30)
    never = {i.check_id: i.value for i in s.never_failed}
    assert never == {c_pass.id: 3.0}
    assert [(i.check_id, i.value) for i in s.untriaged] == [(c_unread.id, 12.0)]
    assert [(i.check_id, i.value) for i in s.noisy] == [(c_unread.id, 12.0), (c_fail.id, 5.0)]
    every = {i.check_id for i in s.never_failed + s.untriaged + s.noisy}
    assert c_zero.id not in every and c_disabled.id not in every
    item = s.untriaged[0]
    assert item.dataset_id == ds.id and item.dataset_name == ds.table_name
    assert item.check_name == c_unread.name


# ---------------------------------------------------------- API + scoping ----
def _mk_user(client, admin_headers, role="viewer"):
    email = f"ops-{_u()}@x.com"
    r = client.post(
        "/api/v1/auth/users",
        json={"email": email, "name": email, "password": "password1", "role": role},
        headers=admin_headers,
    )
    assert r.status_code == 201, r.text
    tok = client.post("/api/v1/auth/login", json={"email": email, "password": "password1"}).json()
    return r.json(), {"Authorization": f"Bearer {tok['access_token']}"}


def _seed_ack(db, ds, minutes, statuses):
    chk = _check(db, ds)
    t = utcnow() - timedelta(days=1)
    inc = _incident(db, chk, first_seen=t)
    _event(db, inc, "acknowledged", t + timedelta(minutes=minutes))
    _exceptions(db, chk, _run(db, chk, status="fail"), statuses)


def test_api_requires_auth(client):
    assert client.get(API).status_code == 401


def test_api_domain_and_team_filters_narrow_every_figure(client, admin_headers):
    dom, team = f"Finance-{_u()}", f"Ops-{_u()}"
    with session_factory()() as db:
        conn = _conn(db)
        a = _dataset(db, conn, domain=f"  {dom.upper()} ", team=team)
        b = _dataset(db, conn, domain=dom, team="someone-else")
        other = _dataset(db, conn)  # no knowledge row
        _seed_ack(db, a, 5, ["open", "muted"])
        _seed_ack(db, b, 50, ["open"])
        _seed_ack(db, other, 500, ["open"] * 3)
        db.commit()

    body = client.get(API, params={"domain": dom.lower()}, headers=admin_headers).json()
    assert body["mtta"]["count"] == 2 and body["mtta"]["median_seconds"] == 1650.0
    assert body["funnel"]["created"] == 3 and body["funnel"]["suppressed"] == 1
    assert body["domain"] == dom.lower()

    body = client.get(
        API, params={"domain": dom, "team": f" {team.upper()} "}, headers=admin_headers
    ).json()
    assert body["mtta"]["count"] == 1 and body["mtta"]["median_seconds"] == 300.0
    assert body["funnel"]["created"] == 2 and body["funnel"]["suppressed_pct"] == 50.0
    assert sum(p["exceptions_created"] for p in body["daily"]) == 2
    assert body["window_label"] == "last 30d (UTC)" and body["days"] == 30


def test_api_limited_grant_sees_only_granted_numbers(client, admin_headers):
    with session_factory()() as db:
        mine, theirs = _conn(db), _conn(db)
        _seed_ack(db, _dataset(db, mine), 5, ["open", "expected"])
        _seed_ack(db, _dataset(db, theirs), 50, ["open"] * 4)
        db.commit()
        mine_id = mine.id

    viewer, vh = _mk_user(client, admin_headers)
    r = client.post(
        f"/api/v1/auth/users/{viewer['id']}/grants",
        json={"connection_id": mine_id, "role": "viewer"},
        headers=admin_headers,
    )
    assert r.status_code == 201, r.text

    body = client.get(API, params={"days": 365}, headers=vh).json()
    assert body["days"] == 90 and body["window_label"] == "last 90d (UTC)"
    assert body["mtta"]["count"] == 1 and body["mtta"]["median_seconds"] == 300.0
    assert body["funnel"]["created"] == 2 and body["funnel"]["suppressed"] == 1
    assert body["downtime"]["top"][0]["minutes"] > 0
    assert len(body["downtime"]["top"]) == 1
