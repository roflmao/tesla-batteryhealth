"""Suggested "when new" reference values for the start form.

Suggestions are a starting point the user confirms, never a silent default:
state of health is measured against these numbers, so a wrong one makes the
report confidently wrong. In order of trust:

1. The values entered for the same car in this account's last assessment.
2. Usable capacity from app/reference_values.json, when every entry that
   matches the car's model, model year, plant, VIN character 7 and (if known)
   trim gives the same value. Where one model name shipped with several packs,
   or sources disagree, nothing is suggested.

Range when new is only suggested from earlier assessments: what the car
displays at 100 % differs by market and wheel size, so no table can give it.
"""
import json
import os

from . import db, vin as vindec

TABLE_PATH = os.path.join(os.path.dirname(__file__), "reference_values.json")


def _table() -> list[dict]:
    try:
        with open(TABLE_PATH) as f:
            return json.load(f).get("capacity", [])
    except FileNotFoundError:
        return []


def table_capacity(vin: str, trim: str | None) -> dict | None:
    """The one usable capacity the table gives for this car, or None if none or several match."""
    car = vindec.decode(vin)
    if not car.get("model") or not car.get("year"):
        return None
    plant = vin.upper()[10]
    matches = []
    for e in _table():
        lo, hi = e["years"][0], e["years"][-1]
        if e["model"] != car["model"] or not lo <= car["year"] <= hi:
            continue
        if e.get("plants") and plant not in e["plants"]:
            continue
        # VIN character 7 (E lithium-ion, F LFP) is documented by Tesla from model year 2024 only.
        if e.get("vin7") and car["year"] >= 2024 and vin.upper()[6] != e["vin7"]:
            continue
        if e.get("trim_badging") and trim and trim.lower() not in [t.lower() for t in e["trim_badging"]]:
            continue
        matches.append(e)
    values = {e["usable_kwh"] for e in matches}
    if len(values) != 1:
        return None
    e = matches[0]
    label = f"{car['year']} {car['model']}" + (f" ({trim})" if trim else "")
    return {"value": e["usable_kwh"], "why": f"typical for a {label}; check it against your car's papers",
            "source": e.get("source")}


def suggest(account_id: int, vin: str) -> dict:
    """{"ref_range_km": {...} | None, "ref_capacity_kwh": {...} | None}, each with "value" and "why"."""
    with db.conn() as c:
        last = c.execute("SELECT ref_range_km, ref_capacity_kwh FROM assessments WHERE account_id=? AND vin=? "
                         "ORDER BY id DESC LIMIT 1", (account_id, vin)).fetchone()
        trim_row = c.execute("SELECT s.trim FROM samples s JOIN assessments a ON a.id = s.assessment_id "
                             "WHERE a.account_id=? AND a.vin=? AND s.trim IS NOT NULL ORDER BY s.ts DESC LIMIT 1",
                             (account_id, vin)).fetchone()
    previous = "from your last assessment of this car"
    out = {"ref_range_km": {"value": last["ref_range_km"], "why": previous} if last else None,
           "ref_capacity_kwh": None}
    if last and last["ref_capacity_kwh"]:
        out["ref_capacity_kwh"] = {"value": last["ref_capacity_kwh"], "why": previous}
    else:
        out["ref_capacity_kwh"] = table_capacity(vin, trim_row["trim"] if trim_row else None)
    return out
