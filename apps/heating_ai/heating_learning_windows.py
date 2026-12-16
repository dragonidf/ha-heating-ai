"""Private evidence and bounded policy for the single scheduled learner."""
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from threading import Lock

from heating_environment import daylight, forecast_step, weather_factor
from heating_model import BOUNDS, comfort_at, number, outdoor_at, transitions, modulation_power, certified_upper_power, forecast_upper_power

SCHEMA = 1
# The byte limit is deliberately below the storage ceiling to bound decoding RSS.
MAX_BYTES = 512 * 1024
RETENTION = 60 * 86400
MAX_WEATHER_AGE = 3 * 3600
SOLAR_COMMISSIONING_COEFFICIENT = .283
REPORT_ALIGNMENT_SECONDS = 300
IDENTITY = ("epoch", "source", "thermal_model_version", "equipment_version", "boiler_power_mode")
BASE_FIT_FIELDS = ("floor_air", "room_loss")
FIT_FIELDS = BASE_FIT_FIELDS + ("floor_decay", "heat_gain")
DRIFT_LIMITS = ((7, .05), (30, .12))
_JOB_LOCK = Lock()


def report_time(row):
    """Only source-qualified reports qualify; HA republish times alone do not."""
    stamp, at = number(row.get("ts")), number(row.get("room_reported_at"))
    if (row.get("report_verified") is True and row.get("room_valid") is True
            and row.get("source") == "Вітальня" and stamp is not None and at is not None
            and 0 <= stamp-at <= 300 and number(row.get("room")) is not None):
        return at
    return None


def proven_outage_row(row):
    """Thermal-only zero input; never a KWS measurement."""
    power=number(row.get("power"))
    return (row.get("zero_heat_provenance")=="verified_mains_isolation"
            and row.get("grid")=="off" and row.get("thermal_inputs_ok") is True
            and row.get("power_quality")!="contradictory"
            and (row.get("power") is None or power is not None and 0<=power<=.05))


def fit_interval_evidence(duration, measured_seconds, kw_seconds):
    """Fit-only estimate; missing energy remains bounded and is not metered."""
    duration, measured_seconds, kw_seconds = map(number, (duration, measured_seconds, kw_seconds))
    if (duration is None or measured_seconds is None or kw_seconds is None
            or not 240 <= duration <= 600 or not 0 < measured_seconds <= duration+1
            or measured_seconds < .85*duration or duration-measured_seconds > 45
            or not 0 <= kw_seconds <= 10.5*measured_seconds):
        return None
    return dict(kw=kw_seconds/measured_seconds, missing_seconds=max(0.,duration-measured_seconds),
                duration=duration, provenance="kws_fit_only")


def fit_evidence(row):
    evidence=row.get("fit_interval")
    if not isinstance(evidence,dict) or evidence.get("provenance")!="kws_fit_only":
        return None
    duration=number(evidence.get("duration"))
    missing=number(evidence.get("missing_seconds"))
    kw=number(evidence.get("kw"))
    if (duration is None or missing is None or kw is None or missing<0
            or not 240<=duration<=600 or missing>min(45.,.15*duration) or not 0<=kw<=10.5
            or row.get("thermal_inputs_ok") is not True or row.get("grid")!="on"
            or row.get("voltage_qualified") is not True
            or row.get("power_estimated") or row.get("power_quality")=="contradictory"
            or (row.get("power_source"),row.get("power_quality"))!=("kws_phases","measured")):
        return None
    return evidence


FIT_SOFT_REASONS={"equipment_not_ready","unqualified_kws","unavailable_physical_input"}
# Command ownership is a property of plan execution, not of heat transfer.
# Only the physics fit may ignore these labels, with independent KWS evidence.
PHYSICAL_CONTROL_REASONS={"external_control","unplanned_heat","manual_extra_request",
                          "unknown_execution","control_mode_changed","temporary_fallback"}


def external_physics_row(row):
    reasons=set(row.get("shadow_reasons") or ())
    external=(row.get("execution")=="manual_or_native"
              or bool(reasons.intersection({"external_control","unplanned_heat","temporary_fallback"})))
    kw=number(row.get("interval_kw"))
    power=number(row.get("power"))
    return (external and row.get("manual_extra_active") is False
            and row.get("thermal_inputs_ok") is True and row.get("grid")=="on"
            and row.get("voltage_qualified") is True
            and (row.get("power_source"),row.get("power_quality"))==("kws_phases","measured")
            and not row.get("power_estimated") and power is not None and 0<=power<=10.5
            and (kw is not None and 0<=kw<=10.5 or fit_evidence(row) is not None))


def row_reasons(row, *, strict, physics=False):
    # Archived rows can carry reasons from the retired airflow inputs.
    reasons = set(row.get("shadow_reasons") or ()).difference(
        {"unknown_ventilation", "ventilation_changed", "circulation", "circulation_or_unknown"})
    power = number(row.get("power"))
    if power is None or not 0 <= power <= 10.5:
        reasons.add("missing_kws")
    if row.get("power_estimated") or str(row.get("power_source")).startswith("fallback"):
        reasons.add("estimated_power")
    if strict and (row.get("power_source"), row.get("power_quality")) != ("kws_phases", "measured"):
        reasons.add("unqualified_kws")
    if row.get("grid") != "on":
        reasons.add("unknown_grid" if row.get("grid") != "off" else "unqualified_outage")
    if row.get("voltage_qualified") is not True:
        reasons.add("unknown_or_unqualified_voltage")
    manual = (physics and row.get("manual_extra_active") is True
              and number(row.get("manual_measurement_id")) is not None
              and number(row.get("interval_kw")) is not None)
    if manual:
        reasons.discard("manual_extra_request")
    elif row.get("manual_extra_active") or row.get("execution") == "manual_or_native":
        reasons.add("manual_extra_request")
    if strict and not manual and (row.get("manual_extra_active") is not False
                   or row.get("execution") not in ("automatic", "idle")):
        reasons.add("unknown_execution")
    if strict and any(row.get(key) is None for key in IDENTITY):
        reasons.add("missing_identity")
    if strict and row.get("boiler_power_mode") == "unconfirmed":
        reasons.add("unconfirmed_equipment")
    if number(row.get("return")) is None or number(row.get("outside")) is None:
        reasons.add("missing_thermal_input")
    if row.get("room_source_disagreement") or row.get("room_sources_suspect"):
        reasons.add("room_conflict")
    if strict and row.get("room_valid") is not True:
        reasons.add("unavailable_primary")
    fire = number(row.get("fire"))
    if row.get("fire_valid") is not True or fire is None:
        reasons.add("unknown_fireplace")
    elif row.get("fire_active") or fire > (0.2 if strict else 2):
        reasons.add("fireplace")
    if (number(row.get("external_gain")) or 0.) > .1 or abs(number(row.get("residual_gain")) or 0.) > .1:
        reasons.add("unexplained_gain")
    issue, stamp = number(row.get("weather_issue_at")), number(row.get("ts"))
    if issue is None or stamp is None:
        reasons.add("missing_weather_issue")
    elif issue > stamp:
        reasons.add("forecast_leakage")
    elif stamp-issue > MAX_WEATHER_AGE:
        reasons.add("stale_weather")
    if strict and number(row.get("solar_factor")) is None:
        reasons.add("missing_solar_context")
    if row.get("interpolated") or row.get("duplicate"):
        reasons.add("interpolation_or_duplicate")
    if physics and row.get("astronomical_night") is True:
        reasons.difference_update(("missing_weather_issue", "stale_weather", "missing_solar_context"))
    if physics and fit_evidence(row):
        reasons.difference_update(FIT_SOFT_REASONS)
    if physics and external_physics_row(row):
        reasons.difference_update(PHYSICAL_CONTROL_REASONS)
    # A mode transition cannot invalidate a fully measured physical interval.
    # Explicit additional-energy session boundaries stay checked in _continuous.
    if (physics and row.get("manual_extra_active") is False
            and row.get("thermal_inputs_ok") is True
            and row.get("power_source")=="kws_phases" and row.get("power_quality")=="measured"
            and not row.get("power_estimated") and row.get("voltage_qualified") is True
            and row.get("grid")=="on" and (kw:=number(row.get("interval_kw"))) is not None
            and 0<=kw<=10.5):
        reasons.discard("control_mode_changed")
    if physics and proven_outage_row(row):
        reasons.difference_update(("missing_kws","estimated_power","unqualified_kws",
            "unqualified_outage","unknown_or_unqualified_voltage","equipment_not_ready",
            "temporary_fallback","unavailable_physical_input","external_control","control_mode_changed"))
    return reasons


def audit_transitions(samples, *, include_pairs=True):
    """Exact unchanged legacy selection with independent multi-label diagnostics."""
    legacy = transitions(samples)
    selected = {(a["ts"], b["ts"]) for a, b, _ in legacy}
    counts, pairs = Counter(), []
    unique = {at for row in samples if (at := report_time(row)) is not None}
    legacy_minutes = 0.
    for a, b in zip(samples, samples[1:]):
        start, end = number(a.get("ts")), number(b.get("ts"))
        eligible = (start, end) in selected
        if eligible:
            legacy_minutes += (end-start)/60
        reasons = row_reasons(a, strict=False) | row_reasons(b, strict=False)
        if start is None or end is None or not 180 <= end-start <= 420:
            reasons.add("legacy_interval")
        if start is not None and end is not None and end-start > 600:
            reasons.add("telemetry_gap")
        if not (a.get("quality") and b.get("quality")):
            reasons.add("legacy_quality")
        if (a.get("environment_version") and (number(a.get("daylight_weight")) or 0.)>.1
                and (number(a.get("power")) or 0.)<1.5):
            reasons.add("legacy_daylight_idle")
        if any(r.get("environment_version",0)>=6 and not r.get("astronomy_valid") for r in (a,b)):
            reasons.add("missing_astronomy")
        if start is not None and start < datetime.fromisoformat("2026-10-07T00:00:00+03:00").timestamp():
            reasons.add("before_probe_installation")
        ra, rb = number(a.get("room_reported_at")), number(b.get("room_reported_at"))
        if ra is None or rb is None:
            reasons.add("room_report_missing")
        elif rb <= ra:
            reasons.add("room_report_repeated")
        if any(number(row.get("ts")) is not None and number(row.get("room_reported_at")) is not None
               and not 0 <= row["ts"]-row["room_reported_at"] <= 300 for row in (a, b)):
            reasons.add("room_report_stale")
        if any(row.get("room_source_status") not in ("agree",) for row in (a, b)):
            reasons.add("secondary_unconfirmed")
        if any(a.get(key) != b.get(key) for key in IDENTITY):
            reasons.add("identity_changed")
        for key, threshold in (("room", .6), ("return", 5.)):
            x, y = number(a.get(key)), number(b.get(key))
            if x is not None and y is not None and abs(x-y) > threshold:
                reasons.add(key+"_jump")
        if (number(a.get("energy")) is not None and number(b.get("energy")) is not None
                and b["energy"] < a["energy"]):
            reasons.add("counter_reset")
        if b.get("measurement_version") == 3 and number(b.get("interval_power")) is None:
            reasons.add("missing_interval_power")
        counts.update(reasons)
        if include_pairs:
            pairs.append(dict(start=start, end=end, eligible=eligible, reasons=sorted(reasons)))
    total = max(0, len(samples)-1)
    return dict(eligible_pairs=len(selected), eligible_samples=sum(bool(r.get("quality")) for r in samples),
                pairs=pairs, counts=dict(counts), percentages={k: round(v*100/max(1,total),2) for k,v in counts.items()},
                unique_primary_reports=len(unique), observed_independent_minutes=legacy_minutes,
                heat_minutes=sum(dt*60 for a,_,dt in legacy if a["power"]>=1.5),
                idle_minutes=sum(dt*60 for a,_,dt in legacy if a["power"]<=.05),
                independent_days=len({_local_day(a["ts"],None) for a,_,_ in legacy}),
                equipment_states=dict(Counter(str(r.get("boiler_power_mode","unknown")) for r in samples)))


def _local_day(stamp, tz):
    return datetime.fromtimestamp(stamp, tz).date().isoformat()


def _spans(rows, times, start, end):
    left, right = bisect_right(times, start)-1, bisect_left(times, end)
    if left < 0 or right >= len(times):
        return None
    return zip(rows[left:right], rows[left+1:right+1])


def _continuous(rows, times, start, end, identity, *, physics=False, fit_meta=None):
    pairs = _spans(rows, times, start, end)
    if pairs is None:
        return [], {"missing_bracket"}
    reasons, steps = set(), []
    missing_seconds=0.
    relaxed=False
    for a, b in pairs:
        x, y = a["ts"], b["ts"]
        if not 0 < y-x <= 600:
            reasons.add("telemetry_gap")
        reasons.update(row_reasons(a, strict=True, physics=physics))
        reasons.update(row_reasons(b, strict=True, physics=physics))
        if physics:
            relaxed=relaxed or any(fit_evidence(r) and FIT_SOFT_REASONS.intersection(
                row_reasons(r,strict=True)) for r in (a,b))
        if physics and a.get("manual_measurement_id") != b.get("manual_measurement_id"):
            reasons.add("manual_session_boundary")
        if any(tuple(row.get(k) for k in IDENTITY) != identity for row in (a,b)):
            reasons.add("identity_changed")
        if (number(a.get("return")) is not None and number(b.get("return")) is not None
                and abs(b["return"]-a["return"])>5):
            reasons.add("return_jump")
        if (number(a.get("energy")) is not None and number(b.get("energy")) is not None
                and b["energy"]<a["energy"]):
            reasons.add("counter_reset")
        # Left-observed physical inputs. No power, weather or room data from
        # after either boundary is used to extend the measured trajectory.
        left, right = max(start,x), min(end,y)
        if right>left:
            zero_a,zero_b=proven_outage_row(a),proven_outage_row(b)
            if physics and (zero_a or zero_b):
                if zero_a and zero_b and b.get("zero_heat_interval_verified") is True:
                    kw=0.
                else:
                    kw=None
                    reasons.add("unverified_zero_heat_interval")
            else:
                measured = number(b.get("interval_kw")) if left==x and right==y else None
                evidence=fit_evidence(b) if physics else None
                # Do not extrapolate a partially observed edge of a window.
                if (evidence and abs(evidence["duration"]-(y-x))<=1.
                        and evidence["missing_seconds"]>0):
                    missing_seconds+=evidence["missing_seconds"]
                    relaxed=True
                    if left!=x or right!=y:
                        reasons.add("missing_measured_interval")
                if "interval_kw" in b and number(b["interval_kw"]) is None:
                    if evidence and abs(evidence["duration"]-(y-x))<=1. and left==x and right==y:
                        measured=evidence["kw"]
                        relaxed=True
                    else:
                        reasons.add("missing_measured_interval")
                kw = measured if measured is not None else a.get("power")
            if number(kw) is None or not 0<=kw<=10.5:
                reasons.add("invalid_interval_energy")
            steps.append([right-left,a.get("outside"),kw,
                          0. if physics and a.get("astronomical_night") is True else a.get("solar_factor"),
                          a.get("return")])
    if sum(step[0] for step in steps)<.95*(end-start):
        reasons.add("coverage_below_95_percent")
    if physics and missing_seconds>min(90.,.05*(end-start)):
        reasons.add("fit_power_coverage_below_limit")
    if fit_meta is not None and relaxed:
        fit_meta.update(fit_only=True,fit_missing_seconds=missing_seconds,
                        fit_energy_uncertainty_kwh=10.5*missing_seconds/3600.)
    return steps, reasons


