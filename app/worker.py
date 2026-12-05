"""Background sampler: one asyncio task polls every running assessment."""
import asyncio
import hashlib
import hmac
import json
import logging
import time

import httpx

from . import db, metrics, runlog, soh, vin as vindec
from .config import cfg
from .tesla import AuthExpired, VehicleUnavailable, alert_time, parse_alerts

log = logging.getLogger("batteryhealth.worker")


def load_samples(assessment_id: int) -> list[soh.Sample]:
    with db.conn() as c:
        rows = c.execute("SELECT * FROM samples WHERE assessment_id=? ORDER BY ts", (assessment_id,)).fetchall()
    keys = soh.Sample.__dataclass_fields__.keys()
    return [soh.Sample(**{k: r[k] for k in keys}) for r in rows]


def report_id(a) -> str:
    """Stable, non-guessable reference printed on the report."""
    h = hmac.new(cfg.secret_key.encode(), f"report:{a['id']}:{a['vin']}".encode(), hashlib.sha256).hexdigest()[:12].upper()
    return f"{h[:4]} {h[4:8]} {h[8:]}"


def compose(samples: list[soh.Sample], tele: dict, alerts: list[dict], ref_range_km: float,
            ref_capacity_kwh: float | None, window_end: int | None) -> dict:
    """The computed part of a report, shared by live assessments and replay."""
    derived = None if ref_capacity_kwh else metrics.derive_capacity(tele, ref_range_km)
    res = soh.compute(samples, ref_range_km, ref_capacity_kwh or (derived and derived["kwh"]))
    mets, summary = metrics.build(res, tele, alerts, ref_range_km, ref_capacity_kwh, window_end=window_end, derived=derived)
    reference = {"range_km": ref_range_km, "capacity_kwh": ref_capacity_kwh or (derived and derived["kwh"]),
                 "capacity_source": "entered" if ref_capacity_kwh else "derived" if derived else None,
                 "derivation": derived}
    return {"estimate": res.to_dict(), "summary": summary, "metrics": [x.to_dict() for x in mets],
            "reference": reference, "energy": metrics.energy(tele), "bricks": metrics.brick_series(tele),
            "advice": metrics.advice(res, tele)}


def build_report(a) -> dict:
    """Compute the full report for an assessment row. Safe to call while it is still running."""
    samples = load_samples(a["id"])
    tele = db.load_telemetry(a["vin"], a["started_at"], a["ends_at"])
    with db.conn() as c:
        alerts = clean_alerts(dict(r) for r in c.execute("SELECT * FROM alerts WHERE assessment_id=?", (a["id"],)))
        cfg_row = c.execute("SELECT car_type, car_version, trim, wheel_type FROM samples WHERE assessment_id=? "
                            "AND car_type IS NOT NULL ORDER BY ts DESC LIMIT 1", (a["id"],)).fetchone()
    body = compose(samples, tele, alerts, a["ref_range_km"], a["ref_capacity_kwh"],
                   window_end=min(a["ends_at"], int(time.time())))
    vehicle = vindec.decode(a["vin"]) | ({k: cfg_row[k] for k in cfg_row.keys()} if cfg_row else {})
    return {"report_id": report_id(a), "vehicle": vehicle, **body,
            "alerts": [{"name": x["name"], "time": x["ts"], "audience": x["audience"], "text": x["user_text"],
                        "bms": str(x["name"]).upper().startswith("BMS")} for x in alerts],
            "samples": [{"ts": s.ts, "state": s.state, "battery_level": s.battery_level,
                         "charging_state": s.charging_state} for s in samples]}


