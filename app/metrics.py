"""Turn raw data into the report's metric table.

The first four metrics need only the vehicle_data polling. The rest need Fleet
Telemetry signals; without them the metric is reported as "not collected"
rather than guessed.

Status thresholds below are rules of thumb, NOT Tesla specifications. Tune them
against cars whose condition you know before relying on the colour coding.
"""
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass
from statistics import median

from .soh import KM_PER_MI, Result

SOH_WATCH, SOH_ALERT = 80.0, 70.0            # % of original capacity
SPREAD_WATCH, SPREAD_ALERT = 0.030, 0.060    # V between highest and lowest brick
TEMP_DELTA_WATCH = 8.0                       # degrees between hottest and coldest module
TEMP_MAX_WATCH = 50.0
FAST_CHARGE_WATCH = 50.0                     # % of lifetime energy from DC
CHARGE_LIMIT_WATCH = 90.0                    # average daily limit above this (NCA/NMC packs)
ISOLATION_DROP_WATCH = 0.5                   # min below 50 % of median = unstable isolation
MOTORS = {"F": "front", "R": "rear", "REL": "rear left", "RER": "rear right"}   # rear left/right: tri-motor Plaid
WEAK_BRICK_SHARE = 0.8                       # same brick lowest in >80 % of readings


@dataclass
class Metric:
    key: str
    label: str
    group: str
    value: str = "not collected"
    status: str = "na"        # ok | watch | alert | info | na
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _nums(tele: dict, field: str) -> list[float]:
    return [v for _, v in tele.get(field, []) if isinstance(v, (int, float))]


def _last(tele: dict, field: str):
    s = tele.get(field)
    return s[-1][1] if s else None


def _series(tele: dict, field: str) -> list[tuple[int, float]]:
    return [(ts, v) for ts, v in tele.get(field, []) if isinstance(v, (int, float))]


def _asof(series: list[tuple[int, float]], ts: int) -> float | None:
    """Last value at or before ts.

    Fleet Telemetry sends a field only when it changes and each field has its
    own interval, so two fields rarely share a timestamp. The last value sent
    is the current one until the next arrives.
    """
    i = bisect_right(series, (ts, float("inf")))
    return series[i - 1][1] if i else None


def _paired_ts(tele: dict, a: str, b: str) -> list[tuple[int, float, float]]:
    """(ts, a, b) at every moment either field reported, once both are known."""
    sa, sb = _series(tele, a), _series(tele, b)
    out = []
    for ts in sorted({t for t, _ in sa} | {t for t, _ in sb}):
        va, vb = _asof(sa, ts), _asof(sb, ts)
        if va is not None and vb is not None:
            out.append((ts, va, vb))
    return out


def _paired(tele: dict, a: str, b: str) -> list[tuple[float, float]]:
    return [(va, vb) for _, va, vb in _paired_ts(tele, a, b)]


def _time_weighted(series: list[tuple[int, float]], end: int | None) -> float:
    """Average of a value that holds from each reading until the next one.

    Fleet Telemetry sends a field when it changes, not at a steady rate, so a
    plain mean of the readings over-weights short-lived values. The last value
    holds until `end` (the end of the window, or now while it is running).
    """
    end = max(end if end is not None else series[-1][0], series[-1][0])
    total = weight = 0.0
    for (t, v), nxt in zip(series, [t for t, _ in series[1:]] + [end]):
        total += v * (nxt - t)
        weight += nxt - t
    return total / weight if weight else sum(v for _, v in series) / len(series)


DERIVE_MIN_SPAN_MI = 60        # rated-range span the readings must cover (about 20 % of a pack)
DERIVE_MIN_READINGS = 5
DERIVE_MAX_GAP_S = 900         # longest gap between two range readings to interpolate across


def _interpolate(series: list[tuple[int, float]], ts: int, max_gap: int) -> float | None:
    """Value at ts, read off the straight line between the readings either side.

    Pairing by last known value is fine for slow signals, but while charging
    the range moves several miles between readings, and a stale range against
    a fresh energy reading biases the slope.
    """
    i = bisect_right(series, (ts, float("inf")))
    if i and series[i - 1][0] == ts:
        return series[i - 1][1]
    if i == 0 or i == len(series):
        return None
    (t0, v0), (t1, v1) = series[i - 1], series[i]
    if t1 - t0 > max_gap:
        return None
    return v0 + (v1 - v0) * (ts - t0) / (t1 - t0)


