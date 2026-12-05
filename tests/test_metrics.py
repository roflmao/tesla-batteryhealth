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
    # Each field is read off the line between its own readings; nothing is known outside them.
    assert metrics.brick_series(tele) == [[10, 4.002, 3.98], [300, 4.05, 3.995]]


# Readings from a real car as charging started: the two fields arrive seconds apart while the voltage steps.
STEP = {"BrickVoltageMax": [(3136, 3.854), (3435, 3.772), (3735, 3.844)],
        "BrickVoltageMin": [(3133, 3.850), (3433, 3.826), (3733, 3.840)]}


def test_brick_chart_has_no_highest_below_lowest():
    rows = metrics.brick_series(STEP)
    assert rows and all(hi >= lo for _, hi, lo in rows)


def test_cell_spread_reports_no_single_worst_reading():
    m = _by_key(STEP)["cell_spread"]
    assert m.value == "4 mV" and "worst" not in m.detail


def test_weakest_brick_gap_is_left_out_when_the_scales_disagree():
    volts = {"BrickVoltageMax": [(0, 4.0), (300, 4.0)], "BrickVoltageMin": [(0, 3.996), (300, 3.996)]}
    above = _by_key({**volts, "Soc": [(0, 60.0)], "BrickSocMinPercent": [(0, 64.0)]})["cell_balance"]
    assert above.value == "Balanced" and "below" not in above.detail and "-4" not in above.detail
    below = _by_key({**volts, "Soc": [(0, 60.0)], "BrickSocMinPercent": [(0, 58.0)]})["cell_balance"]
    assert "2.0 points below" in below.detail


def test_charger_phases_are_those_reported_at_the_peak():
    # 11 kW on three phases, then a slower session elsewhere: the phase count must not come from the second.
    tele = {"ACChargingPower": [(100, 11.0), (5000, 3.6)], "ChargerPhases": [(90, 3.0), (4990, 2.0)]}
    assert "at the peak: 3" in _by_key(tele)["charging"].detail
    tele = {"ACChargingPower": [(100, 11.0)], "ChargerPhases": [(500, 3.0)]}        # not known at the peak
    assert "phases" not in _by_key(tele)["charging"].detail


def _pack(nominal=81.3, factor=0.2229, buffer=4.3):
    """Telemetry from a car whose range follows RatedRange = (EnergyRemaining - buffer) / factor."""
    miles = [150 + 10 * i for i in range(12)]
    return {"NominalFullPackEnergyKwh": [(i * 300, nominal) for i in range(5)],
            "RatedRange": [(i * 300, float(mi)) for i, mi in enumerate(miles)],
            "EnergyRemaining": [(i * 300, buffer + factor * mi) for i, mi in enumerate(miles)]}


def test_capacity_is_compared_with_new_on_the_usable_basis():
    from app.soh import Result
    tele = _pack()
    derived = metrics.derive_capacity(tele, 561)                # 77.7 kWh usable when new
    cap = {m.key: m for m in metrics.build(Result(), tele, [], 561, None, derived=derived)[0]}["capacity"]
    assert cap.value == "77.0 kWh"                              # usable, like the figure when new beside it
    assert "81.3 kWh" in cap.detail and "less the reserve buffer of about 4.3 kWh" in cap.detail
    assert "When new: about 77.7 kWh usable" in cap.detail


def test_capacity_without_a_measured_buffer_is_the_bms_figure():
    from app.soh import Result
    tele = {"NominalFullPackEnergyKwh": [(i, 69.0) for i in range(5)]}
    cap = {m.key: m for m in metrics.build(Result(), tele, [], 500, 75.0)[0]}["capacity"]
    assert cap.value == "69.0 kWh" and "including the reserve buffer" in cap.detail


def test_simulated_car_counts_the_buffer_in_its_nominal_pack_energy():
    # As a real car does: nominal full pack energy = usable capacity + the reserve below 0 %.
    from app import mock
    t = mock.MockClient().telemetry(mock.VIN)
    assert t["NominalFullPackEnergyKwh"] == __import__("pytest").approx(mock.TRUE_CAPACITY_KWH + mock.BUFFER_KWH, abs=0.2)


