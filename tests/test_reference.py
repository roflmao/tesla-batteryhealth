import json

import pytest
from fastapi.testclient import TestClient

from app import db, metrics, reference, worker
from app.main import app
from app.mock import TRUE_CAPACITY_KWH, TRUE_FULL_RANGE_MI, VIN
from app.soh import KM_PER_MI


def pack(capacity=TRUE_CAPACITY_KWH, full_mi=TRUE_FULL_RANGE_MI, buffer=3.0, socs=range(40, 91, 5)):
    """Telemetry for a car charging from 40 to 90 %, as RatedRange and EnergyRemaining on separate timestamps."""
    return {"RatedRange": [(i * 600, full_mi * s / 100) for i, s in enumerate(socs)],
            "EnergyRemaining": [(i * 600 + 7, buffer + capacity * s / 100) for i, s in enumerate(socs)]}


# ---- 2. capacity when new, derived from range when new -------------------------------------

def test_derived_capacity_recovers_the_pack_and_ignores_the_buffer():
    # The car's factor is 68.4 kWh / 289 mi. Range when new of 330 mi means 78.1 kWh usable when new.
    d = metrics.derive_capacity(pack(), ref_range_km=330 * KM_PER_MI)
    assert d["kwh"] == pytest.approx(68.4 / 289 * 330, abs=0.2)
    assert d["buffer_kwh"] == pytest.approx(3.0, abs=0.2)


@pytest.mark.parametrize("tele", [
    {},                                                           # no telemetry
    pack(socs=range(60, 71, 2)),                                  # span too small to trust the slope
    pack(socs=(50, 80)),                                          # too few readings
    pack(buffer=40.0),                                            # implausible intercept: not what we assume
])
def test_no_derivation_without_enough_good_data(tele):
    assert metrics.derive_capacity(tele, ref_range_km=500) is None


def test_derived_capacity_feeds_the_charge_method_but_not_the_bms_method():
    tele = pack() | {"NominalFullPackEnergyKwh": [(0, 71.4)]}
    body = worker.compose([], tele, [], ref_range_km=330 * KM_PER_MI, ref_capacity_kwh=None, window_end=None)
    assert body["reference"]["capacity_source"] == "derived"
    assert body["reference"]["capacity_kwh"] == pytest.approx(78.1, abs=0.2)
    assert body["summary"]["soh_method"] is None or "BMS" not in body["summary"]["soh_method"]


def test_entered_capacity_wins_over_derivation():
    body = worker.compose([], pack(), [], ref_range_km=500, ref_capacity_kwh=75.0, window_end=None)
    assert body["reference"]["capacity_source"] == "entered" and body["reference"]["derivation"] is None


# ---- 1. suggestions on the start form -----------------------------------------------------

@pytest.fixture()
def client():
    with TestClient(app) as c:
        with db.conn() as conn:
            conn.execute("UPDATE assessments SET status='stopped'")
        c.get("/auth/login")
        yield c


@pytest.fixture()
def table(tmp_path, monkeypatch):
    path = tmp_path / "reference_values.json"
    monkeypatch.setattr(reference, "TABLE_PATH", str(path))
    return lambda entries: path.write_text(json.dumps({"capacity": entries}))


def test_table_suggests_only_an_unambiguous_capacity(table):
    model3 = "5YJ3E1EA5KF000000"                                  # 2019 Model 3, Fremont
    table([{"model": "Model 3", "years": [2019, 2020], "plants": ["F"], "trim_badging": ["74d"], "usable_kwh": 75.0},
           {"model": "Model 3", "years": [2019, 2020], "plants": ["F"], "trim_badging": ["50"], "usable_kwh": 50.0}])
    assert reference.table_capacity(model3, "74d")["value"] == 75.0
    assert reference.table_capacity(model3, None) is None         # trim unknown: two packs match
    assert reference.table_capacity("5YJ3E1EA5PF000000", "74d") is None          # 2023: not in the table
    assert reference.table_capacity("LRW3E1EA5KC000000", "74d") is None          # Shanghai: plant not listed


def test_previous_assessment_is_suggested_first(client, table):
    table([{"model": "Model 3", "years": [2015, 2030], "usable_kwh": 50.0}])
    with db.conn() as conn:
        acc = conn.execute("SELECT id FROM accounts WHERE tesla_sub='mock-mock'").fetchone()["id"]
    assert reference.suggest(acc, VIN)["ref_capacity_kwh"]["value"] in (50.0, 75.0, 74.5)
    client.post("/assessments", data={"vin": VIN, "ref_range_km": "512", "ref_capacity_kwh": "77.7"}, follow_redirects=False)
    s = reference.suggest(acc, VIN)
    assert s["ref_range_km"] == {"value": 512.0, "why": "from your last assessment of this car"}
    assert s["ref_capacity_kwh"]["value"] == 77.7


def test_start_form_carries_the_suggestions(client):
    client.post("/assessments", data={"vin": VIN, "ref_range_km": "509"}, follow_redirects=False)
    page = client.get("/").text
    data = json.loads(page.split('<script type="application/json" id="suggestions">')[1].split("</script>")[0])
    assert data[VIN]["ref_range_km"]["value"] == 509.0


def test_derivation_survives_readings_out_of_step():
    # Range and energy every 300 s but almost half an interval apart, while charging fast.
    socs = list(range(30, 91, 3))
    tele = {"RatedRange": [(i * 300, 289 * s / 100) for i, s in enumerate(socs)],
            "EnergyRemaining": [(i * 300 + 140, 3.0 + 68.4 * (s + 3 * 140 / 300) / 100) for i, s in enumerate(socs)]}
    assert metrics.derive_capacity(tele, ref_range_km=330 * KM_PER_MI)["kwh"] == pytest.approx(78.1, abs=0.3)



@pytest.mark.parametrize("vin, trim, expected", [
    ("LRW3E7EK1RC000000", None, 75.0),        # 2024 Shanghai Model 3, lithium-ion: Highland Long Range / Performance
    ("LRW3E7FK1RC000000", None, 57.0),        # 2024 Shanghai Model 3, LFP (character 7 F): Highland RWD
    ("LRWYGDEE1TC000000", None, None),        # 2026 Shanghai Model Y, lithium-ion: several packs shipped
    ("7SAYGDEE1TA000000", None, None),        # 2026 Austin Model Y: no sourced figure
    ("5YJSA1E26HF000000", "75d", 72.5),       # 2017 Model S 75D
    ("5YJSA1E26HF000000", None, None),        # 2017 Model S, trim unknown: 75D, 90D or 100D
    ("5YJSA1E26HF000000", "p100d", None),     # 100D: sources disagree
])
def test_shipped_table(vin, trim, expected):
    got = reference.table_capacity(vin, trim)
    assert (got and got["value"]) == expected or (got is None and expected is None)


def test_shipped_table_entries_are_well_formed():
    data = json.load(open(reference.TABLE_PATH))["capacity"]
    for e in data:
        assert e["model"] and len(e["years"]) == 2 and e["years"][0] <= e["years"][1]
        assert 10 <= e["usable_kwh"] <= 250 and e["source"].startswith("https://")