def derive_capacity(tele: dict, ref_range_km: float) -> dict | None:
    """Usable capacity when new, worked out from the range when new and the car's own energy-to-range factor.

    The car turns energy into rated range with a fixed factor per variant:
        RatedRange = (EnergyRemaining - buffer) / factor
    Over readings at different charge levels, the slope of EnergyRemaining
    against RatedRange is that factor (kWh per mile) and the intercept is the
    reserve buffer, so the buffer does not distort the result. Usable capacity
    when new is then factor x range when new. Needs Fleet Telemetry and a
    stretch of charging or driving; returns None otherwise.

    RatedRange is taken to be in miles, like every other range in Tesla's API.
    """
    fit = _range_fit(tele)
    if not fit:
        return None
    slope, buffer, n = fit
    kwh = slope * ref_range_km / KM_PER_MI
    if not 10 <= kwh <= 250:                               # implausible: units or data are not what we assume
        return None
    return {"kwh": round(kwh, 1), "kwh_per_mile": round(slope, 4), "buffer_kwh": round(buffer, 1), "readings": n}


def _range_fit(tele: dict) -> tuple[float, float, int] | None:
    """(kWh per rated mile, reserve buffer in kWh, readings) from EnergyRemaining against RatedRange."""
    rated = _series(tele, "RatedRange")
    pts = []
    for ts, e in _series(tele, "EnergyRemaining"):
        rng = _interpolate(rated, ts, DERIVE_MAX_GAP_S)
        if rng is not None and rng > 0:
            pts.append((rng, e))
    if len(pts) < DERIVE_MIN_READINGS or max(r for r, _ in pts) - min(r for r, _ in pts) < DERIVE_MIN_SPAN_MI:
        return None
    n = len(pts)
    mr, me = sum(r for r, _ in pts) / n, sum(e for _, e in pts) / n
    slope = sum((r - mr) * (e - me) for r, e in pts) / sum((r - mr) ** 2 for r, _ in pts)
    buffer = me - slope * mr
    if not 0 <= buffer <= 10:                              # implausible: units or data are not what we assume
        return None
    return slope, buffer, n


BRICK_MAX_GAP_S = 900          # longest gap between two readings of a brick voltage to interpolate across


def _brick_pairs(tele: dict) -> list[tuple[int, float, float]]:
    """(ts, highest brick V, lowest brick V) at every moment either was reported.

    The two voltages arrive in separate records, seconds to minutes apart, and
    under load the pack moves tens of millivolts in that time. Each is
    therefore read off the line between its own readings rather than held at
    its last value. Where the voltage stepped between readings (charging or
    driving starting) even that leaves the highest below the lowest; such
    moments are not simultaneous readings and are left out.
    """
    hi_s, lo_s = _series(tele, "BrickVoltageMax"), _series(tele, "BrickVoltageMin")
    out = []
    for ts in sorted({t for t, _ in hi_s} | {t for t, _ in lo_s}):
        hi, lo = _interpolate(hi_s, ts, BRICK_MAX_GAP_S), _interpolate(lo_s, ts, BRICK_MAX_GAP_S)
        if hi is not None and lo is not None and hi >= lo:
            out.append((ts, hi, lo))
    return out


def _bms_confidence(bms_soh: float, readings: int, res: Result) -> str:
    """Confidence in a BMS-derived SoH: how well the polling estimate agrees, else how often the BMS reported."""
    if res.soh_pct is not None:
        gap = abs(bms_soh - res.soh_pct)
        return "high" if gap <= 4 else "medium" if gap <= 8 else "low"
    return "medium" if readings >= 3 else "low"