def _return_conditioned_steps(rows, times, start, end, first, last):
    """A measured return trajectory constrains the room equation only."""
    pairs = _spans(rows, times, start, end)
    if pairs is None:
        return []
    identity = tuple(first.get(k) for k in ("epoch", "source", "equipment_version", "boiler_power_mode"))

    def qualified(row):
        return (row.get("thermal_inputs_ok") is True and row.get("astronomical_night") is True
                and row.get("room_valid") is True and row.get("fire_valid") is True
                and not row.get("fire_active") and number(row.get("fire")) is not None
                and row["fire"] <= 1.5 and not row.get("room_source_disagreement")
                and not row.get("room_sources_suspect") and not row.get("interpolated")
                and not row.get("duplicate") and row.get("power_quality") != "contradictory"
                and "tick_gap_or_restart" not in (row.get("shadow_reasons") or ())
                and abs(number(row.get("external_gain")) or 0.) <= .1
                and abs(number(row.get("residual_gain")) or 0.) <= .1
                and number(row.get("outside")) is not None
                and (probe := number(row.get("return"))) is not None and 0 < probe < 65
                and tuple(row.get(k) for k in ("epoch", "source", "equipment_version", "boiler_power_mode")) == identity)

    if not qualified(first) or not qualified(last):
        return []
    steps = []
    for a, b in pairs:
        if (not 0 < b["ts"] - a["ts"] <= 600 or not qualified(a) or not qualified(b)
                or abs(b["return"] - a["return"]) > 5):
            return []
        seconds = min(end, b["ts"]) - max(start, a["ts"])
        if seconds > 0:
            steps.append([seconds, a["outside"], None, 0., a["return"]])
    return steps


def _solar_only_window(first, last, steps, reasons, duration):
    """Allow a separate daytime idle cohort without weakening thermal fits.

    Only the residual/gain or endpoint jump exclusion may be reconsidered.
    Electrical, fireplace, weather, room conflicts, gaps and other reasons
    stay fail-closed. Fast rises need independent secondary corroboration;
    a plausible observation is not yet a validated solar coefficient.
    """
    if not reasons or not reasons.issubset({"unexplained_gain", "room_jump"}) or not steps:
        return False
    if any(number(kw) is None or not 0<=kw<=.05 or number(factor) is None
           or not 0<=factor<=1. for _,_,kw,factor,_ in steps):
        return False
    if sum(seconds*factor for seconds,_,_,factor,_ in steps)/duration<=.05:
        return False
    rise=last["room"]-first["room"]
    if rise<-.1:
        return False
    if "room_jump" in reasons:
        return (rise>0. and rise<=.5+1.5*duration/3600
                and all(r.get("room_source_status")=="agree" for r in (first,last)))
    return True


def replay_report(rows,model,previous):
    # Native samples are append-only inside a boot epoch; replacement, trim,
    # equipment changes and model revisions all invalidate the diagnostic.
    key=[len(rows),rows[0].get("ts"),rows[-1].get("ts"),
         *[rows[-1].get(k) for k in IDENTITY],model] if rows else None
    if key and rows[-1].get("epoch") and key==previous.get("key") and "metrics" in previous:
        return previous
    return dict(key=key,metrics=measured_replay(rows,model))


def measured_replay(rows, model):
    """Retrospective room error on measured inputs. Never a promotion vote."""
    if not rows or any(number(model.get(k)) is None for k in FIT_FIELDS):
        return {}
    times=[r.get("ts") for r in rows]
    if any(number(t) is None for t in times) or any(a>=b for a,b in zip(times,times[1:])):
        return {}
    reports={t:r for r in rows if (t:=report_time(r)) is not None}
    identity=tuple(rows[-1].get(k) for k in IDENTITY)
    if len(reports)<2 or identity[2]!=model.get("version"):
        return {}
    metrics={}
    ordered=sorted(reports)
    for hours in (1,3,6,12,24):
        errors=[]
        anchor=None
        for end in ordered:
            if anchor is None:
                anchor=end
                continue
            if end-anchor<hours*3600:continue
            start,anchor=anchor,None
            if end-start>hours*3600+300:
                anchor=end
                continue
            meta={}
            steps,reasons=_continuous(rows,times,start,end,identity,physics=True,fit_meta=meta)
            if (reasons or meta or not steps or any(s[3] is None or s[3]>.02 for s in steps)
                    or row_reasons(reports[start],strict=True,physics=True)
                    or row_reasons(reports[end],strict=True,physics=True)):
                continue
            errors.extend(_errors([dict(steps=steps,floor=steps[0][4],room_start=reports[start]["room"],
                                        room_end=reports[end]["room"])],model))
        metrics[str(hours)]=_metrics(errors)
    return metrics


def build_observation_windows(samples, tz, *, storage_span=False):
    rows = [row for row in samples if number(row.get("ts")) is not None]
    times = [row["ts"] for row in rows]
    reports, counts, windows = {}, Counter(), []
    solar_attempts = {}
    if any(a >= b for a, b in zip(times, times[1:])):
        return dict(windows=[], eligible_minutes=0., unique_primary_reports=0,
                    rejection_counts={"duplicate_or_nonmonotonic_telemetry":1}, independent_days=0,
                    heat_minutes=0., idle_minutes=0.)
    for row in rows:
        if (at := report_time(row)) is not None:
            reports.setdefault(at, row)
    anchor = None
    for end, row in sorted(reports.items()):
        if anchor is None:
            anchor = end, row
            continue
        start, first = anchor
        # Dense primary reports used to yield only five-minute windows. Storage
        # identification needs 30 minutes of uninterrupted excitation. Keep all
        # intermediate checks and never reuse endpoints or synthetic reports.
        if end-start < (1800 if storage_span else 300):
            continue
        anchor = end, row
        if end-start > 7200:
            counts["anchor_expired"] += 1
            continue
        day = _local_day(start, tz)
        midnight = day != _local_day(end, tz)
        identity = tuple(first.get(k) for k in IDENTITY)
        fit_meta={}
        steps, reasons = _continuous(rows,times,start,end,identity,physics=True,fit_meta=fit_meta)
        reasons |= row_reasons(first,strict=True,physics=True) | row_reasons(row,strict=True,physics=True)
        if abs(row["room"]-first["room"]) > .6:
            reasons.add("room_jump")
        solar_only = not fit_meta and _solar_only_window(first,row,steps,reasons,end-start)
        if fit_meta and any(step[3] is None or step[3]>.02 for step in steps):
            reasons.add("fit_only_solar_context")
        if midnight:
            reasons.add("local_midnight")
            solar_only=False
        # Counterfactual diagnostics only: no window or guard may change here.
        # Exclude known night; unknown astronomy stays distinguishable from low sun.
        samples = rows[max(0,bisect_right(times,start)-1):bisect_left(times,end)+1]
        if any(r.get("astronomical_night") is not True for r in samples):
            if reasons and not solar_only:
                diagnostic = set(reasons)
            elif any(s[2]>.05 for s in steps):
                diagnostic = {"heat_not_idle"}
            elif sum(s[0]*s[3] for s in steps)/(end-start)<=.05:
                diagnostic = {"solar_factor_too_low"}
            else:
                diagnostic = set()
            solar_attempts[(start,end)] = diagnostic
        if reasons and not solar_only:
            conditioned = _return_conditioned_steps(rows, times, start, end, first, row)
            if conditioned and "room_jump" not in reasons:
                windows.append(dict(start=start, end=end, day=day, room_start=first["room"],
                    room_end=row["room"], floor=conditioned[0][4], steps=conditioned,
                    heat=0., idle=0., sun=0., manual=False, equipment=list(identity[2:]),
                    return_conditioned=True, off_grid=first.get("grid")==row.get("grid")=="off"))
                anchor = None
            else:
                counts.update(reasons)
            continue
        heating = sum(seconds for seconds, _, kw, _, _ in steps if kw >= 1.5)
        idle = sum(seconds for seconds, _, kw, _, _ in steps if kw <= .05)
        sun = sum(seconds*factor for seconds, _, _, factor, _ in steps)/(end-start)
        external=any(external_physics_row(r) for r in rows[max(0,bisect_right(times,start)-1):
                         bisect_left(times,end)+1])
        windows.append(dict(start=start,end=end,day=day,room_start=first["room"],room_end=row["room"],
                            floor=steps[0][4],steps=steps,heat=heating,idle=idle,sun=sun,
                            manual=first.get("manual_measurement_id") is not None or external,
                            equipment=list(identity[2:]),**fit_meta))
        if external:
            windows[-1]["external_physics"]=True
        if solar_only:
            windows[-1]["solar_only"]=True
        if proven_outage_row(first) and proven_outage_row(row):
            windows[-1]["outage_physics"]=True
        anchor = None  # an independent physical report belongs to at most one window
    anchor_at = None
    if anchor and rows and rows[-1]["ts"]-anchor[0]<=7200:
        at, row = anchor
        _, issues = _continuous(rows,times,at,rows[-1]["ts"],tuple(row.get(k) for k in IDENTITY))
        if not issues and not row_reasons(row,strict=True):
            anchor_at = at
    observation = rows[-1] if rows else {}
    weather_pairs=[r["solar_weather"] for r in rows if isinstance(r.get("solar_weather"),dict)
                   and number(r["solar_weather"].get("forecast_factor")) is not None
                   and number(r["solar_weather"].get("current_factor")) is not None]
    weather_deltas=[p["forecast_factor"]-p["current_factor"] for p in weather_pairs
                    if max(p["forecast_factor"],p["current_factor"])>.05]
    weather_report=dict(latest=observation.get("solar_weather") or {},
        paired_daylight_samples=len(weather_deltas),factor_mae=(round(sum(map(abs,weather_deltas))/len(weather_deltas),4)
            if weather_deltas else None),basis="provider_current_estimate_not_irradiance")
    eligibility_counts = dict(external_physics_windows=sum(bool(w.get("external_physics")) for w in windows),
                              manual_physics_windows=sum(w["manual"] and not w.get("solar_only") for w in windows),
                              automatic_physics_windows=sum(not w["manual"] and not w.get("solar_only") for w in windows),
                              outage_physics_windows=sum(bool(w.get("outage_physics")) for w in windows),
                              outage_physics_minutes=round(sum((w["end"]-w["start"])/60 for w in windows if w.get("outage_physics")),1),
                              return_conditioned_windows=sum(bool(w.get("return_conditioned")) for w in windows),
                              return_conditioned_off_grid_windows=sum(bool(w.get("off_grid")) for w in windows),
                              solar_only_windows=sum(bool(w.get("solar_only")) for w in windows),
                              solar_windows=sum(w["sun"]>.05 and w["idle"]>=w["end"]-w["start"] for w in windows),
                              fit_only_windows=sum(bool(w.get("fit_only")) for w in windows),
                              primary_reports=len(reports),
                              electrical_intervals=sum(
                                  r.get("power_source")=="kws_phases" and r.get("power_quality")=="measured"
                                  and (kw:=number(r.get("interval_kw"))) is not None
                                  and 0<=kw<=10.5 for r in rows))
    return dict(windows=windows,rejection_counts=dict(counts),unique_primary_reports=len(reports),
                eligibility_counts=eligibility_counts,solar_weather=weather_report,solar_attempts=solar_attempts,
                last_verified_anchor=anchor_at,
                current_observation_quality={
                    "primary_fresh": observation.get("primary_fresh",False),
                    "primary_independent": report_time(observation) is not None,
                    "secondary_corroborated": observation.get("room_source_status")=="agree",
                    "reasons":sorted(row_reasons(observation,strict=True))},
                eligible_minutes=sum((w["end"]-w["start"])/60 for w in windows),
                independent_days=len({w["day"] for w in windows}),
                heat_minutes=sum(w["heat"] for w in windows)/60,
                idle_minutes=sum(w["idle"] for w in windows)/60)


def advisory_validation_update(previous, stamp, identity, *, outlook=None, report=None, persistence_temperature=None):
    """Small separate prospective ledger, no archive snapshots or fit input.

    Issue at most every six hours. Compare a real independent room report
    within the final 30 minutes before each horizon, interpolating ONLY the
    previously issued temperature curve. Never extrapolate 48h past its end.
    """
    state=dict(previous) if isinstance(previous,dict) else {}
    pending=[p for p in state.get("pending",[]) if isinstance(p,dict)
             and number(p.get("due")) is not None and number(p.get("issued")) is not None][-36:]
    completed=[p for p in state.get("completed",[]) if isinstance(p,dict)
               and number(p.get("reported")) is not None and p["reported"]>=stamp-30*86400
               and number(p.get("error")) is not None][-384:]
    expired=dict(state.get("expired") or {})
    observed=report_time(report) if isinstance(report,dict) else None
    actual=number(report.get("room")) if observed is not None else None
    if report and (report.get("room_source_disagreement") or report.get("room_sources_suspect")
                   or report.get("room_source_status") in ("pending","room_source_disagreement")):
        observed=None
    kept=[]
    for p in pending:
        due=p["due"];h=str(p["horizon"])
        # A qualified report may arrive at the next existing sample tick.
        if (p["identity"][1:]==list(identity)[1:] and observed is not None and actual is not None and due-1800<=observed<=due
                and observed>p["issued"] and observed<=stamp):
            left,right=p["bracket"]
            if left[0]<=observed<=right[0] and right[0]>left[0]:
                expected=left[1]+(right[1]-left[1])*(observed-left[0])/(right[0]-left[0])
                baseline=number(p.get("persistence_temperature"))
                completed.append({k:p[k] for k in ("issued","horizon","identity","basis","weather_known","schedule_known")}
                    |dict(reported=observed,error=expected-actual,lead_hours=(observed-p["issued"])/3600,
                          baseline_error=baseline-actual if baseline is not None else None))
                continue
        if stamp>due+REPORT_ALIGNMENT_SECONDS:
            expired[h]=expired.get(h,0)+1
        else:
            kept.append(p)
    last=number(state.get("last_issued")) or 0.
    if isinstance(outlook,dict) and outlook.get("status")=="conditional" and stamp-last>=21600:
        curve=outlook.get("curve") or []
        added=[]
        for h in (24,36,48):
            due=stamp+h*3600
            right=next((p for p in curve if abs(p["ts"]-due)<.001),None)
            left=next((p for p in reversed(curve) if p["ts"]<due-1799),None)
            if not left or not right or not 0<right["ts"]-left["ts"]<=3600.001:
                continue
            if any(number(p.get("temperature")) is None for p in (left,right)):
                continue
            covered=[p for p in curve if p["ts"]<=due]
            added.append(dict(issued=stamp,due=due,horizon=h,identity=list(identity),
                basis=right["basis"],persistence_temperature=persistence_temperature,weather_known=all(p.get("weather_known") is True for p in covered),
                schedule_known=all(p.get("schedule_known") is True for p in covered),
                bracket=[[p["ts"],p["temperature"]] for p in (left,right)]))
        if added:
            kept.extend(added);last=stamp
    return dict(pending=kept[-36:],completed=completed[-384:],expired=expired,last_issued=last)


