"""A/B on the previous release using synthetic thermal inputs, not HA data."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
from time import process_time, perf_counter


def case(name):
    from heating_model import DEFAULT_MODEL
    now=datetime(2026,1,10,16,0,tzinfo=timezone.utc)
    t=now.timestamp()
    model=dict(DEFAULT_MODEL,version=9,validated=True,floor_air=.029,
               room_loss=.009,floor_decay=.25,heat_gain=1.0)
    settings=dict(start='23:00',end='07:00',strategy='Тільки в дозволені години',
                  target=21.5,lower=21.,upper=22.5,night_target=21.,
                  night_lower=20.5,night_upper=22.,sleep_start='23:00',sleep_end='06:30',
                  split_comfort=True,morning_min_minutes=30,day_price=4.32,night_price=2.16,
                  actuator=dict(action='off',changed_at=t-1800,safety_stop=False))
    weather=[dict(ts=t+i*3600,temperature=-3.+(i%8)/4) for i in range(40)]
    kw=3.
    room,floor=21.2,21.
    if name=='auto_grid_off':
        settings['actuator']['safety_stop']=True
        settings['outage_schedule']=dict(valid=True,mode='scheduled',known_until=t+8*3600,
                slots=[dict(start=t,end=t+8*3600,off=False)],
                outages=[dict(start=t+2*3600,end=t+7.5*3600)])
        settings['modulation_profile']=dict(physical_mode='auto',source_schema='kws_auto_v1',
            assumption='electrical_auto_estimate',observed_upper_kw=9.84,
            bands=[dict(return_min=lo,return_max=lo+2,return_c=lo+1,power_kw=power)
                   for lo,power in ((22,6.2),(24,6.2),(26,6.2),(28,6.2),(30,5.4))])
    elif name=='fixed_6':
        kw=6.
    elif name=='fixed_9':
        kw=9.
    elif name=='warm':
        room,floor=22.3,31.
    return now,room,floor,-3.,0.,model,weather,settings,kw


def measure():
    from heating_stability import stable_plan
    results={}
    for name in ('auto_grid_off','fixed_3','fixed_6','fixed_9','warm'):
        args=case(name)
        # Warm once, then use identical inputs in three independent full plans.
        stable_plan(*args)
        cpu=[];wall=[];metrics=[]
        for _ in range(3):
            a,b=process_time(),perf_counter()
            result,_=stable_plan(*args)
            cpu.append(process_time()-a);wall.append(perf_counter()-b)
            reserve=result['morning_reserve']
            segments=result['heat_segments']
            night=sum(max(0.,min(s['end'],reserve['cycle_end'])-max(s['start'],reserve['cycle_start']))/60
                      for s in segments)
            # Same forecast inputs, no physical command transport.
            metrics.append(dict(deficit=reserve['deficit_degree_hours'],minimum=result['minimum'],
                maximum=result['maximum'],energy=result['energy'],night_minutes=night,
                heat_now=result['heat'],local_status=result.get('local_search_status'),
                fill_checked=result.get('night_fill_alternatives',0)))
            if name=='auto_grid_off':
                assert not result['heat'], 'Current safety stop must remain authoritative'
                assert all(s['end']<=args[0].timestamp()+7200 or
                           s['start']>=args[0].timestamp()+27000 for s in segments)
        results[name]=dict(cpu=cpu,wall=wall,metrics=metrics)
    return dict(cases=results,peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline',type=Path,nargs='?')
    parser.add_argument('--child',action='store_true')
    parser.add_argument('--output',type=Path)
    opts=parser.parse_args()
    if opts.child:
        print(json.dumps(measure()));return
    root=Path(__file__).resolve().parents[1]
    def run(path):
        env=dict(os.environ,PYTHONPATH=str(path/'apps/heating_ai'),PYTHONHASHSEED='0')
        return json.loads(subprocess.check_output([sys.executable,__file__,'--child'],env=env,text=True))
    old,new=run(opts.baseline.resolve()),run(root)
    comparison={}
    failures=[]
    for name,a in old['cases'].items():
        b=new['cases'][name]
        before,after=statistics.median(a['cpu']),statistics.median(b['cpu'])
        deficit_before=min(x['deficit'] for x in a['metrics'])
        deficit_after=max(x['deficit'] for x in b['metrics'])
        comparison[name]=dict(cpu_before_s=before,cpu_after_s=after,delta_s=after-before,
            deficit_before=deficit_before,deficit_after=deficit_after,
            night_minutes_before=a['metrics'][0]['night_minutes'],night_minutes_after=b['metrics'][0]['night_minutes'])
        if after>before+max(.25,.15*before):
            failures.append(name+': planner CPU exceeds the existing bounded-search allowance')
        if deficit_after>deficit_before+.05:
            failures.append(name+': temperature deficit regression')
    if new['peak_rss_kib']>old['peak_rss_kib']+max(8192,.1*old['peak_rss_kib']):
        failures.append('peak RSS regression')
    report=dict(baseline=old,candidate=new,comparison=comparison,failures=failures)
    rendered=json.dumps(report,indent=2,ensure_ascii=False)
    print(rendered)
    if opts.output:opts.output.write_text(rendered+'\n',encoding='utf-8')
    if failures:raise SystemExit(1)


if __name__=='__main__':main()