def build(res: Result, tele: dict, alerts: list[dict], ref_range_km: float,
          ref_capacity_kwh: float | None, window_end: int | None = None,
          derived: dict | None = None) -> tuple[list[Metric], dict]:
    """Metric table and summary.

    `ref_capacity_kwh` is the usable capacity when new the user entered;
    `derived` is the one derive_capacity() worked out, used only when nothing
    was entered. The BMS method is never scored against a derived capacity:
    that capacity comes from the same factor as the range, so the comparison
    would only repeat the range method.

    The BMS nominal full pack energy includes the reserve buffer below 0 %,
    which usable capacity does not, so the buffer is taken off before the two
    are compared. Until the window allows the buffer to be measured, the
    polling estimate is the headline figure instead.
    """
    G1, G2 = "Battery performance & condition", "Advanced battery intelligence"
    m: list[Metric] = []
    have_tele = bool(tele)

    # ---- From polling alone --------------------------------------------
    nominal = _nums(tele, "NominalFullPackEnergyKwh")
    nominal_kwh = round(median(nominal), 1) if nominal else None
    # soh.compute prefers the range method and falls back to the charge session; name whichever it used.
    method = ("rated range at 100 % vs. range when new" if res.soh_range_pct is not None
              else "energy added over a charging session vs. capacity when new")
    soh, confidence = res.soh_pct, res.confidence
    fit = _range_fit(tele)
    buffer_kwh = round(fit[1], 1) if fit else None
    usable_kwh = round(nominal_kwh - buffer_kwh, 1) if nominal_kwh and buffer_kwh is not None else None
    # Without a measured buffer the BMS figure reads a few points high, so it only stands in when
    # polling gave no estimate at all (and is then labelled as such).
    bms_method = bool(nominal_kwh and ref_capacity_kwh and (usable_kwh or res.soh_pct is None))
    if bms_method and usable_kwh:
        soh = round(usable_kwh / ref_capacity_kwh * 100, 1)
        method = "BMS nominal full pack energy less the reserve buffer vs. usable capacity when new"
    elif bms_method:
        soh, method = round(nominal_kwh / ref_capacity_kwh * 100, 1), "BMS nominal full pack energy vs. capacity when new"
    if bms_method:
        confidence = _bms_confidence(soh, len(nominal), res)
    x = Metric("soh", "State of Health (SoH)", G1)
    if soh is not None:
        x.value = f"{soh:.1f} %"
        x.status = "ok" if soh >= SOH_WATCH else "watch" if soh >= SOH_ALERT else "alert"
        parts = [f"Method: {method}."]
        if bms_method and not usable_kwh:
            parts.append("The BMS figure includes the reserve buffer, which could not be measured in this window, "
                         "so this can read a few points high.")
        if res.soh_range_pct is not None:
            parts.append(f"Range method {res.soh_range_pct} % ({res.soh_range_low}–{res.soh_range_high}).")
        if res.soh_charge_pct is not None:
            basis = " against the derived capacity when new" if derived and not ref_capacity_kwh else ""
            parts.append(f"Charge-session method {res.soh_charge_pct} %{basis}.")
        x.detail = " ".join(parts)
    m.append(x)

    x = Metric("capacity", "Battery Capacity", G1)
    if nominal_kwh:
        # Shown next to the usable capacity when new, so usable here too whenever the buffer is known.
        x.value, x.status = f"{usable_kwh or nominal_kwh} kWh", "info"
        x.detail = (f"Usable: nominal full pack energy reported by the BMS ({nominal_kwh} kWh) "
                    f"less the reserve buffer of about {buffer_kwh} kWh." if usable_kwh else
                    "Nominal full pack energy reported by the BMS, including the reserve buffer.")
    elif res.capacity_kwh:
        x.value, x.status = f"{res.capacity_kwh} kWh", "info"
        x.detail = (f"Measured over a charge from {res.session_soc_from:.0f} % to {res.session_soc_to:.0f} % "
                    f"({res.session_energy_kwh} kWh added); plausible band {res.capacity_kwh_low}–{res.capacity_kwh_high} kWh.")
    else:
        x.detail = "Needs a charging session of 20+ points in the window, or Fleet Telemetry."
    if ref_capacity_kwh and x.status == "info":
        x.detail += f" When new: {ref_capacity_kwh} kWh usable."
    elif derived and x.status == "info":
        x.detail += f" When new: about {derived['kwh']} kWh usable (derived)."
    m.append(x)

    x = Metric("range", "Estimated Range", G1)
    if res.full_range_km:
        x.value, x.status = f"{res.full_range_km:.0f} km", "info"
        x.detail = f"Rated range extrapolated to 100 % charge. When new: {ref_range_km:.0f} km."
    m.append(x)

    bms_alerts = [a for a in alerts if str(a.get("name", "")).upper().startswith("BMS")]
    x = Metric("status", "Battery Status", G1)
    if soh is not None:
        if soh < SOH_ALERT:
            x.value, x.status = "Poor", "alert"
        elif soh < SOH_WATCH or bms_alerts:
            x.value, x.status = "Fair", "watch"
        else:
            x.value, x.status = "Good", "ok"
        x.detail = f"Confidence in the estimate: {confidence}."
        if bms_alerts:
            x.detail += f" {len(bms_alerts)} recent BMS alert(s)."
    elif bms_alerts:                       # a known battery fault is worth showing even without an estimate
        x.value, x.status = "BMS alerts present", "watch"
        x.detail = f"{len(bms_alerts)} recent BMS alert(s); state of health could not be estimated yet."
    m.append(x)

    # ---- Needs Fleet Telemetry -----------------------------------------
    x = Metric("fast_charge", "Fast Charge Percentage", G2)
    dc, tot = _last(tele, "LifetimeDcChargeEnergyKwh"), _last(tele, "LifetimeEnergyChargedKwh")
    if isinstance(dc, (int, float)) and isinstance(tot, (int, float)) and tot > 0:
        pct = dc / tot * 100
        x.value, x.status = f"{pct:.0f} %", "watch" if pct > FAST_CHARGE_WATCH else "ok"
        x.detail = f"{dc:.0f} kWh of {tot:.0f} kWh lifetime charging energy came from DC fast charging."
    m.append(x)

    x = Metric("charge_limit", "Average Charge Limit", G2)
    lim = _series(tele, "ChargeLimitSoc")
    if lim:
        avg = _time_weighted(lim, window_end)
        x.value, x.status = f"{avg:.0f} %", "watch" if avg > CHARGE_LIMIT_WATCH else "ok"
        x.detail = ("Time-weighted average of the limit set during the observation window only; "
                    "the car does not expose its history.")
    m.append(x)

    x = Metric("temperature", "Battery Temperature", G2)
    tp = _paired(tele, "ModuleTempMax", "ModuleTempMin")
    if tp:
        tmax, tmin = max(a for a, _ in tp), min(b for _, b in tp)
        delta = max(a - b for a, b in tp)
        x.value = f"{tmin:.0f}–{tmax:.0f} °C"
        x.status = "watch" if delta > TEMP_DELTA_WATCH or tmax > TEMP_MAX_WATCH else "ok"
        x.detail = f"Largest difference between hottest and coldest module at one moment: {delta:.1f} °C."
    m.append(x)

    iso = _nums(tele, "IsolationResistance")
    x = Metric("moisture", "Moisture Detection", G2)
    if iso:
        lo, med = min(iso), median(iso)
        unstable = med > 0 and lo < med * ISOLATION_DROP_WATCH
        x.value, x.status = ("Isolation unstable" if unstable else "No indication"), ("watch" if unstable else "ok")
        x.detail = (f"Indirect: based on high-voltage isolation resistance (min {lo:.0f}, median {med:.0f}, unit as reported). "
                    "A falling or unstable value can mean moisture ingress; it is not a moisture sensor.")
    m.append(x)

    spreads = [hi - lo for _, hi, lo in _brick_pairs(tele)]
    x = Metric("cell_spread", "Cell Voltage Spread", G2)
    if spreads:
        x.value = f"{median(spreads) * 1000:.0f} mV"
        x.status = "alert" if median(spreads) > SPREAD_ALERT else "watch" if median(spreads) > SPREAD_WATCH else "ok"
        # No single worst reading: the two voltages are never sampled at the same instant, so an
        # extreme gap says more about a load change between the readings than about the bricks.
        x.detail = f"Median gap between highest and lowest brick over {len(spreads)} readings."
    m.append(x)

    x = Metric("cell_balance", "Cell Balance", G2)
    sp = _paired(tele, "Soc", "BrickSocMinPercent")
    if spreads:
        x.value = {"ok": "Balanced", "watch": "Slight imbalance", "alert": "Imbalanced"}[m[-1].status]
        x.status = m[-1].status
        x.detail = "Judged from the brick voltage spread."
        gap = median(a - b for a, b in sp) if sp else None
        # A lowest brick above the pack figure means the car reports the two on different scales.
        if gap is not None and gap >= 0:
            x.detail += f" Weakest brick sits {gap:.1f} points below pack state of charge."
    m.append(x)
    m[-2], m[-1] = m[-1], m[-2]  # Cell Balance before Cell Voltage Spread

    x = Metric("consumption", "Energy Consumption", G2)
    used, odo = _last(tele, "LifetimeEnergyUsed"), _last(tele, "Odometer")
    if isinstance(used, (int, float)) and isinstance(odo, (int, float)) and odo > 0:
        x.value, x.status = f"{used * 1000 / (odo * KM_PER_MI):.0f} Wh/km", "info"
        x.detail = "Lifetime average: total energy discharged from the pack divided by odometer (includes climate and standby use)."
    m.append(x)

    x = Metric("charging", "Charging", G2)
    ac_s, dcp = _series(tele, "ACChargingPower"), _nums(tele, "DCChargingPower")
    peak_ac, peak_dc = max((v for _, v in ac_s), default=0), max(dcp, default=0)
    if peak_ac > 0 or peak_dc > 0:
        kind = "DC" if peak_dc > peak_ac else "AC"
        x.value, x.status = f"{kind}, peak {max(peak_ac, peak_dc):.0f} kW", "info"
        x.detail = "Observed in the window."
        # The phases in use when the peak was drawn; a later session elsewhere may differ.
        ph = _asof(_series(tele, "ChargerPhases"), next(ts for ts, v in ac_s if v == peak_ac)) if kind == "AC" else None
        if ph is not None:
            x.detail += f" Charger phases reported at the peak: {ph:.0f}" + (
                " (cars are known to report 2 on a three-phase supply)." if ph == 2 else ".")
    elif res.session_energy_kwh:
        x.value, x.status = f"{res.session_energy_kwh} kWh added", "info"
        x.detail = f"One session from {res.session_soc_from:.0f} % to {res.session_soc_to:.0f} %."
    elif res.charging_seen:
        x.value, x.status = "Charging observed", "info"
        x.detail = "The car was charging during the window, but the session was too short to measure."
    elif have_tele or res.samples_online:
        x.value, x.detail = "No charging observed", "The car was not charged during the window."
    m.append(x)

    x = Metric("motor", "Motor Integrity", G2)
    stator = {s: _nums(tele, f"DiStatorTemp{s}") for s in ("F", "R", "REL", "RER")}
    stator = {k: v for k, v in stator.items() if v}
    hv = _last(tele, "Hvil")
    # HvilStatusUnknown means the car could not tell; only OK and Fault say anything.
    hv = hv if isinstance(hv, str) and hv.lower() in ("hvilstatusok", "hvilstatusfault") else None
    di_alerts = [a for a in alerts if str(a.get("name", "")).upper().startswith(("DI_", "DIF_", "DIR_"))]
    if stator or hv or di_alerts:          # each indicator stands on its own; any one is enough to report
        x.value, x.status, parts = "No fault indicated", "ok", []
        if stator:
            parts.append("Peak stator temperature: " + ", ".join(f"{MOTORS[k]} {max(v):.0f} °C" for k, v in stator.items()) + ".")
        if di_alerts:
            x.value, x.status = "Drive unit alerts present", "watch"
            parts.append(f"{len(di_alerts)} drive unit alert(s) in the car's recent alerts.")
        if hv:
            parts.append(f"High-voltage interlock: {hv}.")
            if hv.lower() == "hvilstatusfault":
                x.value, x.status = "Interlock fault", "alert"
        x.detail = " ".join(parts + ["Indicators only; the API has no direct motor health value."])
    m.append(x)

    x = Metric("motor_leak", "Internal Motor Leakage", G2)
    driving, parked = _isolation_by_motion(tele)
    if driving and parked:
        ratio = median(driving) / median(parked) if median(parked) else 1
        bad = ratio < ISOLATION_DROP_WATCH
        x.value, x.status = ("Possible leakage" if bad else "No indication"), ("watch" if bad else "ok")
        x.detail = (f"Indirect: isolation resistance while driving is {ratio * 100:.0f} % of the parked value. "
                    "A large drop with the drive units energised points at the motor/inverter side.")
    elif _nums(tele, "IsolationResistance"):
        x.value, x.detail = "Needs a drive", "Isolation resistance must be seen both parked and driving within the window."
    m.append(x)

    x = Metric("cell_degradation", "Battery Cell Degradation", G2)
    lows = [int(v) for v in _nums(tele, "NumBrickVoltageMin")]
    if lows and spreads:
        brick, n = Counter(lows).most_common(1)[0]
        share = n / len(lows)
        weak = share >= WEAK_BRICK_SHARE and len(lows) >= 5
        severe = weak and median(spreads) > SPREAD_WATCH
        x.value = "Weak brick suspected" if severe else "One brick consistently lowest" if weak else "Even"
        x.status = "alert" if severe else "watch" if weak else "ok"
        x.detail = f"Brick {brick} had the lowest voltage in {share * 100:.0f} % of {len(lows)} readings."
    m.append(x)

    x = Metric("bms_faults", "BMS Fault Codes", G2)
    if alerts is not None and (alerts or res.samples_online):
        x.value = f"{len(bms_alerts)} BMS / {len(alerts)} total" if alerts else "None"
        x.status = "watch" if bms_alerts else "ok"
        x.detail = "; ".join(f"{a.get('name')} ({a.get('ts') or a.get('time') or '?'})" for a in bms_alerts[:8]) or \
            "From the car's recent alerts list."
    m.append(x)

    return m, {"soh_pct": soh, "soh_method": method if soh is not None else None, "confidence": confidence,
               "telemetry": have_tele,
               # True when Battery Capacity is the BMS figure with the reserve buffer still in it,
               # which is not comparable with the usable capacity when new.
               "capacity_includes_buffer": bool(nominal_kwh and not usable_kwh)}