def advisory_validation_summary(state, identity, tz, stamp):
    """Current identity only; keep conditional cohorts distinct."""
    state=state or {};groups={}
    for p in state.get("completed",[]):
        if p.get("identity")!=list(identity) or not stamp-30*86400<=p["reported"]<=stamp:
            continue
        key=(p["horizon"],p["basis"],p["weather_known"],p["schedule_known"])
        groups.setdefault(key,[]).append(p)
    metrics=[]
    for (h,basis,weather,schedule),rows in sorted(groups.items()):
        ordered=sorted(rows,key=lambda p:p["reported"])
        def independent_rows(items):
            accepted=[];end=-math.inf
            for p in items:
                if p["issued"]>=end:
                    accepted.append(p);end=p["reported"]
            return accepted
        independent=independent_rows(ordered)
        today=datetime.fromtimestamp(stamp,tz).date()
        dated=[(datetime.fromtimestamp(p["reported"],tz).date(),p) for p in ordered]
        periods={}
        for days in (7,14,30):
            start=today-timedelta(days=days-1)
            selected=[p for day,p in dated if day>=start]
            unique=independent_rows(selected)
            covered=len({day for day,p in dated if day>=start})
            stats=_metrics([p["error"] for p in unique])
            periods[str(days)]=dict(count=stats["n"],all_count=len(selected),days=covered,
                missing_days=days-covered,mae=stats["mae"],bias=stats["bias"])
        metrics.append(dict(horizon=h,basis=basis,weather_known=weather,schedule_known=schedule,periods=periods,
            days=len({_local_day(p["reported"],tz) for p in ordered}),
            all_reports=_metrics([p["error"] for p in ordered]),
            independent=_metrics([p["error"] for p in independent]),
            minimum_lead_hours=min(p["lead_hours"] for p in ordered),
            maximum_lead_hours=max(p["lead_hours"] for p in ordered)))
    return dict(groups=metrics,pending={str(h):sum(p.get("horizon")==h and p.get("identity")==list(identity)
                       for p in state.get("pending",[])) for h in (24,36,48)},
                expired=state.get("expired",{}),validation_basis="real_report_frozen_advisory",
                target_tolerance_minutes=30,used_for_control=False)


def _metrics(errors):
    if not errors:
        return dict(n=0,mae=None,bias=None,median=None,p95=None)
    absolute = sorted(map(abs,errors))
    return dict(n=len(errors),mae=sum(absolute)/len(errors),bias=sum(errors)/len(errors),
                median=median(absolute),p95=absolute[math.ceil(.95*len(errors))-1])


def _errors(windows, coefficients, solar=0.):
    errors = []
    floor_air, loss = coefficients["floor_air"], coefficients["room_loss"]
    heat_gain, decay = coefficients["heat_gain"], coefficients["floor_decay"]
    for window in windows:
        room, floor = window["room_start"], window["floor"]
        for seconds, outside, kw, sun, measured_return in window["steps"]:
            if window.get("return_conditioned"):
                floor = measured_return
            hours = seconds/3600
            difference = floor-room
            room += (floor_air*difference-loss*(room-outside)+solar*sun)*hours
            if kw is not None:
                floor += (heat_gain*kw-decay*difference)*hours
        errors.append(room-window["room_end"])
    return errors


def _score(windows, coefficients, solar=0.):
    return _metrics(_errors(windows,coefficients,solar))


def _split(windows):
    days = sorted({w["day"] for w in windows})
    for count in range(2, len(days)):
        holdout = [w for w in windows if w["day"] >= days[-count]]
        if len(holdout)*5>=len(windows):
            return [w for w in windows if w["day"]<days[-count]], holdout
    return [], []


def _coverage(windows):
    return dict(seconds=sum(w["end"]-w["start"] for w in windows),
                days=len({w["day"] for w in windows}),
                heat=sum(w["heat"] for w in windows), idle=sum(w["idle"] for w in windows),
                heat_days=len({w["day"] for w in windows if w["heat"]}),
                idle_days=len({w["day"] for w in windows if w["idle"]}))


def _storage_candidate(train, model, base_best):
    """One-coordinate update only with independent excitation and sensitivity.

    Return is a proxy, not a direct floor measurement. Fit on actual room
    endpoints, never the simulated floor or cached temperature as a target.
    A weak or collinear parameter must remain unchanged.
    """
    coverage=_coverage(train)
    if coverage["days"]<4 or coverage["seconds"]<12*3600:
        return None
    warm=[w for w in train if w["end"]-w["start"]>=1800 and
          w["idle"]>=.95*(w["end"]-w["start"]) and w["floor"]-w["room_start"]>=3.]
    heat=[w for w in train if w["end"]-w["start"]>=1800 and
          w["heat"]>=.75*(w["end"]-w["start"])]
    cohorts = [(field, cohort) for field, cohort in (("floor_decay",warm),("heat_gain",heat))
               if (support := _coverage(cohort))["days"]>=3 and support["seconds"]>=3*3600]
    if not cohorts:
        return None
    base=_errors(train,model)
    best_error=_score(train,base_best)["mae"]
    sensitivity={}
    options=[]
    for field in FIT_FIELDS:
        trial={**model,field:model[field]*1.01}
        if not BOUNDS[field][0]<=trial[field]<=BOUNDS[field][1]:
            continue
        vector=[b-a for a,b in zip(base,_errors(train,trial))]
        magnitude=math.sqrt(sum(v*v for v in vector))
        if magnitude>1e-9:
            sensitivity[field]=(vector,magnitude)
    for field,cohort in cohorts:
        if field not in sensitivity:
            continue
        vector,norm=sensitivity[field]
        if norm/math.sqrt(len(vector))<.001:
            continue
        if any(abs(sum(a*b for a,b in zip(vector,other)))/(norm*size)>=.985
               for key,(other,size) in sensitivity.items() if key!=field):
            continue
        cohort_old=_score(cohort,model)["mae"]
        for scale in (.99,1.01):
            candidate={**model,field:model[field]*scale}
            if not BOUNDS[field][0]<=candidate[field]<=BOUNDS[field][1]:
                continue
            objective=_score(train,candidate)["mae"]
            cohort_error=_score(cohort,candidate)["mae"]
            if (best_error-objective>=max(.001,.02*best_error) and
                    cohort_old-cohort_error>=max(.001,.02*cohort_old)):
                options.append((objective,field,candidate))
    if not options:
        return None
    _,field,candidate=min(options,key=lambda x:(x[0],x[1]))
    return field,candidate


def thermal_parameter_support(thermal, train=(), holdout=(), selected=(), blockers=()):
    """Report the actual candidate cohorts, not sample counts as proof of fit."""
    def describe(rows):
        coverage=_coverage(rows)
        return dict(windows=len(rows),minutes=round(coverage["seconds"]/60,1),
                    days=coverage["days"])
    def warm(rows):
        return [w for w in rows if w["end"]-w["start"]>=1800
                and w["idle"]>=.95*(w["end"]-w["start"]) and w["floor"]-w["room_start"]>=3.]
    def heat(rows):
        return [w for w in rows if w["end"]-w["start"]>=1800 and w["heat"]>=.75*(w["end"]-w["start"])]
    result={}
    for field in FIT_FIELDS:
        cohort=warm if field=="floor_decay" else heat if field=="heat_gain" else lambda rows: rows
        active=field in selected
        result[field]=dict(available=describe(cohort(thermal)),
            training=describe(cohort(train)) if active else None,
            holdout=describe(cohort(holdout)) if active else None,
            selected_for_candidate=active,
            status=("candidate_evaluated" if active else "not_selected" if not blockers else "insufficient_support"),
            basis=("warm_idle" if field=="floor_decay" else "measured_heat" if field=="heat_gain" else "thermal_windows"))
    return result


def evaluate_cooling(windows, model, *, validation_windows=None):
    """Select on cooling training windows; veto regression on later evidence."""
    validation_windows = list(windows if validation_windows is None else validation_windows)
    windows = sorted((w for w in windows if w["end"]-w["start"] >= 900
                      and not w.get("fit_only") and abs(w["floor"]-w["room_start"]) <= 1.5
                      and all(w["room_start"]-step[1] >= 5. for step in w["steps"])),
                     key=lambda w: w["start"])
    holdout, seconds = [], 0.
    while windows and (len(holdout) < 2 or seconds < 3600):
        window = windows.pop()
        holdout.append(window)
        seconds += window["end"]-window["start"]
    if not holdout:
        return None
    train = [w for w in windows if w["end"] <= holdout[-1]["start"]]
    if len(train) < 4 or _coverage(train)["seconds"] < 7200 or seconds < 3600 or len(holdout) < 2:
        return None
    low, high = BOUNDS["room_loss"]
    candidates = [{**model, "room_loss": model["room_loss"]*ratio} for ratio in (1., .99, 1.01)
                  if low <= model["room_loss"]*ratio <= high]
    best = min(candidates, key=lambda candidate: _score(train, candidate)["mae"])
    old, new = _score(holdout,model), _score(holdout,best)
    persistence = _metrics([w["room_start"]-w["room_end"] for w in holdout])
    # Require a measurable change and forbid an increased warm bias.
    accepted = (old["mae"]-new["mae"] >= .001 and new["p95"] <= old["p95"]
                and max(0.,new["bias"]) <= max(0.,old["bias"]))
    # A narrow cooling holdout may improve while other later physical
    # observations regress. Do not tune on the broader holdout, or mix
    # measured-return and simulated-floor trajectories in the same score.
    boundary=max(w["end"] for w in train)
    conditioned=bool(train[0].get("return_conditioned"))
    broad=[]
    for w in sorted(validation_windows,key=lambda w:w["start"]):
        if (w["start"]>=boundary and w["end"]>w["start"]
                and bool(w.get("return_conditioned"))==conditioned
                and not w.get("fit_only") and not w.get("solar_only") and w["sun"]<=.02
                and (not broad or w["start"]>=broad[-1]["end"])):
            broad.append(w)
    broad_old,broad_new=_score(broad,model),_score(broad,best)
    broad_ok=(bool(broad) and broad_new["mae"]<=broad_old["mae"]
              and broad_new["p95"]<=broad_old["p95"]
              and max(0.,broad_new["bias"])<=max(0.,broad_old["bias"]))
    blockers=[] if accepted else ["held_out_no_improvement"]
    if accepted and not broad_ok:
        blockers.append("broader_holdout_regression")
    accepted=accepted and broad_ok
    return dict(status="holdout_passed" if accepted else "holdout_rejected",
                blockers=blockers,
                coefficients={"room_loss":best["room_loss"]} if accepted else None,
                old=old, shadow=new, persistence=persistence,
                broader_holdout={"old":broad_old,"shadow":broad_new},
                holdout_start=holdout[-1]["day"], cooling_preview=True,
                parameter_support=thermal_parameter_support(
                    train+holdout, train, holdout, ("room_loss",)))


def historical_room_windows(series, start, end, night, tz):
    """Use the configured room sensor as recorded, without inspecting its sources.

    series: room, return, outdoor, fireplace, each (timestamp, value).
    Values are held only within their physical freshness limit. No power or
    equipment identity is invented. Unknown samples invalidate only a span.
    """
    if len(series)!=4 or any(not rows for rows in series):
        return []
    times=[[item[0] for item in rows] for rows in series]
    def reading(i,at,age):
        idx=bisect_right(times[i],at)-1
        if idx<0 or not 0<=at-times[i][idx]<=age:
            return None
        return number(series[i][idx][1])
    def room(at):
        value=reading(0,at,7200.)
        return value if value is not None and 5<=value<=40 else None
    events=sorted({t for t in times[0] if start<=t<=end})
    windows=[]; index=0
    while index<len(events):
        a=events[index]; j=bisect_left(events,a+1800.,lo=index+1)
        if j>=len(events):
            break
        b=events[j]; index=j+1
        ra,rb=room(a),room(b)
        if b-a>7200 or ra is None or rb is None or abs(rb-ra)>.6:
            continue
        steps=[]; cursor=a
        while cursor<b-1e-6:
            dt=min(300.,b-cursor)
            probe,outside,fire=(reading(i,cursor,age) for i,age in ((1,1200.),(2,5400.),(3,7200.)))
            current=room(cursor)
            if (current is None or probe is None or outside is None or fire is None
                    or not 0<probe<65 or not -70<=outside<=80 or not 5<=fire<=50
                    or fire-current>1.5 or not night(cursor) or not night(cursor+dt-1e-6)):
                steps=[]; break
            steps.append([dt,outside,None,0.,probe]); cursor+=dt
        if steps:
            windows.append(dict(start=a,end=b,day=_local_day(a,tz),room_start=ra,room_end=rb,
                floor=steps[0][4],steps=steps,heat=0.,idle=0.,sun=0.,manual=False,
                equipment=[None,None,"unknown"],return_conditioned=True,historical_room=True))
    return windows


