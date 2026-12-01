"""Reconstructed 0.6.9 night-planning acceptance case.

This is intentionally a deterministic fixture, not an export of the private
Home Assistant archive. It mirrors the measurements and v9 coefficients from
the release request so the planner can be compared before and after changes.
"""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'apps'/'heating_ai'))

from heating_model import DEFAULT_MODEL
from heating_stability import stable_plan


def case():
    now=datetime(2026,12,1,19,11,tzinfo=ZoneInfo('Europe/Kyiv'))
    stamp=now.timestamp()
    model=dict(DEFAULT_MODEL,version=9,validated=True,
               floor_air=0.028393777891428332,
               room_loss=0.008192000000000003,
               floor_decay=0.24883199999999994,
               heat_gain=1.0368,
               fire_gain=0.025)
    settings=dict(start='23:00',end='07:00',strategy='Тільки в дозволені години',
        target=21.5,lower=21.,upper=22.5,night_target=21.,night_lower=20.5,night_upper=22.,
        sleep_start='23:00',sleep_end='06:30',split_comfort=True,morning_min_minutes=30,
        night_price=2.16,day_price=4.32,
        outage_schedule=dict(valid=True,mode='scheduled',known_until=stamp+172800,
            outages=[dict(start=stamp+3*3600+49*60,end=stamp+4*3600+19*60)],
            slots=[dict(start=stamp,end=stamp+172800,off=False)]),
        modulation_profile=dict(physical_mode='auto',source_schema='kws_auto_v1',
            power_source='kws_phases',assumption='electrical_auto_estimate',
            electrical_validated=True,validated=False,observed_upper_kw=9.84))
    return now,model,settings


def main():
    now,model,settings=case()
    result,_=stable_plan(now,20.48,25.342,-7.82,0.,model,[],settings,3.)
    reserve=result.get('morning_reserve') or {}
    print(json.dumps(dict(
        reconstructed=True,
        note='Не є точним знімком приватного архіву HA',
        available_minutes=reserve.get('available_cycle_minutes'),
        planned_minutes=reserve.get('planned_cycle_minutes'),
        unused_minutes=reserve.get('unused_cycle_minutes'),
        energy_kwh=result.get('energy'),
        minimum=result.get('minimum'),
        deficit_degree_hours=reserve.get('deficit_degree_hours'),
        adaptive_auto_opportunity=reserve.get('adaptive_auto_opportunity'),
        adaptive_auto_rejection_reason=reserve.get('adaptive_auto_rejection_reason')),
        ensure_ascii=False,indent=2,sort_keys=True))


if __name__=='__main__':
    main()
