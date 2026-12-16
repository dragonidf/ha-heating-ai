"""Prospective hosted-runner protocol; not a release or a live HA test.

PYTHONHASHSEED=0 taskset -c "$CPU" python check_0621.py BASE CANDIDATE OUTPUT [--follow-through]
No samples dropped, no substituted clocks, no bootstrapping of unpaired samples.
A/A preflight is only a rejection screen; it cannot qualify any candidate.
"""
import argparse
from copy import deepcopy
import hashlib
import importlib
from itertools import permutations
import json
import math
import os
from pathlib import Path
import platform
import random
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

BASE_TREE = "e390a598af8fb059ba2a87c1fab39232f454c7a1"
CAND_TREE = "1922d446b8ba7a0cc985541bbd0a8495833cdfd3"
BASE_ZIP = "34443175e99924e7570c5d8346217916f5d7aa4d21ffd897e1e889939ca67dc0"
CAND_ZIP = "0383123ee3b1c11aeef69d7157766358b574ddcff3cd06ddccd8c061ce9a0299"
CASES = ("noon", "zero")
FRESH = 1
POSITIONS = 5
STABLE_REPEATS = 6
REFRESH = POSITIONS * STABLE_REPEATS
LIMIT = .05
WARMUP = 3
SEED = 518
PILOT = 12
TIMED = 30
DRAWS = 5000


def prepare():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--follow-through", action="store_true")
    args = parser.parse_args()
    if len(os.sched_getaffinity(0)) != 1 or os.getenv("PYTHONHASHSEED") != "0":
        raise RuntimeError("Requires single CPU affinity and PYTHONHASHSEED=0")
    for checkout, tree in ((args.baseline, BASE_TREE), (args.candidate, CAND_TREE)):
        actual = subprocess.check_output(
            ["git", "rev-parse", "HEAD^{tree}"], cwd=checkout, text=True).strip()
        if actual != tree:
            raise ValueError("Tree mismatch: " + actual)
    args.output.mkdir(exist_ok=True)
    sys.path[:0] = [str(args.candidate / path)
                    for path in ("tools", "tests", "apps/heating_ai")]
    return args


def inputs(case):
    from test_night_swap_integration import winter_noon
    args = list(winter_noon())
    if case == "zero":
        args[0] = args[0].replace(hour=23)
        args[7]["actuator"]["changed_at"] = args[0].timestamp() - 1500
        args[3] = 2.
    return tuple(args[:-1])


def check_safety(variant, args, plan, reference):
    from datetime import datetime
    stability = importlib.import_module(variant + ".native_engine.heating_stability")
    curve = plan["_calculation_curve"]
    runs = stability.heat_runs(reference["segments"])
    if (runs != stability.heat_runs(s for r in curve for s in r["heat_segments"])
            or any(b - a < 600 for a, b in runs)
            or any(c - b < 900 for (_, b), (c, _) in zip(runs, runs[1:]))
            or any(a < outage["end"] and b > outage["start"] for a, b in runs
                   for outage in args[7]["outage_schedule"]["outages"])):
        raise RuntimeError("Unretained, short or unavailable interval")
    reserve = plan["morning_reserve"]
    periods = stability.night_period_deficits(args[0], plan, args[7], reserve["cycle_start"],
                                              reserve["cycle_end"], reserve["assessment_until"])
    if periods[1] > 1e-8 or periods[2] > 1e-8:
        raise RuntimeError("Unexpected post-start deficit")
    for row in curve:
        for p in row["_fine"]:
            when = datetime.fromtimestamp(p["ts"] - .001, args[0].tzinfo)
            _, _, hi, zone = stability.comfort_at(when, args[7])
            if p["upper_temperature"] > stability.safe_upper(hi, zone, args[7]) or p["return"] > 50:
                raise RuntimeError("Unsafe trajectory")


def measure(variant, case):
    worker = importlib.import_module(variant + ".calculation_worker")
    args = inputs(case)

    def run(previous=None):
        start, cpu = perf_counter(), process_time()
        reply = worker.calculate("plan", "synthetic", args, dict(power_kw=6., previous=previous))
        seconds, elapsed = process_time() - cpu, perf_counter() - start
        if "error" in reply or reply["result"]["status"] != "ready":
            raise RuntimeError(reply.get("error", "planner not ready"))
        result = reply["result"]
        return result["forecast"], result["reference"], (seconds, elapsed)

    plan, reference, fresh = run()
    reserve = plan["morning_reserve"]
    t, u, v = (reserve[k] for k in ("cycle_start", "cycle_end", "next_allowed_heat_at"))

    def minutes(lo, hi):
        return round(sum(max(0., min(s["end"], hi) - max(s["start"], lo))
                         for s in reference["segments"]) / 60., 2)

    runs = (minutes(args[0].timestamp(), t), minutes(t, u), minutes(u, v))
    if variant == "candidate":
        expected = (160., 340., 0.) if case == "noon" else (0., 310., 0.)
    else:
        expected = (160., 210., 145.) if case == "noon" else (0., 270., 40.)
    if (runs != expected or reserve["deficit_degree_hours"] != (.25421 if case == "noon" else 0.)
            or not reserve["conditional"] or reserve["minimum_unmet_minutes"] > 0
            or reserve.get("local_search_status") in ("timeout", "failed")):
        raise RuntimeError(f"Functional or deadline mismatch: {variant} {case} {runs}")
    check_safety(variant, args, plan, reference)
    # Six copies of the exact original five-position replay, not a
    # rolling window. Each worker call builds its own ForecastContext.
    # Deep copy outside the clock. Do not carry a prior repeat's output
    # or modify the original time, actuator, reference or cache identity.
    frozen = deepcopy((args, reference))
    stable = []
    def identity(forecast):
        r = forecast["morning_reserve"]
        return (
            forecast["heat"], forecast["plan_id"], r["cycle_start"], r["cycle_end"],
            r["assessment_until"], r["next_allowed_heat_at"], r["conditional"],
            r["deficit_degree_hours"], r["minimum_unmet_minutes"],
            tuple((p["ts"], p["temperature"], p["upper_temperature"], p["return"])
                  for row in forecast["_calculation_curve"] for p in row["_fine"]))
    initial = identity(plan)
    for _ in range(STABLE_REPEATS):
        args, previous = deepcopy(frozen)
        for _ in range(POSITIONS):
            q, saved, timing = run(previous)
            if (not q["plan_stable"] or identity(q) != initial
                    or saved["segments"] != reference["segments"]):
                raise RuntimeError("Unstable reference, command or thermal trajectory")
            check_safety(variant, args, q, saved)
            stable.append(timing)
        if (args, previous) != frozen:
            raise RuntimeError("Input mutation across stable repeats")
    return dict(fresh=[fresh], stable=stable, durations=runs,
                status=reserve.get("local_search_status"), attempts=reserve.get("local_alternatives_evaluated"),
                peak=reserve["predicted_maximum"], end=reserve["assessment_until"],
                deficit=reserve["deficit_degree_hours"], conditional=reserve["conditional"])