def adapt_room_coefficients(windows, model, checkpoint, now, equipment=None):
    """One bounded, duration-weighted update from new measured temperature spans.

    Return is a measured proxy for floor temperature, not measured boiler kW.
    In near-room spans the loss term dominates; warmer spans identify transfer.
    Do not use the same span to estimate both coefficients. Unknown heat input
    stays unknown. Existing physical qualification/solar exclusions are retained.
    """
    stamp=now.timestamp()
    marks=checkpoint.get("adaptive_watermarks") or {}
    if stamp < (number(checkpoint.get("last_incremental_at")) or 0.)+7200:
        return None
    sums={key: [0.,0.,0.,0] for key in BASE_FIT_FIELDS}
    used={key:[] for key in BASE_FIT_FIELDS}
    ends={key: max(number(marks.get(key)) or 0.,number(checkpoint.get("evidence_after")) or 0.)
          for key in BASE_FIT_FIELDS}
    # At most the existing retained evidence (500 windows / 4800 steps).
    # Each window contributes once per relevant coefficient, across restarts.
    for w in sorted(windows,key=lambda row:row["start"]):
        start,end=w["start"],w["end"]
        duration=end-start
        if (not 900<=duration<=7200 or end>stamp or w.get("fit_only")
                or w.get("solar_only") or w.get("sun",1.)>.02
                or equipment is not None and not w.get("historical_room") and w["equipment"][1:]!=list(equipment)):
            continue
        steps=w.get("steps") or []
        if not steps or any(number(s[1]) is None or number(s[4]) is None
                           or not 0<s[4]<65 or not 0<s[0]<=600 for s in steps):
            continue
        if abs(sum(s[0] for s in steps)-duration)>1 or abs(w["room_end"]-w["room_start"])>.6:
            continue
        room=w["room_start"]
        mean_gap=sum(s[0]*(room-s[1]) for s in steps)/duration
        mean_return=sum(s[0]*(s[4]-room) for s in steps)/duration
        if mean_gap<5.:
            continue
        key="room_loss" if abs(mean_return)<=2. else "floor_air" if mean_return>=3. else None
        if key is None or start<ends[key] or start< sums[key][2]:
            continue
        # Condition on the observed return throughout; don't simulate heat
        # from an unavailable meter or confuse loss with commanded power.
        observed={**w,"return_conditioned":True,"steps":[[s[0],s[1],None,0.,s[4]] for s in steps]}
        error=_errors([observed],model)[0]
        test={**model,key:model[key]*1.1}
        sensitivity=(_errors([observed],test)[0]-error)/.1
        if abs(sensitivity)<.1:
            continue
        # A single sensor-quantized endpoint cannot dominate the estimate.
        # New evidence receives more weight, with a 48-hour half-life.
        adjustment=max(-.2,min(.2,-error/sensitivity))
        weight=duration*2**(-max(0.,stamp-end)/172800.)
        item=sums[key]
        item[0]+=weight*adjustment; item[1]+=weight; item[2]=end; item[3]+=duration
        used[key].append(observed)
    proposed,watermarks,metrics={},{},{}
    for key,(total,weight,end,seconds) in sums.items():
        if not weight or seconds<1800:
            continue
        # Blend the weighted estimate with the accepted coefficient.
        # A two-hour analysis moves at most 1%, and cannot cross physical bounds.
        change=max(-.01,min(.01,.2*total/weight))
        low,high=BOUNDS[key]
        value=max(low,min(high,model[key]*(1+change)))
        if abs(value-model[key])<.001*model[key]:
            continue
        proposed[key]=value; watermarks[key]=end
        metrics[key]={"windows":len(used[key]),"minutes":round(seconds/60,1),
                      "old":_score(used[key],model),
                      "new":_score(used[key],{**model,key:value})}
    if not proposed:
        return None
    return dict(proposed=proposed,metrics={"incremental":metrics},
                evidence=dict(status="accepted",strata={},incremental=True,
                              watermarks=watermarks),
                evidence_fingerprint=sha256(_encode(["incremental_room_v1",proposed,watermarks])).hexdigest())


def evaluate_windows(windows, model, equipment=None):
    """Bounded offline fit. Holdout is selected by whole, later local days."""
    # Raw physical windows survive a thermal model revision.
    if not windows or any(number(model.get(k)) is None for k in BOUNDS):
        return dict(status="insufficient_data", blockers=["no_windows"],
                    parameter_support=thermal_parameter_support([],blockers=["no_windows"]))
    latest = windows[-1]["equipment"][1:] if equipment is None else list(equipment)
    windows = [w for w in windows if w["equipment"][1:] == latest]
    return_conditioned = [w for w in windows if w.get("return_conditioned")]
    thermal = [w for w in windows if not w.get("return_conditioned") and not w.get("solar_only") and w["sun"]<=.02]
    broad_thermal=thermal
    # Over short intervals sensor rounding can dominate the thermal response.
    # Prefer longer observations when they already cover both regimes and days.
    longer = [w for w in thermal if w["end"]-w["start"] >= 900]
    support = _coverage(longer)
    if (support["seconds"] >= 8*3600 and support["days"] >= 5
            and support["heat"] >= 2*3600 and support["heat_days"] >= 2
            and support["idle"] >= 3*3600 and support["idle_days"] >= 2):
        thermal = longer
    coverage = _coverage(thermal)
    returns = [step[4] for w in thermal for step in w["steps"]]
    blockers = [key for key, ok in (
        ("independent_hours", coverage["seconds"]>=8*3600), ("independent_days", coverage["days"]>=5),
        ("heating_coverage", coverage["heat"]>=2*3600 and coverage["heat_days"]>=2),
        ("idle_coverage", coverage["idle"]>=3*3600 and coverage["idle_days"]>=2),
        ("return_excitation", bool(returns) and max(returns)-min(returns)>=3.)) if not ok]
    train, holdout = _split(thermal)
    holdout=[w for w in holdout if not w.get("fit_only")]
    if (not train or len({w["day"] for w in holdout})<2 or not any(w["heat"] for w in train) or not any(w["idle"] for w in train)
            or not any(w["heat"] for w in holdout) or not any(w["idle"] for w in holdout)):
        blockers.append("independent_holdout")
    fields = BASE_FIT_FIELDS
    if blockers:
        cooling = [w for w in thermal if w["idle"]>=w["end"]-w["start"]]
        preview = (evaluate_cooling(cooling,model,validation_windows=broad_thermal)
                   or evaluate_cooling(return_conditioned,model))
        if preview:
            return {**preview, "coverage":coverage,
                    "equipment":[model.get("version"), *latest]}
        return dict(status="insufficient_data", blockers=blockers, coverage=coverage,
                    parameter_support=thermal_parameter_support(thermal+return_conditioned,blockers=blockers))
    # Bound both the grid and per-candidate displacement; widening belongs to a
    # separate qualification for equipment gain and decay.
    old = _score(train,model)
    best, objective = model, old["mae"]
    for a in (-.01,0.,.01) if "floor_air" in fields else (0.,):
        for b in (-.01,0.,.01) if "room_loss" in fields else (0.,):
            candidate = {**model,"floor_air":model["floor_air"]*(1+a),"room_loss":model["room_loss"]*(1+b)}
            if not all(BOUNDS[k][0]<=candidate[k]<=BOUNDS[k][1] for k in FIT_FIELDS):
                continue
            score = _score(train,candidate)["mae"]
            if score<objective:
                best,objective=candidate,score
    # Select using training only; never fall back to a different candidate
    # after looking at the later holdout.
    storage = _storage_candidate([w for w in train if not w.get("fit_only")],model,best) if not blockers and not any(w.get("fit_only") for w in train) else None
    if storage:
        field,best=storage
        fields=(field,)
    baseline = _score(holdout,model)
    shadow = _score(holdout,best)
    qualified = best!=model and shadow["mae"]<baseline["mae"] and shadow["p95"]<=baseline["p95"]
    if storage:
        cohort=[w for w in holdout if w["end"]-w["start"]>=1800 and (
            w["idle"]>=.95*(w["end"]-w["start"]) and w["floor"]-w["room_start"]>=3.
            if field=="floor_decay" else w["heat"]>=.75*(w["end"]-w["start"]))]
        support=_coverage(cohort)
        prior=_score(cohort,model)
        changed=_score(cohort,best)
        qualified=bool(qualified and support["days"]>=2 and support["seconds"]>=2*3600
            and baseline["mae"]-shadow["mae"]>=max(.001,.02*baseline["mae"])
            and abs(shadow["bias"])<=abs(baseline["bias"])
            and prior["mae"]-changed["mae"]>=max(.001,.02*prior["mae"])
            and changed["p95"]<=prior["p95"])

    return dict(status="holdout_passed" if qualified else "holdout_rejected",
                blockers=[] if qualified else ["held_out_no_improvement"],
                coverage=coverage, train_windows=len(train), holdout_days=len({w["day"] for w in holdout}),
                holdout_start=min(w["day"] for w in holdout),
                old=baseline,shadow=shadow, coefficients={k:best[k] for k in fields} if qualified else None,
                equipment=[model.get("version"), *latest],
                parameter_support=thermal_parameter_support(thermal,train,holdout,fields,blockers))


def evaluate_solar(windows, model, commissioning=SOLAR_COMMISSIONING_COEFFICIENT):
    windows = [w for w in windows if w["sun"]>0.05 and w["idle"]>=w["end"]-w["start"]]
    train, holdout = _split(windows)
    days = len({w["day"] for w in train})
    support=_coverage(holdout)
    result = dict(days=days,windows=len(train),holdout_days=support["days"],
                  holdout_windows=len(holdout),eligible_windows=len(windows),
                  eligible_days=len({w["day"] for w in windows}),
                  comfort_credit=False,model_certificate_validated=False)
    if days<3 or len(train)<12 or support["days"]<2 or len(holdout)<6:
        return dict(result,status="insufficient_data")
    coefficient = min((.025*i for i in range(33)),key=lambda c:_score(train,model,c)["mae"])
    zero, previous, shadow = (_score(holdout,model,c) for c in (0.,commissioning,coefficient))
    qualified = (coefficient>0. and min(zero["mae"],previous["mae"])-shadow["mae"]>=
                 max(.005,.1*min(zero["mae"],previous["mae"]))
                 and shadow["p95"]<=min(zero["p95"],previous["p95"])
                 and abs(shadow["bias"])<=min(abs(zero["bias"]),abs(previous["bias"])))
    return dict(result,status="holdout_passed" if qualified else "holdout_rejected",coefficient=coefficient,
                zero=zero,commissioning=previous,shadow=shadow,
                training_until=max(w["end"] for w in train),
                holdout_start=min(w["start"] for w in holdout),
                holdout_end=max(w["end"] for w in holdout))


def solar_dayparts(windows,model,tz):
    """Sensitivity by local time, observed on idle intervals only. No control credit."""
    groups={}
    if any(number(model.get(k)) is None for k in FIT_FIELDS):
        return groups
    for w in windows:
        if (w["sun"]<=.05 or w["idle"]<w["end"]-w["start"] or w.get("fit_only")
                or w.get("return_conditioned") or w["end"]-w["start"]<900):
            continue
        at=datetime.fromtimestamp((w["start"]+w["end"])/2,tz)
        period="morning" if at.hour<11 else "midday" if at.hour<14 else "afternoon"
        bucket=groups.setdefault(period,[])
        # Observed room warming left after measured heating, losses and floor
        # inertia. The residual alone cannot establish causation.
        bucket.append(-_errors([w],model)[0]*3600/(w["end"]-w["start"]))
    return {k:dict(n=len(v),median_residual_c_h=round(median(v),4)) for k,v in groups.items()}


def solar_evidence(windows, identity, model, commissioning):
    # Input windows remain internally consistent and physically qualified.
    # Rescore same-equipment observations with the current thermal model
    # rather than losing already collected sun every time floor_air changes.
    same_equipment = (w for w in windows if w["equipment"][1:] == identity[1:])
    return dict(evaluate_solar(same_equipment,model,commissioning),identity=identity)


def solar_weather_evidence(stamp, tz, weather, issue, geometry, current_state=None):
    """Separate issue-time hourly predictor from current provider estimate.

    Neither cloud estimate is a physical irradiance measurement. The current
    estimate is diagnostics only; do not substitute it into frozen forecasts.
    """
    result=dict(forecast_factor=None,forecast_basis="unknown",current_factor=None,
                current_basis="unknown",current_cloud=None,forecast_cloud=None)
    if not geometry:
        return result
    when=datetime.fromtimestamp(stamp,tz)
    day=((geometry or {}).get("days") or {}).get(when.date().isoformat()) or {}
    latitude=number((geometry or {}).get("latitude"))
    sunrise,sunset,noon,declination=(number(day.get(k)) for k in
                                     ("sunrise","sunset","noon","declination"))
    if (latitude is None or not -90<=latitude<=90 or None in (sunrise,sunset,noon,declination)
            or not sunrise<noon<sunset or not -90<=declination<=90):
        return result
    sun=daylight(when,geometry)
    def factor(condition,cloud):
        if cloud is not None and 0<=cloud<=100:
            return sun*weather_factor(condition,cloud),"cloud_coverage"
        if condition in ("sunny","clear","clear-night","partlycloudy","cloudy","rainy","pouring","snowy"):
            return sun*weather_factor(condition,None),"condition"
        return (0.,"astronomical_night") if sun==0. else (None,"unknown")
    if sun == 0.:
        result.update(forecast_factor=0., forecast_basis="astronomical_night")
    if weather and issue is not None and 0<=stamp-issue<=MAX_WEATHER_AGE and sun > 0.:
        current=next((r for r in reversed(weather) if 0<=stamp-r["ts"]<3600),None)
        if current is not None:
            cloud=number(current.get("cloud_coverage"))
            result["forecast_factor"],result["forecast_basis"]=factor(current.get("condition"),cloud)
            result["forecast_cloud"]=cloud if cloud is not None and 0<=cloud<=100 else None
    if isinstance(current_state,dict) and current_state.get("state") not in (None,"unknown","unavailable"):
        try:
            at=datetime.fromisoformat(current_state.get("last_reported") or current_state["last_updated"])
            age=stamp-at.timestamp() if at.tzinfo is not None else math.inf
        except (KeyError,ValueError,TypeError,OverflowError):
            age=math.inf
        if 0<=age<=MAX_WEATHER_AGE:
            cloud=number((current_state.get("attributes") or {}).get("cloud_coverage"))
            result["current_factor"],result["current_basis"]=factor(current_state.get("state"),cloud)
            result["current_cloud"]=cloud if cloud is not None and 0<=cloud<=100 else None
    return result


def solar_context_at(stamp, tz, weather, issue, geometry):
    return solar_weather_evidence(stamp,tz,weather,issue,geometry)["forecast_factor"]