def _store(aid: int, state: str, d: dict | None = None) -> None:
    cs, vs = (d or {}).get("charge_state") or {}, (d or {}).get("vehicle_state") or {}
    vc = (d or {}).get("vehicle_config") or {}
    with db.conn() as c:
        c.execute(
            """INSERT INTO samples(assessment_id, ts, state, battery_level, usable_battery_level, battery_range_mi,
               charge_energy_added, charging_state, charger_power, odometer_mi, outside_temp, car_type, car_version, trim, wheel_type)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (aid, int(time.time()), state, cs.get("battery_level"), cs.get("usable_battery_level"),
             cs.get("battery_range"), cs.get("charge_energy_added"), cs.get("charging_state"),
             cs.get("charger_power"), vs.get("odometer"), ((d or {}).get("climate_state") or {}).get("outside_temp"),
             vc.get("car_type"), vs.get("car_version"), vc.get("trim_badging"), vc.get("wheel_type")),
        )


def clean_alerts(rows) -> list[dict]:
    """Alert rows with a uniform time, one per (time, name), newest first.

    Times are normalised here as well as on insert because rows stored by an
    earlier version carry Tesla's raw time text.
    """
    seen: dict[tuple, dict] = {}
    for r in rows:
        r = {**r, "ts": alert_time(r.get("ts"))}
        seen.setdefault((r["ts"], r["name"]), r)
    return sorted(seen.values(), key=lambda r: r["ts"] or "", reverse=True)


def alert_row(al: dict) -> dict:
    return {"ts": alert_time(al.get("time")), "name": al.get("name", "?"), "audience": ",".join(al.get("audience") or []),
            "user_text": al.get("user_text")}


async def fetch_alerts(client, a) -> None:
    try:
        raw = await client.recent_alerts(a["account_id"], a["vin"])
        runlog.record(a, "alerts", raw)
        rows = [alert_row(al) for al in parse_alerts(raw)]
    except Exception as e:  # not worth failing an assessment over
        log.info("alerts unavailable for %s: %s", a["vin"], e)
        runlog.record(a, "alerts_error", str(e)[:300])
        return
    with db.conn() as c:
        for r in rows:
            c.execute("INSERT OR IGNORE INTO alerts(assessment_id, ts, name, audience, user_text) VALUES (?,?,?,?,?)",
                      (a["id"], r["ts"], r["name"], r["audience"], r["user_text"]))


def finalize(a) -> None:
    """Build the report and store it as the assessment's result. Also used to rebuild it for late telemetry."""
    rep = build_report(a)
    with db.conn() as c:
        c.execute("UPDATE assessments SET status='done', result_json=? WHERE id=?", (json.dumps(rep), a["id"]))
    runlog.record(a, "done", {"ends_at": a["ends_at"], **rep["summary"]})


async def poll_one(client, a) -> None:
    now = int(time.time())
    if now >= a["ends_at"]:
        await fetch_alerts(client, a)
        finalize(a)
        return

    with db.conn() as c:
        last = c.execute("SELECT ts, charging_state, state FROM samples WHERE assessment_id=? ORDER BY ts DESC LIMIT 1",
                         (a["id"],)).fetchone()
    charging = bool(last and last["charging_state"] == "Charging")
    interval = cfg.poll_seconds if charging else cfg.idle_poll_seconds
    if last and now - last["ts"] < interval:
        return

    try:
        v = await client.vehicle(a["account_id"], a["vin"])       # no call to the car
        runlog.record(a, "vehicle", v)
        if v.get("state") != "online":
            _store(a["id"], v.get("state") or "offline")           # never wake a sleeping car from the poller
            return
        d = await client.vehicle_data(a["account_id"], a["vin"])
        runlog.record(a, "vehicle_data", d)
        _store(a["id"], "online", d)
        if cfg.mock:
            tele = client.telemetry(a["vin"])
            db.insert_telemetry(a["vin"], int(time.time()), tele)
            runlog.record(a, "telemetry", {"ts": int(time.time()), "data": tele})
    except VehicleUnavailable as e:
        runlog.record(a, "unavailable", str(e)[:300])
        _store(a["id"], "asleep")
    except httpx.HTTPError as e:
        # Tesla 5xx or a network error. Store the attempt so the next one waits for the normal
        # interval; without a sample the loop would retry the billable call every tick.
        runlog.record(a, "error", str(e)[:300])
        _store(a["id"], "offline")
    except AuthExpired as e:
        with db.conn() as c:
            c.execute("UPDATE assessments SET status='error', note=? WHERE id=?",
                      (f"Tesla authorisation expired; owner must reconnect. ({e})"[:300], a["id"]))


MAX_CONCURRENT_POLLS = 8


async def _guarded(client, a, limit: asyncio.Semaphore) -> None:
    async with limit:
        try:
            await poll_one(client, a)
        except Exception:
            log.exception("poll failed for assessment %s", a["id"])


async def run(client) -> None:
    """Poll every running assessment, each in its own task.

    A slow or unreachable car can take a minute per poll (two 30-second
    requests), so polls run side by side, at most MAX_CONCURRENT_POLLS at a
    time, and an assessment whose previous poll is still going is not polled
    again until it finishes.
    """
    tick = max(1, min(cfg.poll_seconds, cfg.idle_poll_seconds, 60))
    limit = asyncio.Semaphore(MAX_CONCURRENT_POLLS)
    in_flight: dict[int, asyncio.Task] = {}
    try:
        while True:
            try:
                with db.conn() as c:
                    running = c.execute("SELECT * FROM assessments WHERE status='running'").fetchall()
                for a in running:
                    if a["id"] not in in_flight:
                        task = asyncio.create_task(_guarded(client, a, limit))
                        in_flight[a["id"]] = task
                        task.add_done_callback(lambda _t, aid=a["id"]: in_flight.pop(aid, None))
            except Exception:
                log.exception("worker loop error")
            await asyncio.sleep(tick)
    finally:
        for task in list(in_flight.values()):
            task.cancel()