def _isolation_by_motion(tele: dict) -> tuple[list[float], list[float]]:
    """Isolation resistance readings taken while driving and while parked, by the last known speed."""
    spd = _series(tele, "VehicleSpeed")
    at_speed = [(v, _asof(spd, ts)) for ts, v in _series(tele, "IsolationResistance")]
    return [v for v, s in at_speed if s is not None and s > 0], [v for v, s in at_speed if s == 0]


def advice(res: Result, tele: dict) -> list[str]:
    """What the owner can still do while the window is open to get a fuller report.

    Only things the data so far lacks are listed, so the list shrinks as the
    car is used and is empty once nothing more can be gained.
    """
    out = []
    if not res.samples_online:
        out.append("The car has not been awake yet. It is only read while awake and is never woken by this tool; "
                   "opening the Tesla app, driving or charging wakes it.")
    if res.capacity_kwh is None:
        out.append("Charge by at least 20 points in one go, ideally to above 80 %: that measures the capacity and makes "
                   "a high-confidence result possible." + (
                       " The charging seen so far covers less than that; keep it plugged in, because separate sessions are not added together."
                       if res.charging_seen else ""))
    # Without Fleet Telemetry nothing is read while driving, so a drive adds nothing.
    driving, parked = _isolation_by_motion(tele)
    if tele and not any(v > 0 for v in _nums(tele, "VehicleSpeed")):
        out.append("Take a drive: the motor leakage check and the split of energy use between driving and standing need one.")
    elif parked and not driving:
        # Driven, but too briefly for an isolation reading to fall inside the drive (they come minutes apart).
        out.append("Take a longer drive, ten minutes or more: the motor leakage check needs a reading while the car is moving.")
    return out