def prospective_gate(rows, *, issued_at, now, observation_days=None):
    blockers, results = [], {}
    if observation_days is None:
        observation_days = {r["day"] for r in rows if r.get("valid") and issued_at<=r["start"]<=r["end"]<=now}
    if now-issued_at<14*86400 or len(set(observation_days))<14:
        blockers.append("prospective_14_days")
    used_days = set()
    for h,count,days in ((1,12,3),(3,6,2),(6,1,1)):
        qualifying, end = [], issued_at
        for row in sorted(rows,key=lambda r:r["start"]):
            if (row["horizon"]==h and row.get("valid") and row["start"]>=end
                    and all(number(row.get(key)) is not None for key in ("old_error","shadow_error"))
                    and row["end"]<=now):
                qualifying.append(row)
                end=row["end"]
        day_count = len({r["day"] for r in qualifying})
        used_days.update(r["day"] for r in qualifying)
        old, shadow=(_metrics([r[k] for r in qualifying]) for k in ("old_error","shadow_error"))
        groups = {}
        for row in qualifying:
            for group in row.get("categories",()):
                groups.setdefault(group,[]).append(row)
        results[str(h)]=dict(old=old,shadow=shadow,days=day_count,
            strata={name:{key:_metrics([row[key] for row in group]) for key in ("old_error","shadow_error")}
                    for name,group in groups.items()},
            energy_error=_metrics([r["energy_error"] for r in qualifying if "energy_error" in r]),
            planned_minutes=sum(r.get("planned_minutes",0) for r in qualifying),
            measured_minutes=sum(r.get("actual_minutes",0) for r in qualifying),
            upper_risk_events=sum(r.get("upper_risk",0)>0 for r in qualifying),
            comfort_deficit_events=sum(r.get("comfort_deficit",0)>0 for r in qualifying),
            after_stop_peak_shift=_metrics([r["peak_delta"] for r in groups.get("after_stop",[])
                                           if "peak_delta" in r]))
        if any(r.get("guard_ok") is not True for r in qualifying):
            blockers.append(f"comfort_or_upper_risk_{h}h")
        if (len(qualifying)<count or day_count<days or not old["mae"]
                or shadow["mae"]>(.9 if h in (1,3) else 1.)*old["mae"]
                or shadow["p95"]>old["p95"]):
            blockers.append(f"prospective_{h}h")
        # Require evidence for every constrained category; empty strata are unknown.
        if h in (1,3):
            for group in ("night_idle","cold_or_constrained","heating","after_stop"):
                subset=[r for r in qualifying if group in r.get("categories",())]
                if (not subset or not all(r.get("guard_ok") is True for r in subset)
                        or sum(abs(r["shadow_error"]) for r in subset)>sum(abs(r["old_error"]) for r in subset)):
                    blockers.append(f"{group}_{h}h")
    if len(used_days)<5:
        blockers.append("prospective_5_days")
    return dict(evidence_passed=not blockers,promotion_allowed=False,blockers=blockers,metrics=results)


def review_limits(active, proposed, daily_baseline, *, manual_approval=False, evidence=False,
                  degraded=True, already_applied=False):
    """Check hypothetical deltas for a future review. Always non-actuating."""
    keys_ok = proposed and set(proposed)<=set(FIT_FIELDS) and all(
        (value := number(proposed[k])) is not None and not isinstance(proposed[k],bool)
        and BOUNDS[k][0]<=value<=BOUNDS[k][1] and abs(value-active[k])<=.01*abs(active[k])+1e-12
        and abs(value-daily_baseline[k])<=.02*abs(daily_baseline[k])+1e-12
        for k in proposed)
    return dict(review_eligible=bool(keys_ok and manual_approval and evidence and not degraded
                                    and not already_applied),promotion_allowed=False)