def paired_clusters(blocks):
    """Resample full randomized blocks; p95 is always per invocation."""
    from benchmark_planner import summary
    def relative(rows):
        a, b = zip(*(sample for row in rows for sample in row))
        return summary(b)[1] / summary(a)[1] - 1
    rng = random.Random(SEED)
    n = len(blocks)
    draws = sorted(relative(rng.choices(blocks, k=n)) for _ in range(DRAWS))
    return dict(p95_change=relative(blocks),
                lower_95=draws[math.floor(.025 * DRAWS)],
                upper_95=draws[math.ceil(.975 * DRAWS) - 1])


def analyze(rows, variants):
    from benchmark_planner import paired_statistics, summary
    result = {}
    for case in CASES:
        for phase, count in (("fresh", FRESH), ("stable", REFRESH)):
            samples = {v: [r[case][v][phase][i] for r in rows for i in range(count)]
                       for v in variants}
            stats = dict(n=len(rows) * count,
                         cpu_ms={v: tuple(round(z * 1000, 3) for z in summary([x[0] for x in s]))
                                 for v, s in samples.items()},
                         wall_ms={v: tuple(round(z * 1000, 3) for z in summary([x[1] for x in s]))
                                  for v, s in samples.items()})
            for variant in variants[1:]:
                pairs = [[(r[case]["baseline"][phase][i][0], r[case][variant][phase][i][0])
                          for i in range(count)] for r in rows]
                regular = paired_statistics([p for group in pairs for p in group],
                                            seed=SEED, resamples=DRAWS)
                cluster = paired_clusters(pairs) if count > 1 else regular
                qualified = all(s["p95_change"] <= LIMIT and s["upper_95"] <= LIMIT
                                and (variant != "control" or
                                     (s["p95_change"] >= -LIMIT and s["lower_95"] >= -LIMIT))
                                for s in (regular, cluster))
                stats[variant] = dict(standard=regular, cluster=cluster, qualified=qualified)
            result[case + "_" + phase] = stats
    return result


def stage(args, temp, name, variants, repeats):
    from benchmark_planner import package
    orders = list(permutations(variants))
    rng = random.Random(SEED)
    blocks = []
    for _ in range(repeats // len(orders)):
        rng.shuffle(orders)
        blocks.extend(orders)
    if len(blocks) != repeats:
        raise ValueError("All permutations must be balanced")
    report = dict(stage=name, os=platform.system(), arch=platform.machine(),
                  python=sys.version, clock=str(__import__("time").get_clock_info("process_time")),
                  cpu=sorted(os.sched_getaffinity(0)), seed=SEED, stable_repeats=STABLE_REPEATS, positions=POSITIONS,
                  hashes={}, warmups=[], rows=[])
    path = args.output / (name + ".json")
    for variant in variants:
        checkout = args.candidate if variant == "candidate" else args.baseline
        arc = temp / (variant + ".zip")
        if not arc.exists():
            package(checkout.resolve(), temp, variant)
        digest = hashlib.sha256(arc.read_bytes()).hexdigest()
        if digest != (CAND_ZIP if variant == "candidate" else BASE_ZIP):
            raise ValueError("Unexpected Marketplace bytes: " + digest)
        report["hashes"][variant] = digest
    print(name, report["hashes"], flush=True)
    for i, order in enumerate([variants, variants[::-1], variants, *blocks]):
        block = {}
        for case in (CASES if i % 2 == 0 else CASES[::-1]):
            block[case] = {v: measure(v, case) for v in order}
        report["warmups" if i < WARMUP else "rows"].append(block)
        path.write_text(json.dumps(report, indent=2))
        print(name, i + 1, "/", repeats + WARMUP, order, flush=True)
    report["summary"] = analyze(report["rows"], variants)
    path.write_text(json.dumps(report, indent=2))
    print(json.dumps(report["summary"], indent=2), flush=True)
    return all(stats[v]["qualified"] for stats in report["summary"].values() for v in variants[1:])


if __name__ == "__main__":
    opts = prepare()
    with TemporaryDirectory() as folder:
        sys.path.insert(0, folder)
        if not stage(opts, Path(folder), "pilot", ("baseline", "control"), PILOT):
            raise SystemExit("A/A failed: unsuitable runner. No candidate benchmark.")
        if opts.follow_through:
            if not stage(opts, Path(folder), "gate", ("baseline", "control", "candidate"), TIMED):
                raise SystemExit("Incomplete calibration or effect above +5%. No approval.")