def energy(tele: dict) -> dict:
    """Energy used/recovered inside the window and lifetime charging split. Empty dict without telemetry.

    The car reports lifetime counters only, so window figures are differences
    between the first and last reading. Use is attributed to driving when the
    car was moving at the start of an interval or at any point during it,
    otherwise to standing.
    """
    out: dict = {}
    used = [(ts, v) for ts, v in tele.get("LifetimeEnergyUsed", []) if isinstance(v, (int, float))]
    if len(used) >= 2:
        spd = _series(tele, "VehicleSpeed")
        driving = standing = 0.0
        for (t0, v0), (t1, v1) in zip(used, used[1:]):
            d = max(v1 - v0, 0.0)
            during = spd[bisect_right(spd, (t0, float("inf"))):bisect_right(spd, (t1, float("inf")))]
            if (_asof(spd, t0) or 0) > 0 or any(v > 0 for _, v in during):
                driving += d
            else:
                standing += d
        out.update(used_kwh=round(driving + standing, 1), driving_kwh=round(driving, 1),
                   standing_kwh=round(standing, 1), days=round((used[-1][0] - used[0][0]) / 86400, 1))
    regen = _nums(tele, "LifetimeEnergyGainedRegen")
    if len(regen) >= 2:
        out["regen_kwh"] = round(max(regen[-1] - regen[0], 0.0), 1)
    dc, tot = _last(tele, "LifetimeDcChargeEnergyKwh"), _last(tele, "LifetimeEnergyChargedKwh")
    if isinstance(dc, (int, float)) and isinstance(tot, (int, float)) and tot > 0:
        out.update(lifetime_charged_kwh=round(tot, 1), lifetime_dc_kwh=round(dc, 1),
                   lifetime_ac_kwh=round(max(tot - dc, 0.0), 1))
    return out


def brick_series(tele: dict) -> list[list[float]]:
    """[ts, highest brick V, lowest brick V] for the voltage spread chart."""
    return [[ts, round(hi, 3), round(lo, 3)] for ts, hi, lo in _brick_pairs(tele)]
