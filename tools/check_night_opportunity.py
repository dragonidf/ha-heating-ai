"""A/B: compare the same frozen cold-night cases on two source trees.

The reconstructed AUTO example uses rounded measured coefficients, hourly
weather and outage boundaries; it is not an exact private runtime cache.
The upper-bound-disabled replay is DIAGNOSTIC ONLY, never a proposed plan.
"""
import argparse
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from zoneinfo import ZoneInfo


def measure(root, case):
    sys.path.insert(0, str(Path(root).resolve() / "apps/heating_ai"))
    from heating_model import DEFAULT_MODEL, forecast_upper_power
    from heating_stability import stable_plan, replay, heat_runs
    tz=ZoneInfo("Europe/Kyiv")
    cold=case=="cold_fixed"
    now=datetime(2026,12,1,23 if cold else 16,0 if cold else 51,tzinfo=tz)
    stamp=now.timestamp()
    night=now.replace(hour=23,minute=0)
    left=night.timestamp()
    right=left+8*3600
    outage=dict(start=left+7200,end=left+10800) if cold else dict(start=left-4*3600-40*60,end=left+1800)
    model=dict(DEFAULT_MODEL,floor_air=.0284,room_loss=.008192,
               floor_decay=.248832,heat_gain=1.0368,fire_gain=.025,version=9,validated=True)
    settings=dict(start="23:00",end="07:00",strategy="Тільки в дозволені години",
        target=21.5,lower=21.,upper=22.5,night_target=21.,night_lower=20.5,night_upper=22.,
        sleep_start="23:00",sleep_end="06:30",split_comfort=True,morning_min_minutes=30,
        night_price=2.16,day_price=4.32,day_insurance="disabled",
        outage_schedule=dict(valid=True,mode="scheduled",outages=[outage],
            known_until=left+3600 if not cold else right+86400,
            slots=[dict(start=stamp,end=left+3600 if not cold else right+86400,off=False)]))
    if not cold:
        settings["modulation_profile"]=dict(physical_mode="auto",source_schema="kws_auto_v1",
            power_source="kws_phases",assumption="electrical_auto_estimate",validated=False,
            electrical_validated=True,observed_upper_kw=9.84,
            bands=[dict(return_min=a,return_max=a+2,return_c=a+1,power_kw=kw)
                   for a,kw in ((22,6.287),(24,6.287),(26,6.287),(28,6.287),(30,5.41))])
        settings["modulation_return_offset"]=0.
        settings["actuator"]=dict(action="off",changed_at=stamp-3600,safety_stop=False)
    outside=-8. if cold else -6.9
    values=[-4.7,-5.9,-6.7,-7.2,-7.6,-8.,-8.3,-8.6,-9.,-9.3,-9.6,-9.6,
            -9.8,-9.8,-9.9,-9.9,-9.5,-8.4,-7.,-5.3,-3.9,-2.9,-2.3,-2.5]
    weather=[] if cold else [dict(ts=now.replace(hour=16,minute=0).timestamp()+i*3600,
                     temperature=v) for i,v in enumerate(values)]
    args=(now,19.8 if cold else 20.88,20. if cold else 20.91,
          outside,0.,model,weather,settings)
    p,_=stable_plan(*args,3.)
    times=[]
    for _ in range(3):
        start_cpu=time.process_time()
        p,_=stable_plan(*args,3.)
        times.append(time.process_time()-start_cpu)
    runs=heat_runs(p["heat_segments"])
    available=[(left,min(right,outage["start"])),(max(left,outage["end"]),right)]
    available=[(a,b) for a,b in available if b>a]
    planned=sum(max(0.,min(b,d)-max(a,c))/60 for a,b in available for c,d in runs)
    duration=sum((b-a)/60 for a,b in available)
    # Preserve the baseline preheat, with an independent whole-night replay.
    requested=heat_runs(dict(start=a,end=b) for a,b in
        [*( (a,min(b,left)) for a,b in runs if a<left),
         *( (max(a,right),b) for a,b in runs if b>right),*available])
    kwargs=dict(reserve_checked=True,context_override=p["morning_reserve"],
        window_extensions=p.get("approved_window_extensions") or [],strict_upper=True)
    segments=[dict(start=a,end=b) for a,b in requested]
    full=replay(*args,segments,p["split_comfort_applied"],3.,**kwargs)
    diagnostic=None
    if not cold:
        diagnostic_settings=deepcopy(settings)
        diagnostic_settings["modulation_profile"].pop("assumption")
        diagnostic=replay(*args[:-1],diagnostic_settings,segments,p["split_comfort_applied"],3.,**kwargs)
    return dict(case=case,energy_kwh=p["energy"],minimum=p["minimum"],
        deficit_degree_hours=p["morning_reserve"]["deficit_degree_hours"],
        available_minutes=duration,planned_minutes=round(planned,3),
        unused_minutes=round(duration-planned,3),median_cpu_s=statistics.median(times),
        cpu_samples_s=times,upper_kw=forecast_upper_power(settings.get("modulation_profile")),
        full_replay_safe=full is not None,
        diagnostic_only_full_without_auto_upper_safe=diagnostic is not None if not cold else None,
        adaptive_opportunity=p["morning_reserve"].get("adaptive_auto_opportunity"),
        local_search_status=p.get("local_search_status"),full_replay_deficit=(
            full["morning_reserve"]["deficit_degree_hours"] if full else None))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline")
    parser.add_argument("--worker",choices=("cold_fixed","reconstructed_auto"))
    args=parser.parse_args()
    if args.worker:
        print(json.dumps(measure(args.baseline,args.worker)))
        return
    candidate=str(Path(__file__).resolve().parents[1])
    for case in ("cold_fixed","reconstructed_auto"):
        pair={}
        for name,root in (("baseline",args.baseline),("candidate",candidate)):
            pair[name]=json.loads(subprocess.check_output([sys.executable,__file__,root,
                                        "--worker",case],text=True))
        a,b=pair["baseline"],pair["candidate"]
        pair["cpu_delta_s"]=b["median_cpu_s"]-a["median_cpu_s"]
        pair["deficit_delta_degree_hours"]=b["deficit_degree_hours"]-a["deficit_degree_hours"]
        print(json.dumps(pair,indent=2),flush=True)
        # The existing safe plan may never be degraded to gain minutes.
        if b["deficit_degree_hours"]>a["deficit_degree_hours"]+.01:
            raise AssertionError("Deficit regression on "+case)
        if b["median_cpu_s"]>a["median_cpu_s"]+max(.30,a["median_cpu_s"]*.10):
            raise AssertionError("Material CPU regression on "+case)
        if case=="cold_fixed" and b["full_replay_safe"]:
            if b["unused_minutes"]>.01:
                raise AssertionError("Safe full-night opportunity still unused")
        if case=="reconstructed_auto" and not b["full_replay_safe"] and b["diagnostic_only_full_without_auto_upper_safe"]:
            offer=b["adaptive_opportunity"] or {}
            if (not offer.get("conditional") or abs(offer["minutes"]-b["unused_minutes"])>.02
                    or offer["expected_deficit_degree_hours"]>=b["deficit_degree_hours"]):
                raise AssertionError("AUTO adaptive opportunity missing or not improving the expected deficit")


if __name__=="__main__":
    main()
