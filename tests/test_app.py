import asyncio
import contextlib

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, main, tesla, worker
from app.main import app
from app.mock import VIN


@pytest.fixture()
def client():
    with TestClient(app) as c:
        with db.conn() as conn:
            conn.execute("UPDATE assessments SET status='stopped'")   # leftovers from earlier tests
        assert c.get("/auth/login").status_code == 200             # mock sign-in, lands on /
        yield c


def start(c, **form):
    return c.post("/assessments", data={"vin": VIN, "ref_range_km": "507", **form}, follow_redirects=False)


@pytest.mark.parametrize("cap", ["0", "-75", "inf", "nan", "abc", "9", "1000"])
def test_invalid_capacity_rejected(client, cap):
    assert start(client, ref_capacity_kwh=cap).status_code == 400


@pytest.mark.parametrize("rng", ["nan", "inf", "50"])
def test_invalid_range_rejected(client, rng):
    assert start(client, ref_range_km=rng).status_code == 400


def test_capacity_optional_and_comma_accepted(client):
    assert start(client, ref_capacity_kwh="").status_code == 303
    with db.conn() as conn:
        conn.execute("UPDATE assessments SET status='stopped'")
    assert start(client, ref_capacity_kwh="74,5").status_code == 303


def test_second_start_reuses_running_assessment(client):
    first, second = start(client), start(client)
    assert first.status_code == second.status_code == 303
    assert first.headers["location"] == second.headers["location"]
    with db.conn() as conn:
        assert conn.execute("SELECT count(*) FROM assessments WHERE status='running'").fetchone()[0] == 1


def test_other_reference_values_while_running_are_refused(client):
    assert start(client, ref_capacity_kwh="75").status_code == 303
    assert start(client, ref_capacity_kwh="60").status_code == 409
    assert start(client, ref_range_km="450", ref_capacity_kwh="75").status_code == 409


def test_signing_in_again_keeps_the_same_account(client):
    first = start(client)
    with TestClient(app) as again:
        again.get("/auth/login")
        assert again.get(first.headers["location"]).status_code == 200
        assert start(again).headers["location"] == first.headers["location"]
    with db.conn() as conn:
        assert conn.execute("SELECT count(*) FROM accounts WHERE tesla_sub='mock-mock'").fetchone()[0] == 1


def test_another_tesla_user_gets_their_own_assessment(client, monkeypatch):
    first = start(client)
    exchange = main.client.exchange_code
    monkeypatch.setattr(main.client, "exchange_code", lambda code: exchange("someone-else"))
    with TestClient(app) as other:
        other.get("/auth/login")
        assert other.get(first.headers["location"]).status_code == 404
        second = start(other)
        assert second.status_code == 303 and second.headers["location"] != first.headers["location"]
    assert client.get(second.headers["location"]).status_code == 404
    assert client.get(first.headers["location"]).status_code == 200


def test_token_subject_tolerates_missing_or_broken_id_token():
    assert tesla.token_subject({}) is None
    assert tesla.token_subject({"id_token": "not-a-jwt"}) is None


def test_late_telemetry_inside_the_window_rebuilds_the_report(client):
    url = start(client, ref_capacity_kwh="75").headers["location"]
    with db.conn() as conn:
        a = conn.execute("SELECT * FROM assessments WHERE status='running'").fetchone()
        conn.execute("DELETE FROM telemetry")          # simulator readings left by earlier tests
    worker.finalize(a)
    before = client.get(url + "/report.json").json()["summary"]["soh_pct"]

    def ingest(ts):
        return client.post("/ingest/telemetry", headers={"Authorization": "Bearer test-token"},
                           json={"vin": VIN, "ts": ts, "data": {"NominalFullPackEnergyKwh": 60.0}}).json()

    assert ingest(a["ends_at"] + 5)["reports_rebuilt"] == 0          # after the window: not this report's data
    assert ingest(a["started_at"] + 5)["reports_rebuilt"] == 1
    assert before != 80.0 and client.get(url + "/report.json").json()["summary"]["soh_pct"] == 80.0