def test_bms_soh_leaves_the_reserve_buffer_out_when_it_is_known():
    from app.soh import Result
    mets, summary = metrics.build(Result(), _pack(), [], 561, 77.7)
    assert summary["soh_pct"] == 99.1                           # (81.3 - 4.3) / 77.7, not 81.3 / 77.7 = 104.6
    assert "less the reserve buffer" in summary["soh_method"]


def test_bms_soh_says_so_when_the_buffer_could_not_be_measured():
    from app.soh import Result
    tele = {"NominalFullPackEnergyKwh": [(i, 69.0) for i in range(5)]}
    mets, summary = metrics.build(Result(), tele, [], 500, 75.0)
    assert summary["soh_pct"] == 92.0
    assert "reserve buffer" in {m.key: m for m in mets}["soh"].detail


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
    assert _summary(_pack(nominal=72.0, buffer=3.0), agreeing)["confidence"] == "high"      # 69 usable: 92 % of 75 kWh
    assert _summary(_pack(nominal=63.0, buffer=3.0), agreeing)["confidence"] == "low"       # 80 %, 12 points off polling
    tele = {"NominalFullPackEnergyKwh": [(i, 60.0) for i in range(5)]}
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


def test_uncorrected_bms_figure_does_not_replace_a_polling_estimate():
    # Early in a window the buffer is not measurable yet; the BMS figure would read about four points high.
    from app.soh import Result
    tele = {"NominalFullPackEnergyKwh": [(i, 71.5) for i in range(5)]}
    polled = Result(soh_pct=91.2, soh_range_pct=91.2, soh_range_low=90.3, soh_range_high=92.0, confidence="medium")
    mets, summary = metrics.build(polled, tele, [], 507, 75.0)
    assert summary["soh_pct"] == 91.2 and summary["soh_method"].startswith("rated range")
    assert summary["confidence"] == "medium"
    assert "read a few points high" not in {m.key: m for m in mets}["soh"].detail


def test_summary_says_whether_the_capacity_figure_includes_the_buffer():
    from app.soh import Result
    nominal_only = {"NominalFullPackEnergyKwh": [(i, 71.5) for i in range(5)]}
    assert metrics.build(Result(), nominal_only, [], 507, 75.0)[1]["capacity_includes_buffer"] is True
    assert metrics.build(Result(), _pack(), [], 561, 77.7)[1]["capacity_includes_buffer"] is False
    assert metrics.build(Result(), {}, [], 507, 75.0)[1]["capacity_includes_buffer"] is False


def _advice(tele=None, **res):
    from app.soh import Result
    return " ".join(metrics.advice(Result(**{"samples_online": 5, **res}), tele or {}))


def test_advice_asks_for_a_charge_until_one_was_measured():
    assert "at least 20 points" in _advice()
    assert "keep it plugged in" in _advice(charging_seen=True)   # sessions are not added together
    assert "20 points" not in _advice(capacity_kwh=68.0)


def test_advice_asks_for_a_drive_only_with_telemetry():
    parked = {"VehicleSpeed": [(0, 0.0)], "IsolationResistance": [(0, 4000.0)]}
    assert "drive" in _advice(parked, capacity_kwh=68.0)
    driven = {"VehicleSpeed": [(0, 0.0), (60, 50.0)], "IsolationResistance": [(0, 4000.0), (90, 3900.0)]}
    assert _advice(driven, capacity_kwh=68.0) == ""
    assert "drive" not in _advice()                              # polling alone gains nothing from a drive


def test_advice_says_when_the_car_has_not_been_awake():
    assert "not been awake" in _advice(samples_online=0)


def test_drive_advice_stays_until_the_leakage_check_has_a_reading_while_moving():
    # A two-minute drive between two isolation readings five minutes apart: the check still says "Needs a drive".
    from app.soh import Result
    tele = {"VehicleSpeed": [(0, 0.0), (30, 50.0), (120, 0.0)], "IsolationResistance": [(0, 4000.0), (300, 4000.0)]}
    leak = {m.key: m for m in metrics.build(Result(), tele, [], 500, None)[0]}["motor_leak"]
    assert leak.value == "Needs a drive"
    assert "longer drive" in _advice(tele, capacity_kwh=68.0)
    # A car that sends no isolation resistance at all is not asked to keep driving.
    assert _advice({"VehicleSpeed": [(0, 0.0), (30, 50.0)]}, capacity_kwh=68.0) == ""