def _encode(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def load_evidence(path):
    with Path(path).open("rb") as stream:
        data=stream.read(MAX_BYTES+1)
    if len(data)>MAX_BYTES:
        raise ValueError("adaptive evidence exceeds size limit")
    record=json.loads(data)
    if not isinstance(record,dict) or record.get("schema")!=SCHEMA or "payload" not in record:
        raise ValueError("unknown adaptive evidence schema")
    payload=record["payload"]
    if (not isinstance(payload,dict) or record.get("sha256")!=sha256(_encode(payload)).hexdigest()
            or not all(isinstance(payload.get(key),list) for key in ("windows","forecasts","comparisons"))
            or not isinstance(payload.get("report"),dict)):
        raise ValueError("invalid adaptive evidence checksum or payload")
    return payload


def save_evidence(path, payload):
    path=Path(path)
    raw=_encode(dict(schema=SCHEMA,sha256=sha256(_encode(payload)).hexdigest(),payload=payload))
    if len(raw)>MAX_BYTES:
        raise ValueError("adaptive evidence exceeds size limit")
    temporary=None
    try:
        with NamedTemporaryFile(dir=path.parent,prefix=path.name+".",delete=False) as stream:
            temporary=Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,path)
        temporary=None
        fd=os.open(path.parent,os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def solar_nominal_settings(settings):
    """Conditional prediction only; never pass this copy to the planner."""
    environment=settings.get("environment") or {}
    solar=environment.get("solar") or {}
    if solar.get("control_no_sun") is not True or solar.get("validated") is not True:
        return None
    return {**settings,"environment":{**environment,"solar":{**solar,"control_no_sun":False}}}


def project_solar_nominal(now, room, floor, outside, fire, weather, settings, forecast, model):
    """One linear rollout on the exact selected plan, not another search."""
    nominal=solar_nominal_settings(settings)
    if nominal is None or not weather:
        return None
    rows=forecast.get("_calculation_curve") or forecast.get("curve") or []
    if not rows:
        return None
    start=now.timestamp()
    cursor=start
    segments=sorted((s for row in rows for s in row.get("heat_segments",[])),
                    key=lambda s:s["start"])
    if any(number(s.get("power_kw")) is None or not 0<=s["power_kw"]<=10.5
           or not s["start"]<s["end"] for s in segments) or any(
               a["end"]>b["start"]+.001 for a,b in zip(segments,segments[1:])):
        return None
    index=0
    fine=[];public=[]
    for row in rows:
        for point in row.get("_fine",[row]):
            end=point["ts"]
            if not 0<end-cursor<=301 or end>start+48*3600+.001:
                return None  # do not pretend coarse or incomplete control traces are exact
            while cursor<end-.001:
                while index<len(segments) and segments[index]["end"]<=cursor+.001:
                    index+=1
                active=segments[index] if index<len(segments) else None
                kw=0.;stop=end
                if active:
                    if active["start"]<=cursor+.001:
                        kw=active["power_kw"];stop=min(stop,active["end"])
                    else:
                        stop=min(stop,active["start"])
                when=datetime.fromtimestamp(cursor,now.tzinfo)
                room,floor=forecast_step(room,floor,outdoor_at(weather,when,outside),kw,
                    fire*math.exp(-(cursor-start)/7200),model,(stop-cursor)/3600,
                    when,weather,nominal)
                cursor=stop
            cursor=end
            fine.append({**point,"temperature":room})
        if not fine or abs(fine[-1]["ts"]-row["ts"])>.001:
            return None
        if row["ts"]<=start+86400+.001:
            public.append(dict(ts=row["ts"],temperature=round(room,2),
                               no_sun_temperature=row["temperature"],weather_known=row.get("weather_known")))
    return dict(fine=fine,curve=public)


def solar_preview(now, room, floor, outside, fire, weather, issue, settings, forecast, model):
    """Uncalibrated advisory only. Never freeze as validated or use for commands."""
    start=now.timestamp()
    environment=settings.get("environment") or {}
    geometry=environment.get("astronomy")
    if (issue is None or not 0<=start-issue<=MAX_WEATHER_AGE or not geometry
            or not any(start-3600<r["ts"]<start+86400 and
                daylight(datetime.fromtimestamp(max(start,r["ts"])+900,now.tzinfo), geometry)
                *weather_factor(r.get("condition"),r.get("cloud_coverage"))>.05 for r in weather)):
        return None
    solar=environment.get("solar") or {}
    risk=number(solar.get("risk_coefficient"))
    coefficient=risk if risk is not None and 0<risk<=.8 else SOLAR_COMMISSIONING_COEFFICIENT
    provisional={**settings,"environment":{**environment,"solar":{**solar,"validated":True,
        "control_no_sun":True,"coefficient":coefficient}}}
    projection=project_solar_nominal(now,room,floor,outside,fire,weather,provisional,forecast,model)
    if not projection or not projection["curve"]:
        return None
    curve=projection["curve"]
    peak=max(curve,key=lambda row:row["temperature"]-row["no_sun_temperature"])
    delta=round(peak["temperature"]-peak["no_sun_temperature"],2)
    return dict(peak_delta_c=delta,peak_at=peak["ts"],
                basis="held_out_risk_candidate" if risk==coefficient else "commissioning_estimate") if delta>0 else None


def freeze_forecast(now, room, floor, outside, fire, weather, issue, settings, forecast, model,
                    candidate, epoch):
    """Capture immutable issue-time inputs and the original predictions."""
    start = now.timestamp()
    if not weather or issue is None or not 0<=start-issue<=MAX_WEATHER_AGE:
        return None
    end = start+21600
    relevant = sorted((dict(r) for r in weather if start-3600 < r["ts"] <= end),key=lambda r:r["ts"])
    known = start
    for row in relevant:
        if row["ts"]>known:
            break
        known=max(known,row["ts"]+3600)
    fine = [point for row in forecast.get("_calculation_curve", forecast["curve"])
            for point in row.get("_fine",[row])]
    nominal_settings=solar_nominal_settings(settings)
    if nominal_settings is not None:
        # Monitor the actually issued advisory nominal, never label a
        # no-sun control forecast as a credited prediction.
        fine=forecast.get("_solar_nominal_fine") or []
        if not fine:
            return None
        settings=nominal_settings
    points = {}
    for horizon in (1,3,6):
        due = start+3600*horizon
        point = next((r for r in fine if r["ts"]>=due-.001),None)
        if (point is None or point["ts"]>due+60 or not relevant or relevant[0]["ts"]>start
                or known<point["ts"]):
            continue
        at = datetime.fromtimestamp(point["ts"]-.001,now.tzinfo)
        _, low, high, zone = comfort_at(at,settings)
        points[str(horizon)] = [point["ts"],point["temperature"],
                point.get("upper_temperature",point["temperature"]),low,high,zone]
    if not points:
        return None
    last = min(max(p[0] for p in points.values())+REPORT_ALIGNMENT_SECONDS,known,fine[-1]["ts"])
    segments = [[max(start,s["start"]),min(last,s["end"]),s["power_kw"]]
                for s in forecast.get("heat_segments",[]) if s["end"]>start and s["start"]<last]
    climate = {k:settings[k] for k in ("environment","thermal_model_version","modulation_return_offset","fire_upper_delta") if k in settings}
    # Forecast/reference settings are immutable to the controller after issue.
    # Round-trip the small selected fields to keep the sidecar independent.
    climate = json.loads(_encode(climate))
    guards = []
    for point in fine:
        if start<point["ts"]<=min(last,start+10860+REPORT_ALIGNMENT_SECONDS):
            at=datetime.fromtimestamp(point["ts"]-.001,now.tzinfo)
            _,low,high,_=comfort_at(at,settings)
            guards.append([point["ts"],point["temperature"],point.get("upper_temperature"),low,high])
    return dict(start=start, issue_at=issue, provider="heating_weather_forecast",
                report_alignment_seconds=REPORT_ALIGNMENT_SECONDS,
                comfort_profile={k:settings[k] for k in ("target","lower","upper","night_target",
                    "night_lower","night_upper","sleep_start","sleep_end") if k in settings},
                weather=relevant, weather_known_until=known,
                room=room,floor=floor,outside=outside,fire=fire, settings=climate,
                model=dict(model),candidate=candidate,epoch=epoch,points=points,
                power_upper_kw=forecast_upper_power(settings.get("modulation_profile")),
                power_upper_is_certified=certified_upper_power(settings.get("modulation_profile")) is not None,
                segments=segments,guards=guards,identity=[epoch,"Вітальня",model.get("version"),
                    settings.get("equipment_version"),(settings.get("modulation_profile") or {}).get("physical_mode")])


def _frozen_predictions(snapshot, tz, finish, *, evaluated_targets=()):
    start, segments = snapshot["start"], snapshot["segments"]
    weather, settings = snapshot["weather"], snapshot["settings"]
    horizon_targets = {v[0] for v in snapshot["points"].values() if v[0]<=finish}
    horizon_targets.update(t for t in evaluated_targets if start<t<=finish)
    guard_targets = {v[0] for v in snapshot.get("guards",()) if v[0]<=finish}
    boundaries = sorted({start,finish,*horizon_targets,*guard_targets,
                         *(start+i*300 for i in range(1,math.ceil((finish-start)/300))),
                         *(t for a,b,_ in segments for t in (a,b) if start<t<finish)})
    room, floor = snapshot["room"], snapshot["floor"]
    states = [(room,floor),(room,floor)]
    models = (snapshot["model"],{**snapshot["model"],**(snapshot["candidate"] or {}).get("coefficients",{})})
    predictions, peaks = {}, [room,room]
    profile=(snapshot["candidate"] or {}).get("power_profile")
    solar_candidate=number((snapshot["candidate"] or {}).get("solar_coefficient"))
    candidate_settings=settings
    if solar_candidate is not None:
        # Shadow calculation only: do not modify the immutable issue snapshot.
        environment=settings.get("environment") or {}
        solar=environment.get("solar") or {}
        candidate_settings={**settings,"environment":{**environment,
            "solar":{**solar,"validated":True,"coefficient":solar_candidate}}}
    prior_upper=number(snapshot.get("power_upper_kw"))
    next_upper=certified_upper_power(profile) if profile else prior_upper
    fire_upper=settings.get("fire_upper_delta",snapshot["fire"])
    risk=prior_upper is not None or next_upper is not None or fire_upper>snapshot["fire"]
    upper_states=[(room,floor),(room,floor)]
    upper_peaks=[room,room]
    storage_ok=True
    for a,b in zip(boundaries,boundaries[1:]):
        when = datetime.fromtimestamp(a,tz)
        segment=next((kw for lo,hi,kw in segments if lo<=a and b<=hi),None)
        kw=segment if segment is not None else 0.
        decay = math.exp(-(a-start)/7200)
        fire = snapshot["fire"]*decay
        outside = outdoor_at(weather,when,snapshot["outside"])
        for i,(model, (r,f)) in enumerate(zip(models,states)):
            power=(modulation_power(f,profile,ahead_minutes=(a-start)/60,
                    return_offset=settings.get("modulation_return_offset",0.))
                   if i==1 and profile and segment is not None else kw)
            context=candidate_settings if i==1 else settings
            states[i] = forecast_step(r,f,outside,power,fire,model,(b-a)/3600,when,weather,context)
            peaks[i] = max(peaks[i],states[i][0])
            if risk:
                bound=(prior_upper,next_upper)[i]
                upper_kw=max(power,bound) if segment is not None and bound is not None else power
                ur,uf=upper_states[i]
                upper_states[i]=forecast_step(ur,uf,outside,upper_kw,fire_upper*decay,model,(b-a)/3600,
                                              when,weather,context,upper=True)
                upper_peaks[i]=max(upper_peaks[i],upper_states[i][0])
                if i==1 and segment is not None and upper_states[i][1]>50:
                    storage_ok=False
        if b in horizon_targets or b in guard_targets:
            nominal=(states[1][0]-states[0][0],peaks[1]-peaks[0])
            predictions[b]=(nominal+(max(0.,upper_states[1][0]-upper_states[0][0],
                                      upper_peaks[1]-upper_peaks[0]),storage_ok) if risk else nominal)
    return predictions


def _aligned_forecast_point(snapshot, horizon, at, tz):
    """Evaluate the issue-time trajectory at a real report, never interpolate the measurement."""
    due,old,upper,low,high,zone = snapshot["points"][horizon]
    if at==due:
        return due,old,upper,low,high,zone
    if not snapshot.get("report_alignment_seconds") or horizon not in ("1","3"):
        return None
    guards=snapshot.get("guards",())
    if not guards or not snapshot["start"]<at<=snapshot["weather_known_until"]:
        return None
    times=[g[0] for g in guards]
    index=bisect_left(times,at)
    if index>=len(guards) or index==0:
        return None
    a,b=guards[index-1],guards[index]
    if not 0<b[0]-a[0]<=301 or a[2] is None or b[2] is None:
        return None
    fraction=(at-a[0])/(b[0]-a[0])
    # Only the already issued model curve is interpolated; the physical report
    # remains untouched. Retain a conservative upper envelope of the bracket.
    nominal=a[1]+fraction*(b[1]-a[1])
    upper=max(a[2],b[2])
    _,low,high,zone=comfort_at(datetime.fromtimestamp(at-.001,tz),snapshot["comfort_profile"])
    return at,nominal,upper,low,high,zone


def _command_follows_plan(rows,times,start,end,segments):
    """Independent command chronology, not measured watts, proves execution.

    Zero duty during an established request is a real KWS observation. A
    missing command timestamp or unobserved generation cannot establish it.
    """
    spans=_spans(rows,times,start,end)
    if spans is None:
        return False
    mismatch=covered=0.
    for a,b in spans:
        x,y=a["ts"],b["ts"]
        first,last=a.get("heating_requested"),b.get("heating_requested")
        before,after=number(a.get("command_at")),number(b.get("command_at"))
        if (a.get("command_confirmed") is not True or b.get("command_confirmed") is not True
                or not isinstance(first,bool) or not isinstance(last,bool) or before is None or after is None
                or before>x or after>y or not 0<y-x<=600):
            return False
        if first==last:
            if before!=after:return False
            pieces=((x,y,first),)
        elif x<after<=y and before<after:
            pieces=((x,after,first),(after,y,last))
        else:
            return False
        for lo,hi,active in pieces:
            lo,hi=max(start,lo),min(end,hi)
            if hi<=lo:continue
            duration=hi-lo
            planned=sum(max(0.,min(hi,b)-max(lo,a)) for a,b,_ in segments)
            mismatch+=abs(duration-planned) if active else planned
            covered+=duration
    return abs(covered-(end-start))<.01 and mismatch<=120.


def qualify_frozen(snapshot, rows, tz):
    """Evaluate the frozen plan against qualified reports and measured execution."""
    times = [r["ts"] for r in rows]
    start = snapshot["start"]
    if (not times or not 0<=start-snapshot["issue_at"]<=MAX_WEATHER_AGE
            or any(a>=b for a,b in zip(times,times[1:]))):
        return []
    checks = []
    for horizon,(due,old,upper,low,high,zone) in snapshot["points"].items():
        alignment=(min(REPORT_ALIGNMENT_SECONDS,snapshot.get("report_alignment_seconds",0))
                   if horizon in ("1","3") else 0)
        tolerance=alignment or 60
        if due>snapshot["weather_known_until"] or (not alignment and due>times[-1]):
            continue
        candidates = ((at,r) for r in rows[bisect_left(times,due-max(300,tolerance)):
                                           bisect_right(times,due+tolerance+300)]
                      if (at:=report_time(r)) is not None and abs(at-due)<=tolerance)
        aligned=[]
        for at,row in candidates:
            point=_aligned_forecast_point(snapshot,horizon,at,tz) if alignment else (due,old,upper,low,high,zone)
            if point is not None and point[0]<=times[-1]:
                aligned.append((abs(at-due),at,row,point))
        chosen=min(aligned,key=lambda item:(item[0],item[1]),default=None)
        if chosen is None:
            continue
        _,at,row,point=chosen
        due,old,upper,low,high,zone=point
        steps,reasons = _continuous(rows,times,start,due,tuple(snapshot["identity"]))
        reasons |= row_reasons(row, strict=True)
        command_verified=(not reasons and _command_follows_plan(rows,times,start,due,snapshot["segments"]))
        actual_kwh = sum(seconds*kw/3600 for seconds,_,kw,_,_ in steps if kw is not None)
        planned_kwh = sum(max(0.,min(due,b)-a)*kw/3600 for a,b,kw in snapshot["segments"])
        planned_minutes = sum(max(0.,min(due,b)-a)/60 for a,b,_ in snapshot["segments"])
        actual_minutes = sum(seconds/60 for seconds,_,kw,_,_ in steps if kw is not None and kw>=1.5)
        if abs(actual_kwh-planned_kwh)>max(.05,planned_kwh*.05) or abs(actual_minutes-planned_minutes)>5:
            reasons.add("plan_execution_mismatch")
        # Execution timing matters even when aggregate energy happens to agree.
        cursor=start
        for seconds,_,kw,_,_ in steps:
            right=cursor+seconds
            planned=sum(max(0.,min(right,b)-max(cursor,a)) for a,b,_ in snapshot["segments"])
            if kw is None or (planned if kw<1.5 else seconds-planned)>60:
                reasons.add("execution_timing_mismatch")
                break
            cursor=right
        check=(int(horizon), due, old, upper, low, high, zone, row["room"], sorted(reasons),
               planned_kwh,actual_kwh,planned_minutes,actual_minutes)
        meta={}
        if command_verified:
            meta["command_verified"]=True
        solar=(snapshot.get("settings",{}).get("environment",{}).get("solar") or {})
        # Store the distinct evidence at observation time; legacy checks
        # cannot acquire this qualification retrospectively by default.
        if (number(solar.get("risk_coefficient")) is not None and horizon in ("1","3")
                and not reasons.difference({"unexplained_gain"}) and planned_kwh==0.
                and actual_minutes==0 and steps and
                all(number(kw) is not None and 0<=kw<=.05 and number(factor) is not None
                    and 0<=factor<=1. for _,_,kw,factor,_ in steps)
                and sum(s[0]*s[3] for s in steps)>.05*(due-start)):
            meta["solar_idle_qualified"]=True
        if meta:
            check+=(meta,)
        checks.append(check)
    return checks


def compare_frozen(snapshot, rows, tz):
    return score_frozen(snapshot, qualify_frozen(snapshot,rows,tz), tz)


def score_frozen(snapshot, checks, tz):
    if not checks:
        return []
    start = snapshot["start"]
    predictions = (_frozen_predictions(snapshot,tz,max(check[1] for check in checks),
                                      evaluated_targets=[check[1] for check in checks])
                   if snapshot["candidate"] else {})
    results=[]
    power_candidate=(snapshot.get("candidate") or {}).get("power_profile")
    for h,due,old,upper,low,high,zone,actual,reasons,plan_kwh,actual_kwh,plan_min,actual_min,*extra in checks:
        reasons=set(reasons)
        if power_candidate or (snapshot.get("power_upper_kw") is not None
                               and snapshot.get("power_upper_is_certified",True) and not snapshot.get("candidate")):
            if extra and extra[0].get("command_verified") is True:
                reasons.difference_update(("plan_execution_mismatch","execution_timing_mismatch"))
            else:
                reasons.add("independent_command_evidence_required")
        change=predictions.get(due,(0.,0.))
        delta,peak_delta=change[:2]
        upper_change=max(change[:3])
        storage_ok=len(change)<4 or change[3]
        guards = [g for g in snapshot.get("guards",()) if g[0]<=due]
        if (guards and guards[-1][0]<due and snapshot.get("report_alignment_seconds")
                and h in (1,3) and _aligned_forecast_point(snapshot,str(h),due,tz) is not None):
            guards.append([due,old,upper,low,high])
        trajectory_ok = bool(guards and guards[-1][0]==due
            and all(0<b-a<=301 for a,b in zip([start]+[g[0] for g in guards], [g[0] for g in guards])))
        if trajectory_ok and predictions:
            trajectory_ok=all(high_risk is not None and (len(predictions[t])<4 or predictions[t][3])
                and max(0.,high_risk+max(predictions[t][:3])-hi)<=max(0.,high_risk-hi)
                and max(0.,lo-(nom+predictions[t][0]))<=max(0.,lo-nom)
                for t,nom,high_risk,lo,hi in guards)
        shadow = old+delta
        categories=[]
        if zone=="Сон" and actual_min==0:
            categories.append("night_idle")
        if snapshot["outside"]<=0:
            categories.append("cold_or_constrained")
        if actual_min:
            categories.append("heating")
        if (actual_min and snapshot["segments"] and
                not any(a<due<=b for a,b,_ in snapshot["segments"])):
            categories.append("after_stop")
        outside=snapshot["outside"]
        stratum=":".join((zone,str(math.floor(outside/4)), "heat" if actual_min else "idle",
                         "after_stop" if "after_stop" in categories else "steady"))
        # Count measured violations only in qualified, executed plans. A model
        # can miss the violation itself, so its prediction is no extra veto.
        violation=actual>high+.1 or actual<low-.1
        results.append(dict(start=start,end=due,day=_local_day(start,tz),horizon=h,
            old_error=old-actual,shadow_error=shadow-actual,valid=not reasons,reasons=sorted(reasons),
            trajectory_guard_ok=trajectory_ok,stratum=stratum,violation=violation,
            guard_ok=(storage_ok and max(0.,upper+upper_change-high)<=max(0.,upper-high) and
                      max(0.,low-shadow)<=max(0.,low-old)),
            categories=categories,planned_kwh=plan_kwh,actual_kwh=actual_kwh,
            energy_error=actual_kwh-plan_kwh,planned_minutes=plan_min,actual_minutes=actual_min,
            upper_risk=max(0.,upper+upper_change-high),comfort_deficit=max(0.,low-shadow),
            peak_delta=peak_delta))
    return results




def independent_checks(rows, horizon):
    end=-math.inf
    for row in sorted(rows,key=lambda r:(r["end"],r["start"])):
        if (row["horizon"]==horizon and row.get("valid") is True and row["start"]>end
                and all(number(row.get(k)) is not None for k in ("old_error","shadow_error"))):
            yield row
            end=row["end"]


def solar_prospective_evidence(certificate, archive, model, tz):
    """Paired issue-time solar shadow; no command or comfort credit is granted.

    Only observations issued AFTER the fixed candidate was stored qualify.
    Existing risk bounds, real independent reports and measured idle inputs
    are mandatory. Never reuse the coefficient-fitting holdout as this test.
    """
    coefficient=number(certificate.get("coefficient"))
    monitoring=certificate.get("comfort_credit") is True
    if certificate.get("nominal_revoked_at") is not None and not monitoring:
        return dict(status="rejected",reason="nominal_revoked",metrics={},comfort_credit=False)
    stored=number(certificate.get("nominal_at" if monitoring else "stored_at"))
    identity=certificate.get("identity")
    if (coefficient is None or not 0<coefficient<=.8 or stored is None
            or not isinstance(identity,list) or len(identity)!=3):
        return dict(status="no_candidate",metrics={},comfort_credit=False)
    scored=[]
    for item in archive:
        snapshot=item["snapshot"]
        start=snapshot["start"]
        climate=snapshot.get("settings") or {}
        solar=(climate.get("environment") or {}).get("solar") or {}
        if (start<stored or snapshot.get("model")!=model or snapshot.get("identity",[])[2:]!=identity
                or solar.get("risk_coefficient")!=coefficient
                or bool(solar.get("validated"))!=monitoring
                or monitoring and solar.get("coefficient")!=coefficient):
            continue
        checks=[r for r in item["checks"] if r[0] in (1,3) and len(r)>13
                and r[13].get("solar_idle_qualified") is True and not set(r[8]).difference({"unexplained_gain"})]
        if not checks:
            continue
        proposed={**snapshot,"candidate":{"solar_coefficient":0. if monitoring else coefficient}}
        deltas=_frozen_predictions(proposed,tz,max(r[1] for r in checks),
                                   evaluated_targets=[r[1] for r in checks])
        for check in checks:
            h,due,old,upper,low,high,zone,actual,*_=check
            if due<=start or due>snapshot["weather_known_until"] or due not in deltas:
                continue
            guards=[g for g in snapshot.get("guards",()) if g[0]<=due]
            if guards and guards[-1][0]<due:
                guards.append([due,old,upper,low,high])
            guarded=bool(guards and guards[-1][0]==due and
                all(0<b-a<=301 for a,b in zip([start]+[g[0] for g in guards],[g[0] for g in guards])))
            # The candidate nominal trajectory must stay inside the already
            # issued upper risk envelope and not worsen a lower-bound deficit.
            guarded=guarded and all(t in deltas and bound is not None
                and nominal+deltas[t][0]<=bound+1e-6
                and max(0.,lo-nominal-deltas[t][0])<=max(0.,lo-nominal)+1e-6
                for t,nominal,bound,lo,_ in guards)
            delta=deltas[due][0]
            scored.append(dict(start=start,end=due,day=_local_day(start,tz),horizon=h,
                old_error=old-actual,shadow_error=old+delta-actual,valid=True,
                guard_ok=guarded,comfort_miss=bool(monitoring and actual<low-.2
                    and old>=low-.1 and old+delta<low-.1)))
    metrics={}
    status="stable" if monitoring else "passed"
    rollback_reason=None
    for horizon,minimum,days in ((1,12,3),(3,6,2)):
        cohort=list(independent_checks(scored,horizon))
        old,new=(_metrics([r[key] for r in cohort]) for key in ("old_error","shadow_error"))
        count_days=len({r["day"] for r in cohort})
        metrics[str(horizon)]=dict(old=old,new=new,days=count_days,
            guard_failures=sum(not r["guard_ok"] for r in cohort))
        misses=[r for r in cohort if r["comfort_miss"]]
        metrics[str(horizon)]["comfort_misses"]=len(misses)
        if monitoring and len({r["day"] for r in misses})>=2:
            status="rollback_required";rollback_reason="measured_comfort_deficit"
        elif len(cohort)<minimum or count_days<days:
            if status not in ("rejected","rollback_required"):
                status="monitoring" if monitoring else "insufficient_data"
        elif monitoring:
            # Here old is the actually issued credited forecast, new is
            # its zero-credit counterfactual; do not use pre-activation checks.
            if (old["mae"]-new["mae"]>=max(.02,.1*new["mae"])
                    or old["p95"]-new["p95"]>.10 or old["bias"]-new["bias"]>.15 and old["bias"]>.15):
                status="rollback_required";rollback_reason=rollback_reason or "forecast_quality_regression"
        elif (old["mae"]-new["mae"]<max(.005,.1*old["mae"]) or new["p95"]>old["p95"]
                or abs(new["bias"])>abs(old["bias"]) or any(not r["guard_ok"] for r in cohort)):
            status="rejected"
    return dict(status=status,metrics=metrics,coefficient=coefficient,
                issued_after=stored,comfort_credit=monitoring,rollback_reason=rollback_reason,
                identity=identity)


def promotion_evidence(rows):
    """Both physical horizons and all available guarded trajectories must pass."""
    metrics, strata = {}, {}
    for horizon,minimum,days in ((1,12,3),(3,6,2)):
        qualified=list(independent_checks(rows,horizon))
        if len(qualified)<minimum or len({r["day"] for r in qualified})<days:
            return dict(status="insufficient_data",reason=f"holdout_{horizon}h",metrics=metrics)
        old,new=(_metrics([r[key] for r in qualified]) for key in ("old_error","shadow_error"))
        metrics[str(horizon)]={"old":old,"new":new}
        if (not old["mae"] or new["mae"]>.98*old["mae"] or new["p95"]>old["p95"] or abs(new["bias"])>abs(old["bias"])
                or any(r.get("guard_ok") is not True or r.get("trajectory_guard_ok",True) is not True
                       for r in qualified)):
            return dict(status="rejected",reason=f"quality_{horizon}h",metrics=metrics)
        for group in {r["stratum"] for r in qualified}:
            members=[r for r in qualified if r["stratum"]==group]
            strata[f"{horizon}:{group}"]=dict(mae=_metrics([r["old_error"] for r in members])["mae"],
                                             violation=any(r["violation"] for r in members))
    return dict(status="accepted",metrics=metrics,strata=strata)


def qualify_power_candidate(context, archive, model, tz, evidence_after=0.):
    mode=context.get("mode")
    equipment=context.get("equipment")
    candidate=((context.get("calibrations") or {}).get("candidates") or {}).get(mode) or {}
    if (mode not in ("fixed_3","fixed_6","fixed_9","auto") or
            candidate.get("physical_mode")!=mode or candidate.get("equipment_version")!=equipment or
            candidate.get("power_source")!="kws_phases" or candidate.get("electrical_validated") is not True or
            candidate.get("electrical_holdout_days",0)<2 or candidate.get("holdout_minutes",0)<60):
        return dict(status="insufficient_data",reason="independent_kws_electrical_holdout")
    rated=9. if mode=="auto" else float(mode[-1])
    observed=number(candidate.get("observed_upper_kw"))
    trained=number(candidate.get("training_until"))
    if observed is None or not 0<=observed<=10.5 or trained is None or trained<=0:
        return dict(status="rejected",reason="invalid_kws_calibration")
    profile=dict(candidate,validated=True,thermal_model_version=model.get("version"),
                 thermal_validation_status="passed",conservative_upper_kw=max(rated,observed))
    if not power_profile_valid(profile):
        return dict(status="rejected",reason="invalid_kws_forecast_profile")
    current=context.get("active") or {}
    if (current.get("physical_mode")==mode and current.get("equipment_version")==equipment and
            current.get("thermal_model_version")==model.get("version") and
            certified_upper_power(current)==profile["conservative_upper_kw"] and
            [(b.get("return_c"),b.get("power_kw")) for b in current.get("bands",())]==
            [(b.get("return_c"),b.get("power_kw")) for b in profile.get("bands",())]):
        return dict(status="collecting",reason="kws_profile_unchanged")
    scored=[r for item in archive if item["snapshot"]["model"]==model
            and item["snapshot"]["start"]>=max(trained,evidence_after)
            and item["snapshot"]["identity"][2:]==[model.get("version"),equipment,mode]
            for r in score_frozen(dict(item["snapshot"],candidate={"power_profile":profile}),
                                  [r for r in item["checks"] if r[0] in (1,3)],tz)]
    # An idle-only cohort cannot validate a power model. Each horizon needs
    # heating evidence on at least two independent days, including after-stop.
    for h in (1,3):
        heat=[r for r in independent_checks(scored,h) if r["planned_minutes"]>=10]
        if len({r["day"] for r in heat})<2 or not any("after_stop" in r["categories"] for r in heat):
            return dict(status="insufficient_data",reason=f"kws_heated_holdout_{h}h")
    gate=promotion_evidence(scored)
    if gate["status"]!="accepted":
        return dict(status=gate["status"],reason=gate.get("reason"),metrics=gate.get("metrics",{}))
    return dict(status="accepted",reason="kws_independent_thermal_holdout",profile=profile,
                gate=gate,fingerprint=sha256(_encode([profile,scored])).hexdigest())


def power_profile_valid(profile):
    if (not isinstance(profile,dict) or profile.get("electrical_validated") is not True or
            (number(profile.get("electrical_holdout_days")) or 0)<2 or
            (number(profile.get("holdout_minutes")) or 0)<60 or
            (number(profile.get("training_until")) or 0)<=0 or certified_upper_power(profile) is None):
        return False
    bands=profile.get("bands")
    if not isinstance(bands,list) or not 0<len(bands)<=33:
        return False
    previous=-math.inf
    for band in bands:
        if not isinstance(band,dict):return False
        at,kw=number(band.get("return_c")),number(band.get("power_kw"))
        if at is None or kw is None or not previous<at<=65 or not 0<=kw<=min(9.,profile["conservative_upper_kw"]):
            return False
        if profile.get("source_schema")=="kws_auto_v1":
            lo,hi=number(band.get("return_min")),number(band.get("return_max"))
            if lo is None or hi is None or not 0<=lo<65 or lo%2 or hi!=lo+2 or at!=lo+1:
                return False
        previous=at
    return True


def power_promotion_allowed(model, proposed, evidence, checkpoint, now, mode, equipment):
    return (model.get("validated") is True and power_profile_valid(proposed)
            and proposed.get("physical_mode")==mode and proposed.get("equipment_version")==equipment
            and proposed.get("thermal_model_version")==model.get("version")
            and proposed.get("electrical_validated") is True and proposed.get("thermal_validation_status")=="passed"
            and certified_upper_power(proposed) is not None and evidence.get("status")=="accepted"
            and checkpoint.get("promotion_day")!=now.date().isoformat()
            and now.timestamp()>=checkpoint.get("frozen_until",0))


def drift_totals(history, now, days):
    """Total relative travel per coefficient, including rolls back."""
    cutoff = now.timestamp() - days*86400
    totals = dict.fromkeys(FIT_FIELDS, 0.)
    for row in history:
        if not cutoff <= row["at"] <= now.timestamp():
            continue
        for key, (before, after) in row.get("changes", {}).items():
            if key in totals and number(before) and number(after) is not None:
                totals[key] += abs(after-before)/abs(before)
    return totals


def drift_ledger(state, stamp, event=None, *, reconcile_legacy=False):
    """Actual coefficient moves only; migration never backfills missing evidence."""
    saved = state.get("drift_ledger")
    rows = saved["events"] if saved is not None else state.get("changes_history", ())
    complete_from = saved["complete_from"] if saved is not None else stamp
    cutoff = stamp - 30*86400
    if saved is not None and reconcile_legacy:
        # Older native versions preserved this member but logged their own moves
        # only in changes_history. Merge at startup, not on each publication.
        def movement_key(row):
            return row["at"], tuple(sorted((k, tuple(v)) for k, v in row["changes"].items()))
        moves = {movement_key(r): r for r in rows if cutoff <= r["at"] <= stamp and r.get("changes")}
        for row in state.get("changes_history", ()):
            if cutoff <= row["at"] <= stamp and row.get("changes"):
                key = movement_key(row)
                if key not in moves:
                    moves[key] = row
                    # We know these retained moves, not whether the older
                    # capped history preserved every move during the downgrade.
                    complete_from = stamp
        rows = sorted(moves.values(), key=lambda row: row["at"])
        if event is not None and event.get("changes") and movement_key(event) in moves:
            event = None
    return dict(complete_from=complete_from, events=[
        {"at": r["at"], "changes": r["changes"]}
        for r in [*rows, *([event] if event else [])]
        if cutoff <= r["at"] <= stamp and r.get("changes")
    ])


def drift_checkpoint(state, model, stamp, event=None, *, reconcile_legacy=False):
    """Persist a native watermark so a code rollback cannot hide lost drift."""
    saved = state.get("drift_ledger") or {}
    ledger = drift_ledger(state, stamp, event, reconcile_legacy=reconcile_legacy)
    history = state.get("changes_history") or ()
    version = model.get("version")
    head = {"at": stamp, "identity": [state.get("generation", version), version,
                                      state.get("evidence_after", 0.)],
            "tail": sha256(_encode(event or history[-1])).hexdigest() if event or history else None}
    previous = saved.get("native_head")
    unknown = saved.get("uncertain_through")
    if reconcile_legacy and previous and previous["identity"] != head["identity"]:
        times = [number(row.get("at")) for row in history]
        ordered = bool(times and all(at is not None and at <= stamp for at in times)
                       and all(a <= b for a,b in zip(times,times[1:])))
        anchored = ordered and (times[0] < previous["at"] or
            (previous.get("tail") is not None and any(sha256(_encode(r)).hexdigest()==previous["tail"] for r in history))
            or (previous.get("tail") is None and len(history)<96 and stamp-previous["at"]<=30*86400))
        if anchored:
            ledger["complete_from"] = saved["complete_from"]
        else:
            # Any evicted prefix precedes the first retained event. With no
            # ordered history, use this observation as the conservative bound.
            unknown = max(times[0] if ordered else stamp, unknown or 0.)
            ledger["complete_from"] = max(ledger["complete_from"],unknown)
    if unknown is not None and stamp <= unknown+max(days for days,_ in DRIFT_LIMITS)*86400:
        ledger["uncertain_through"] = unknown
    ledger["native_head"] = head
    return ledger


def drift_history_hold_until(state, stamp):
    ledger = state.get("drift_ledger") or {}
    gap = number(ledger.get("uncertain_through"))
    if gap is None:
        return None
    deadline = gap+max(days for days,_ in DRIFT_LIMITS)*86400
    return deadline if stamp<=deadline else None


def model_drift_allowed(active, proposed, state, now):
    if any(k in FIT_FIELDS and active.get(k)!=v for k,v in proposed.items()) and drift_history_hold_until(state, now.timestamp()) is not None:
        return False
    events = drift_ledger(state, now.timestamp())["events"]
    for days, limit in DRIFT_LIMITS:
        totals = drift_totals(events, now, days)
        if any(totals[key]+abs(proposed[key]-active[key])/abs(active[key]) > limit+1e-12
               for key in proposed if key in totals and proposed[key]!=active[key]):
            return False
    return True


def promotion_allowed(active, fitted_base, proposed, evidence, state, now, *, legacy_day=None):
    if evidence.get("incremental"):
        marks=state.get("adaptive_watermarks") or {}
        watermarks=evidence.get("watermarks") or {}
        stamp=now.timestamp()
        return (active==fitted_base and active.get("validated") is True and bool(proposed)
                and evidence.get("status")=="accepted" and set(proposed)==set(watermarks)
                and stamp>=max(state.get("frozen_until",0), (state.get("last_incremental_at") or 0)+7200)
                and all(k in BASE_FIT_FIELDS and number(proposed[k]) is not None
                        and BOUNDS[k][0]<=proposed[k]<=BOUNDS[k][1]
                        and 0<abs(proposed[k]-active[k])<=.01*abs(active[k])+1e-12
                        and (number(marks.get(k)) or 0.)<watermarks[k]<=stamp for k in proposed)
                and model_drift_allowed(active,proposed,state,now))
    date=now.date().isoformat()
    baseline=(legacy_day or {}).get("baseline",active) if (legacy_day or {}).get("date")==date else active
    return (active==fitted_base and active.get("validated") is True and bool(proposed)
            and evidence.get("status")=="accepted"
            and any(proposed[k]!=active.get(k) for k in proposed)
            and state.get("promotion_day")!=date
            and now.timestamp()>=state.get("frozen_until",0)
            and all(k in FIT_FIELDS and not isinstance(proposed[k],bool) and number(proposed[k]) is not None
                    and BOUNDS[k][0]<=proposed[k]<=BOUNDS[k][1]
                    and abs(proposed[k]-active[k])<=.01*abs(active[k])+1e-12
                    and abs(proposed[k]-baseline[k])<=.02*abs(baseline[k])+1e-12
                    and abs(proposed[k]-baseline[k])<=.05*abs(baseline[k])+1e-12
                    for k in proposed)
            and model_drift_allowed(active,proposed,state,now))


def rollback_reason(rows, strata):
    qualified={h:[(r,strata[f"{h}:{r['stratum']}"]) for r in independent_checks(rows,h)
                  if f"{h}:{r['stratum']}" in strata] for h in (1,3)}
    events=sorted((r for cohort in qualified.values() for r,b in cohort
                   if r["violation"] and not b["violation"]),key=lambda r:r["end"])
    end=-math.inf
    count=0
    for row in events:
        if row["start"]>end:
            count+=1
            end=row["end"]
            if count>=2:
                return "confirmed_comfort_violations"
    hour=qualified[1]
    if len(hour)>=12 and len({r["day"] for r,b in hour})>=3:
        expected=sum(b["mae"] for r,b in hour)/len(hour)
        observed=sum(abs(r["old_error"]) for r,b in hour)/len(hour)
        if observed>1.15*expected and observed-expected>.10:
            return "forecast_degradation"
    return None


def monitored_snapshot(snapshot, checkpoint):
    """Replay the same prospective plan with the pre-update loss coefficient."""
    prior = checkpoint.get("prior_model") or {}
    if (checkpoint.get("monitoring") or {}).get("incremental"):
        return {**snapshot, "candidate":{"coefficients":{k:prior[k] for k in BASE_FIT_FIELDS if k in prior}}}
    if (checkpoint.get("monitoring") or {}).get("cooling_update") and number(prior.get("room_loss")) is not None:
        return {**snapshot, "candidate":{"coefficients":{"room_loss":prior["room_loss"]}}}
    return snapshot


def incremental_validation(checks):
    cohorts = {}
    for horizon in (1,3):
        selected = list(independent_checks(checks,horizon))
        cohorts[str(horizon)] = dict(n=len(selected), days=len({r["day"] for r in selected}), required=2)
    return dict(status="passed" if all(c["n"]>=2 for c in cohorts.values()) else "pending",
                checks=cohorts)


def monitored_rollback(checks, monitoring):
    if not (monitoring.get("cooling_update") or monitoring.get("incremental")):
        return rollback_reason(checks, monitoring["strata"])
    thresholds=((1,2,1),(3,2,1)) if monitoring.get("incremental") else ((1,12,3),(3,6,2))
    for horizon, minimum, days in thresholds:
        cohort = list(independent_checks(checks, horizon))
        if len(cohort) < minimum or len({r["day"] for r in cohort}) < days:
            continue
        current, prior = (_metrics([r[key] for r in cohort]) for key in ("old_error","shadow_error"))
        if (current["mae"] > 1.15*prior["mae"] and current["mae"]-prior["mae"] > .1
                or current["bias"]-max(prior["bias"],0.) > .15):
            return "forecast_degradation"
    return None


def run_learning(path, rows, forecasts, model, checkpoint, now, eligible, power_context=None, history_loader=None):
    """One bounded executor task; return a proposal and never touch HA state."""
    with _JOB_LOCK:
        try:
            return _run_learning(path,rows,forecasts,model,checkpoint,now,eligible,power_context,history_loader)
        except Exception as exc:
            return dict(status="frozen",reason="learning_storage_or_data_error",fault=type(exc).__name__)


def _run_learning(path, rows, forecasts, model, checkpoint, now, eligible, power_context=None, history_loader=None):
    try:
        saved=load_evidence(path)
    except FileNotFoundError:
        saved=dict(windows=[],forecasts=[],comparisons=[],report={})
    stamp=now.timestamp()
    cutoff=stamp-RETENTION
    windows=[w for w in saved["windows"] if w["end"]>=cutoff]
    latest=windows[-1]["end"] if windows else cutoff
    fresh=[dict(r,report_verified=False) if (report_time(r) or math.inf)<=latest else r for r in rows]
    window_report=build_observation_windows(fresh,now.tzinfo,storage_span=True)
    # Fill uncovered gaps only. Preserve all existing short evidence and avoid
    # double-counting overlapping reports across short and long windows.
    long_windows=window_report["windows"]
    starts=[w["start"] for w in long_windows]
    gaps=[]
    short=build_observation_windows(fresh,now.tzinfo) if window_report.get("unique_primary_reports",0)>1 else {}
    for w in short.get("windows",()):
        i=bisect_right(starts,w["end"])
        if i==0 or long_windows[i-1]["end"]<w["start"]:
            gaps.append(w)
    attempts={**short.get("solar_attempts",{}),**window_report.get("solar_attempts",{})}
    solar_rejections=Counter(reason for issues in attempts.values() for reason in issues)
    window_report["windows"]=sorted(long_windows+gaps,key=lambda w:w["start"])
    windows=windows+window_report["windows"]
    history_seed=saved["report"].get("history_seed")
    if history_loader is not None and history_seed is None:
        # Private Recorder history, no extra store and no startup I/O.
        try:
            boundary=min((w["start"] for w in windows),default=stamp)
            imported=[w for w in history_loader() if cutoff<=w["start"]<w["end"]<=boundary]
            windows=imported+windows
            history_seed={"status":"imported","windows":len(imported),
                          "minutes":round(sum(w["end"]-w["start"] for w in imported)/60,1)}
        except Exception as exc:
            history_seed={"status":"unavailable","fault":type(exc).__name__,"windows":0}
    windows=windows[-500:]
    steps=sum(len(w["steps"]) for w in windows)
    trim=0
    while steps>4800:
        steps-=len(windows[trim]["steps"])
        trim+=1
    windows=windows[trim:]
    # Archive only original issues plus independently measured endpoints.
    # Parameters are simulated exclusively inside this bounded scheduled job.
    available={item["snapshot"]["start"]:item for item in saved["forecasts"]
               if item["snapshot"]["start"]>=cutoff}
    for snapshot in forecasts:
        available.setdefault(snapshot["start"],dict(snapshot=snapshot,checks=[]))
    archive=[]
    for stamp_key,item in sorted(available.items())[-192:]:
        snapshot=item["snapshot"]
        checks={r[0]:r for r in item["checks"]}
        if rows and snapshot["epoch"]==rows[-1]["epoch"] and rows[0]["ts"]<=stamp_key:
            for row in qualify_frozen(snapshot,rows,now.tzinfo):
                checks.setdefault(row[0],row)
        if checks or (rows and snapshot["epoch"]==rows[-1]["epoch"]
                      and stamp-max(p[0] for p in snapshot["points"].values())<600):
            archive.append(dict(snapshot=snapshot,checks=list(checks.values())))
    coverage=_coverage(windows)
    monitoring=checkpoint.get("monitoring")
    cooldown=stamp<checkpoint.get("frozen_until",0)
    power_eligible=(power_context or {}).get("eligible",eligible)
    incremental_eligible=eligible and not cooldown
    replay=replay_report(rows,model,saved["report"].get("replay",{}))
    result=dict(status="frozen" if not eligible or cooldown else "insufficient_data",
                reason="rollback_cooldown" if cooldown else
                       "current_conditions_unqualified" if not eligible else "qualified_inputs_required",
                independent_windows=len(windows),
                qualified_minutes=round(coverage["seconds"]/60,1),
                verified_reports=window_report["unique_primary_reports"],
                eligibility_counts=window_report.get("eligibility_counts",{}),
                rejection_counts=dict(sorted(window_report["rejection_counts"].items(),
                                             key=lambda item:(-item[1],item[0]))[:12]),
                current_reasons=window_report["current_observation_quality"]["reasons"],
                measured_replay=replay["metrics"],replay_version=model.get("version"),
                solar_weather=window_report.get("solar_weather",{}),
                solar_rejections=dict(solar_rejections.most_common(12)),
                analysis_status="pending", analysis_blockers=[])
    drift_hold=drift_history_hold_until(checkpoint,stamp)
    evidence_key = sha256(_encode(["whole_house_loss_v4",now.date().isoformat(),model,eligible,cooldown,power_context,monitoring,drift_hold,
                                  history_seed,[(w['start'],w['end']) for w in windows],
                                  [(f['snapshot']['start'],f['checks']) for f in archive]])).hexdigest()
    previous_report = saved["report"]
    if previous_report.get("evidence_key")==evidence_key:
        return dict(result,status=previous_report["status"],reason=previous_report["reason"],
                    analysis_status=previous_report.get("analysis_status","pending"),
                    analysis_blockers=previous_report.get("analysis_blockers",[]),
                    parameter_support=previous_report.get("parameter_support",{}),
                    history_seed=history_seed,
                    metrics=previous_report.get("metrics",{}),
                    power_learning=previous_report.get("power_learning"),
                    solar=previous_report.get("solar"),
                    solar_prospective=previous_report.get("solar_prospective"),
                    independent_validation=previous_report.get("independent_validation"))
    pending_incremental=False
    thermal_held_for_history=False
    if monitoring and monitoring["version"]==model.get("version"):
        assessments={(r["start"],r["horizon"]):r for r in monitoring.get("checks",())}
        assessed=[r for item in archive
                  if item["snapshot"]["model"]==model and item["snapshot"]["start"]>=monitoring["at"]
                  for r in score_frozen(monitored_snapshot(item["snapshot"],checkpoint),item["checks"],now.tzinfo)]
        assessments.update({(r["start"],r["horizon"]):r for r in assessed if r["valid"]})
        assessed=list(assessments.values())
        if monitoring.get("incremental"):
            result["independent_validation"]=incremental_validation(assessed)
            pending_incremental=result["independent_validation"]["status"]=="pending"
            result["_monitoring_checks"]=[
                {k:r[k] for k in ("start","end","day","horizon","old_error","shadow_error",
                    "valid","stratum","violation") if k in r}
                for r in sorted(assessed,key=lambda r:r["end"])[-64:]]
        monitor_eligible=power_eligible if monitoring.get("auto_power_only") else eligible
        reason=monitored_rollback(assessed,monitoring) if monitor_eligible else None
        if reason:
            result.update(status="rolled_back",reason=reason,rollback=True)
            if "independent_validation" in result:
                result["independent_validation"]["status"]="failed"
        elif (eligible or power_eligible) and not monitoring.get("incremental"):
            result.update(status="collecting",reason="post_promotion_monitoring")
            # Allow further updates only after accumulating comparable checks.
            for horizon,min_count,days in ((1,12,3),(3,6,2)):
                same=[r for r in independent_checks(assessed,horizon) if monitoring.get("cooling_update")
                      or f"{horizon}:{r['stratum']}" in monitoring["strata"]]
                if len(same)<min_count or len({r["day"] for r in same})<days:
                    eligible=power_eligible=False
    if (not result.get("rollback") and model.get("validated") is True
            and stamp>=checkpoint.get("frozen_until",0)
            and checkpoint.get("promotion_day")!=now.date().isoformat()):
        # Scheduled analysis can examine historical data during a blackout.
        # Promotion still needs the unchanged real-time eligibility gate.
        context=power_context or {}
        equipment=(context["equipment"],context["mode"]) if "equipment" in context and "mode" in context else None
        thermal=evaluate_windows(windows,model,equipment)
        blockers=thermal.get("blockers",[])
        result.update(analysis_status=thermal["status"],analysis_blockers=blockers,
                      parameter_support=thermal.get("parameter_support",{}))
        if eligible:
            result.update(status=thermal["status"] if thermal["status"]=="insufficient_data" else "rejected",
                          reason=",".join(blockers) or "holdout_forecasts_required")
        if thermal.get("cooling_preview"):
            result["metrics"]={"cooling":{key:thermal[key] for key in ("old","shadow","persistence","broader_holdout")}}
        if thermal.get("coefficients") and not thermal.get("cooling_preview"):
            scored=[r for item in archive if item["snapshot"]["model"]==model
                    and item["snapshot"]["start"]>=checkpoint.get("evidence_after",0)
                    and _local_day(item["snapshot"]["start"],now.tzinfo)>=thermal["holdout_start"]
                    and item["snapshot"]["identity"][2:]==thermal["equipment"]
                    for r in score_frozen(dict(item["snapshot"],candidate={"coefficients":thermal["coefficients"]}),
                                          [r for r in item["checks"] if r[0] in (1,3)],now.tzinfo)]
            gate=promotion_evidence(scored)
            result["metrics"]={**result.get("metrics",{}), **gate.get("metrics",{})}
            result["analysis_status"]=gate["status"]
            result["analysis_blockers"]=[] if gate["status"]=="accepted" else [gate.get("reason","holdout_forecasts_required")]
            if eligible:
                result.update(status=gate["status"],reason=gate.get("reason","holdout_forecasts_required"))
            if gate["status"]=="accepted" and eligible:
                result.update(proposed=thermal["coefficients"],evidence=gate,
                              evidence_fingerprint=sha256(_encode(scored)).hexdigest())
        context=power_context or {}
        identity=[model.get("version"),context.get("equipment"),context.get("mode")]
        active_solar=context.get("solar_risk") or {}
        baseline=number(active_solar.get("coefficient")) or 0.
        result["solar"]=solar_evidence(windows,identity,model,baseline)
        result["solar"]["dayparts"]=solar_dayparts(
            (w for w in windows if w["equipment"][1:]==identity[1:]),model,now.tzinfo)
        result["solar_prospective"]=solar_prospective_evidence(active_solar,archive,model,now.tzinfo)
        if drift_hold is not None and result.get("proposed"):
            # A missing coefficient budget must not starve the independent
            # solar and KWS proposal paths. Keep the thermal analysis and shadow metrics.
            thermal_held_for_history=True
            for key in ("proposed","evidence","evidence_fingerprint"):
                result.pop(key,None)
        # Freeze a candidate while it accumulates independent future checks.
        result["solar"]["risk_eligible"]=bool(eligible and not result.get("proposed")
            and result["solar"]["status"]=="holdout_passed"
            and (not active_solar or result["solar_prospective"]["status"]=="rejected")
            and stamp>=active_solar.get("nominal_frozen_until",0))
        if power_context and not result.get("proposed"):
            power=qualify_power_candidate(power_context,archive,model,now.tzinfo,checkpoint.get("evidence_after",0.))
            result["power_learning"]={**{k:v for k,v in power.items() if k in ("status","reason","metrics")}, "at":stamp}
            if power_eligible and power.get("profile"):
                result.update(status="accepted",reason=power["reason"],proposed_power=power["profile"],
                              evidence=power["gate"],metrics=power["gate"]["metrics"],evidence_fingerprint=power["fingerprint"])
    if (incremental_eligible and model.get("validated") is True and not result.get("rollback")
            and not result.get("proposed_power") and not result.get("proposed")):
        context=power_context or {}
        equipment=(context["equipment"],context["mode"]) if "equipment" in context and "mode" in context else None
        update=adapt_room_coefficients(windows,model,checkpoint,now,equipment)
        if update:
            result.update(update,status="accepted",reason="incremental_temperature_update")
    drift_blocked=bool(result.get("proposed") and not model_drift_allowed(model,result["proposed"],checkpoint,now))
    if (pending_incremental or drift_blocked) and not result.get("rollback"):
        for key in ("proposed","proposed_power","evidence","evidence_fingerprint"):
            result.pop(key,None)
        result.update(status="collecting",reason="post_promotion_monitoring" if pending_incremental else
                      "drift_history_incomplete" if drift_hold is not None else "rolling_drift_limit")
    elif thermal_held_for_history and not result.get("proposed_power"):
        result.update(status="collecting",reason="drift_history_incomplete")
    result["history_seed"]=history_seed
    payload=dict(windows=windows,forecasts=archive,comparisons=[],report={
        "replay":replay,
        "independent_validation":result.get("independent_validation"),
        "history_seed":history_seed,"status":result["status"], "reason":result["reason"], "updated_at":stamp,
        "evidence_key":None if result.get("proposed") or result.get("proposed_power") or result.get("rollback") else evidence_key,
        "power_learning":result.get("power_learning"),"solar":result.get("solar"),
        "solar_prospective":result.get("solar_prospective"),
        "analysis_status":result["analysis_status"],"analysis_blockers":result["analysis_blockers"],
        "parameter_support":result.get("parameter_support",{}),
        "metrics":result.get("metrics",{}),
        "independent_windows":len(windows), "qualified_minutes":result["qualified_minutes"]})
    # Keep more than a week of compact issue snapshots where the byte cap permits.
    while len(_encode(payload))>MAX_BYTES-256:
        if payload["windows"] and (not payload["forecasts"] or len(payload["windows"])>70):
            del payload["windows"][:min(20,max(1,len(payload["windows"])-70))]
        elif payload["forecasts"]:
            del payload["forecasts"][:8]
        else:
            raise ValueError("learning evidence limit")
    save_evidence(path,payload)
    return result