def test_transient_tesla_failure_is_stored_so_polling_backs_off(client):
    start(client)
    with db.conn() as conn:
        a = conn.execute("SELECT * FROM assessments WHERE status='running'").fetchone()
        conn.execute("DELETE FROM samples WHERE assessment_id=?", (a["id"],))

    class Down:
        calls = 0

        async def vehicle(self, account_id, vin):
            Down.calls += 1
            raise httpx.ConnectError("tesla is down")

    asyncio.run(worker.poll_one(Down(), a))
    asyncio.run(worker.poll_one(Down(), a))          # next tick: must wait for the interval, not call again
    assert Down.calls == 1
    with db.conn() as conn:
        assert [r["state"] for r in conn.execute("SELECT state FROM samples WHERE assessment_id=?", (a["id"],))] == ["offline"]


def test_one_slow_car_does_not_hold_up_the_others(client, monkeypatch):
    """Two cars, one whose polls hang: the other is still polled, and the hung one is not polled twice."""
    with db.conn() as conn:
        for vin in ("SLOW0000000000001", "FAST0000000000001"):
            conn.execute("INSERT INTO assessments(account_id, vin, ref_range_km, started_at, ends_at) VALUES (1,?,500,0,?)",
                         (vin, 10**10))
    calls = {"SLOW0000000000001": 0, "FAST0000000000001": 0}
    hang = asyncio.Event()

    async def fake_poll(client, a):
        calls[a["vin"]] += 1
        if a["vin"].startswith("SLOW"):
            await hang.wait()

    monkeypatch.setattr(worker, "poll_one", fake_poll)
    saved = worker.cfg.poll_seconds
    object.__setattr__(worker.cfg, "poll_seconds", 1)             # cfg is frozen; a one-second tick

    async def scenario():
        loop = asyncio.create_task(worker.run(None))
        await asyncio.sleep(2.5)                      # three ticks
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop

    try:
        asyncio.run(scenario())
    finally:
        object.__setattr__(worker.cfg, "poll_seconds", saved)
    assert calls["SLOW0000000000001"] == 1 and calls["FAST0000000000001"] >= 2


def test_fault_code_table_fits_its_card(client):
    url = start(client).headers["location"]
    with db.conn() as conn:
        aid = conn.execute("SELECT id FROM assessments WHERE status='running'").fetchone()["id"]

        def only(audience):
            conn.execute("DELETE FROM alerts WHERE assessment_id=?", (aid,))
            conn.execute("INSERT INTO alerts(assessment_id, ts, name, audience, user_text) VALUES (?,?,?,?,?)",
                         (aid, "2026-11-19T23:53:00Z", "PCS_a090_expectedAcVoltageSourceMissing", audience, "Charging slowed"))
            conn.commit()
            return client.get(url).text

        html = only("")
        assert "PCS_a090_expectedAcVoltageSourceMissing" in html
        assert "<th>Audience</th>" not in html                  # no alert names one: an all-dash column is noise
        assert 'class="mono wrap' in html                       # long codes must break instead of widening the table
        assert "<th>Audience</th>" in only("service")


def test_capacity_card_marks_a_figure_that_includes_the_buffer(client):
    # Original capacity is usable capacity; a BMS figure with the reserve buffer in it must not sit unmarked below it.
    url = start(client, ref_capacity_kwh="75").headers["location"]
    with db.conn() as conn:
        a = conn.execute("SELECT * FROM assessments WHERE status='running'").fetchone()
        conn.execute("DELETE FROM telemetry")
        conn.execute("UPDATE assessments SET status='done' WHERE id=?", (a["id"],))   # keep the simulator from adding readings
    db.insert_telemetry(VIN, a["started_at"] + 5, {"NominalFullPackEnergyKwh": 71.5})
    html = client.get(url).text
    assert "Current capacity (incl. reserve buffer)" in html and "71.5 kWh" in html


def test_running_report_says_what_the_owner_can_still_do(client):
    url = start(client).headers["location"]
    html = client.get(url).text
    assert "Figures below are preliminary" in html and "To get more out of the window" in html
    with db.conn() as conn:
        conn.execute("UPDATE assessments SET status='done' WHERE status='running'")
    assert "To get more out of the window" not in client.get(url).text      # nothing left to do once it is over
