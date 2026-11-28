from app import db, metrics


def test_invalid_telemetry_values_are_dropped():
    out = db.normalize_telemetry({"NominalFullPackEnergyKwh": {"invalid": True}, "Soc": {"doubleValue": 55.5},
                                  "Hvil": {"stringValue": "HvilStatusOk"}, "IsolationResistance": "4100"})
    assert out == {"Soc": 55.5, "Hvil": "HvilStatusOk", "IsolationResistance": 4100.0}


def test_energy_split_with_speed_on_other_timestamps():
    # Energy counter every 600 s, speed reported only when it changes, never on the same second.
    tele = {"LifetimeEnergyUsed": [(0, 100.0), (600, 103.0), (1200, 103.2), (1800, 105.0)],
            "VehicleSpeed": [(-50, 0.0), (30, 60.0), (590, 0.0), (1300, 50.0), (1700, 0.0)]}
    e = metrics.energy(tele)
    assert (e["driving_kwh"], e["standing_kwh"]) == (4.8, 0.2)


def test_brick_readings_pair_up_without_shared_timestamps():
    tele = {"BrickVoltageMax": [(0, 4.00), (300, 4.05)], "BrickVoltageMin": [(10, 3.98), (600, 4.01)]}
    assert metrics.brick_series(tele) == [[10, 4.00, 3.98], [300, 4.05, 3.98], [600, 4.05, 4.01]]


def test_motor_leak_uses_last_known_speed():
    tele = {"IsolationResistance": [(100, 4000.0), (400, 1500.0), (900, 4000.0)],
            "VehicleSpeed": [(0, 0.0), (350, 70.0), (800, 0.0)],
            "BrickVoltageMax": [(0, 4.0)], "BrickVoltageMin": [(0, 3.99)]}
    from app.soh import Result
    mets, _ = metrics.build(Result(), tele, [], 500, None)
    leak = {m.key: m for m in mets}["motor_leak"]
    assert leak.value == "Possible leakage" and leak.status == "watch"


def _motor(tele, alerts):
    from app.soh import Result
    return {m.key: m for m in metrics.build(Result(), tele, alerts, 500, None)[0]}["motor"]


def test_motor_faults_reported_without_stator_temperatures():
    assert _motor({"Hvil": [(0, "HvilStatusFault")]}, []).status == "alert"
    assert _motor({}, [{"name": "DI_a123", "ts": None}]).value == "Drive unit alerts present"
    assert _motor({}, []).status == "na"


def test_interlock_fault_is_not_downgraded_by_drive_unit_alerts():
    m = _motor({"Hvil": [(0, "HvilStatusFault")], "DiStatorTempR": [(0, 40.0)]}, [{"name": "DIR_a001", "ts": None}])
    assert (m.value, m.status) == ("Interlock fault", "alert")


def test_short_charge_is_not_reported_as_no_charging():
    from app.soh import Sample, compute
    s = [Sample(ts=i * 900, battery_level=60 + i, usable_battery_level=60 + i, battery_range_mi=180 + 3 * i,
                charge_energy_added=i * 0.7, charging_state="Charging") for i in range(3)]
    res = compute(s, ref_range_km=480)
    charging = {m.key: m for m in metrics.build(res, {}, [], 480, None)[0]}["charging"]
    assert res.capacity_kwh is None and charging.value == "Charging observed"


def _by_key(tele, alerts=(), res=None, window_end=None):
    from app.soh import Result
    return {m.key: m for m in metrics.build(res or Result(), tele, list(alerts), 500, None, window_end=window_end)[0]}


def test_charge_limit_is_weighted_by_how_long_it_was_set():
    # 80 % for 23 hours, then 100 % for the last hour: about 81 %, not the 90 % a plain mean gives.
    m = _by_key({"ChargeLimitSoc": [(0, 80.0), (23 * 3600, 100.0)]}, window_end=24 * 3600)["charge_limit"]
    assert (m.value, m.status) == ("81 %", "ok")


def test_charge_limit_single_reading_and_no_window_end():
    assert _by_key({"ChargeLimitSoc": [(100, 95.0)]})["charge_limit"].value == "95 %"
    assert _by_key({"ChargeLimitSoc": [(0, 80.0), (10, 90.0)]})["charge_limit"].value == "80 %"


def test_bms_alert_is_shown_when_soh_cannot_be_estimated():
    m = _by_key({}, alerts=[{"name": "BMS_a066", "ts": None}])["status"]
    assert (m.value, m.status) == ("BMS alerts present", "watch")
    assert _by_key({})["status"].status == "na"


def test_unknown_interlock_state_is_not_a_fault():
    assert _motor({"Hvil": [(0, "HvilStatusUnknown")]}, []).status == "na"
    m = _motor({"Hvil": [(0, "HvilStatusUnknown")], "DiStatorTempR": [(0, 40.0)]}, [])
    assert (m.value, m.status) == ("No fault indicated", "ok") and "Unknown" not in m.detail
    assert _motor({"Hvil": [(0, "HvilStatusOK")]}, []).status == "ok"
    assert _motor({"Hvil": [(0, "HvilStatusFault")]}, []).status == "alert"


def test_tri_motor_stator_temperatures_are_named():
    m = _motor({"DiStatorTempF": [(0, 41.0)], "DiStatorTempREL": [(0, 55.0)], "DiStatorTempRER": [(0, 57.0)]}, [])
    assert "front 41 °C, rear left 55 °C, rear right 57 °C" in m.detail


def test_telemetry_config_requests_every_motor_the_report_reads():
    import json, re
    fields = json.load(open(telemetry_fields_path()))["fields"]
    assert {f"DiStatorTemp{k}" for k in metrics.MOTORS} <= set(fields)


def telemetry_fields_path():
    import os
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "telemetry_fields.json")


def _summary(tele, res):
    return metrics.build(res, tele, [], 500, 75.0)[1]


def test_confidence_follows_the_bms_figure_when_it_is_shown():
    from app.soh import Result
    agreeing = Result(soh_pct=92.0, confidence="high")
    tele = {"NominalFullPackEnergyKwh": [(i, 69.0) for i in range(5)]}           # 92 % of 75 kWh
    assert _summary(tele, agreeing)["confidence"] == "high"
    tele = {"NominalFullPackEnergyKwh": [(i, 60.0) for i in range(5)]}           # 80 %, 12 points off polling
    assert _summary(tele, agreeing)["confidence"] == "low"
    assert _summary(tele, Result())["confidence"] == "medium"                   # BMS only, five readings
    assert _summary({"NominalFullPackEnergyKwh": [(0, 60.0)]}, Result())["confidence"] == "low"
    assert _summary({}, agreeing)["confidence"] == "high"                       # no BMS: polling confidence


def test_method_names_the_estimate_actually_used():
    from app.soh import Result
    charge_only = Result(soh_pct=88.0, soh_charge_pct=88.0, confidence="low")
    s = metrics.build(charge_only, {}, [], 500, 75.0)[1]
    assert s["soh_method"].startswith("energy added over a charging session")
    both = Result(soh_pct=90.0, soh_range_pct=90.0, soh_charge_pct=88.0, confidence="high")
    assert metrics.build(both, {}, [], 500, 75.0)[1]["soh_method"].startswith("rated range")
    assert metrics.build(Result(), {}, [], 500, 75.0)[1]["soh_method"] is None
