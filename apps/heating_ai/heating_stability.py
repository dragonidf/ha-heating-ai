"""Keep session times stable; always simulate them with current measurements.

Pure functions: no HA writes and no override of the controller's runtime guards.
The adapter persists the returned reference beside existing plan memory.
"""
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
import math
from time import monotonic
from uuid import uuid4
from heating_model import (held_action,number,plan as optimise, step, outdoor_at, in_window,
                           modulation_power, forecast_upper_power, morning_runs, morning_runs_valid,comfort_at,weather_coverage,
                           reserve_context,attach_reserve,coast_reserve_needed,local_boundary,
                           SEARCH_POLICY_VERSION,SEARCH_FIELDS,search_input_key,apply_search_diagnostics,power_profile,
                           ForecastContext,night_priority_settings,night_only_segment,trajectory_metrics,heating_cycle,planning_lower_at)
from heating_outages import blocked, availability, schedule_covered
from heating_environment import forecast_step,gain_at,safe_upper,has_upper_risk,ENVIRONMENT_POLICY_VERSION


def policy(settings):
    keys=('target','lower','upper','start','end','strategy','split_comfort',
          'morning_min_minutes','day_price','night_price','budget_multiplier',
          'night_target','night_lower','night_upper','sleep_start','sleep_end','upper_margin','equipment_version',
          'day_insurance','day_insurance_kwh','day_insurance_start','day_insurance_end','day_insurance_deficit')
    return {**{k:settings.get(k) for k in keys},'environment_policy_version':ENVIRONMENT_POLICY_VERSION,
            'energy_budget_policy_version':1,
            'outage_mode':(settings.get('outage_schedule') or {}).get('mode'),
            'runtime_supply_override':(settings.get('outage_schedule') or {}).get('runtime_supply_override'),
            'search_policy_version':SEARCH_POLICY_VERSION,
            **({'night_priority_policy':3} if settings.get('strategy')=='Переважно вночі' else {})}


def approved_extensions(settings, proposal):
    data=settings.get('outage_schedule') or {}
    outages=[dict(start=o['start'],end=o['end']) for o in data.get('outages',[])]
    if (not data.get('valid') or data.get('mode')!='scheduled' or
            not outages or outages!=proposal.get('extension_outages')):
        return []
    return proposal.get('approved_window_extensions') or []


def day_insurance_window(now, settings, window):
    if not window or settings.get('day_insurance')!='enabled':
        return False
    if settings.get('strategy')!='Тільки в дозволені години':
        return False
    start,end=window
    left=datetime.fromtimestamp(start,now.tzinfo)
    right=datetime.fromtimestamp(end-.001,now.tzinfo)
    mode=(settings.get('modulation_profile') or {}).get('physical_mode')
    # The installed boiler can draw its full stage rating; a learned duty
    # estimate must never increase the duration of this capped reservation.
    if mode not in ('fixed_3','fixed_6','fixed_9','auto') or end-start<600:
        return False
    rated=9 if mode=='auto' else int(mode[-1])
    cap=number(settings.get('day_insurance_kwh',3.))
    allowed=(settings.get('day_insurance_start','10:00'),settings.get('day_insurance_end','20:00'))
    used=(settings.get('day_insurance_used') or {}).get(left.date().isoformat())
    if (cap is None or rated*(end-start)/3600>cap+1e-9 or left.date()!=right.date()
            or used is not None and tuple(used)!=tuple(window)
            or not all(in_window(t,*allowed) and not in_window(t,settings['start'],settings['end'])
                       and not in_window(t,'23:00','07:00') for t in (left,right))):
        return False
    boundaries=(settings['start'],*allowed,'23:00')
    if any(start<local_boundary(left.date(),clock,now.tzinfo).timestamp()<end for clock in boundaries):
        return False
    data=availability(settings.get('outage_schedule') or {},start,end)
    return schedule_covered(data,start,end) and not blocked(start,end,data.get('outages',[]))


def reference(now, room, floor, outside, fire, model, weather, settings, result):
    return dict(at=now.timestamp(),room=room,floor=floor,outside=outside,fire=fire,
                model=dict(model),policy=policy(settings),weather=list(weather),
                segments=[dict(s) for r in result.get('_calculation_curve',result['curve']) for s in r['heat_segments']],
                plan_id=result.get('plan_id'),parent_plan_id=result.get('parent_plan_id'),
                morning_reserve=result.get('morning_reserve'),
                search={k:result.get(k) for k in (*SEARCH_FIELDS,'candidate_rejections')},
                search_check_key=result.get('search_check_key'),
                split=result.get('split_comfort_applied',False),
                minimum=result['minimum'],maximum=result['maximum'],
                profile=settings.get('modulation_profile'),curve=list(result.get('_calculation_curve',result['curve'])),
                **({'return_offset':settings['modulation_return_offset']}
                   if 'modulation_return_offset' in settings else {}),
                environment=settings.get('environment',{}),
                approved_window_extensions=result.get('approved_window_extensions',[]),
                day_insurance_window=result.get('day_insurance_window'),
                extension_outages=result.get('extension_outages',[]),
                outage_shifted=result.get('outage_shifted',False),outage_preheat=result.get('outage_preheat',False))

def expected(previous,stamp,key,initial):
    points=[(previous['at'],previous[initial])]+[(p['ts'],p[key])
        for r in previous.get('curve',[]) for p in r.get('_fine',[r])]
    for (a,v),(b,w) in zip(points,points[1:]):
        if a<=stamp<=b:
            return v+(w-v)*(stamp-a)/(b-a)
    return points[-1][1]


def replay(now, room, floor, outside, fire, model, weather, settings, segments, split, power_kw=9., reserve_checked=False,context_override=None,window_extensions=(), *, forecast_context=None, reserve_needed=None, strict_upper=False, day_window=None, rejections=None):
    """Integrate at <=5 min, splitting at exact session and forecast boundaries."""
    settings=night_priority_settings(settings)
    start=now.timestamp(); public_finish=start+86400
    context=context_override or reserve_context(now,settings,model)
    priority=bool(settings.get('split_comfort') and 'night_target' in settings)
    count=max(48,math.ceil((context['assessment_until']-start)/1800)) if (priority or context_override) and context else 48
    finish=start+count*1800
    if reserve_needed is None:
        reserve_needed=bool(context and coast_reserve_needed(now,room,floor,outside,fire,model,
                                                            weather,settings,context,power_kw))
    settings=dict(settings,_reserve_context=context,_reserve_needed=reserve_needed)
    if priority and not split and not reserve_checked:
        # A safety fallback without a morning reservation must be reconsidered.
        return None
    data=availability(settings.get('outage_schedule') or {},start,finish)
    outages=data.get('outages',[]) if data.get('valid') else []
    if day_window and not day_insurance_window(now,settings,day_window):
        day_window=None
    def extension(a,b):
        return ((day_window and day_window[0]<=a and b<=day_window[1])
                or any(a>=lo and b<=hi for lo,hi in window_extensions))
    segments=[dict(s,start=max(start,s['start']),end=min(finish,s['end']))
              for s in segments if s['end']>start and s['start']<finish]
    for s in segments:
        a=datetime.fromtimestamp(s['start'],now.tzinfo)
        b=datetime.fromtimestamp(s['end']-.001,now.tzinfo)
        if (blocked(s['start'],s['end'],outages) or
            settings['strategy']=='Тільки в дозволені години' and
            not (extension(s['start'],s['end']) or
                 in_window(a,settings['start'],settings['end']) and
                 in_window(b,settings['start'],settings['end']))):
            return None
    boundaries={s[k] for s in segments for k in ('start','end')}
    boundaries.update(r['ts'] for r in weather if start<r['ts']<finish)
    for day in range(5):
        for key in ('start','end','sleep_start','sleep_end'):
            value=settings.get(key)
            if value:
                boundary=local_boundary(now.date()+timedelta(days=day),value,now.tzinfo).timestamp()
                if start<boundary<finish:
                    boundaries.add(boundary)
    boundaries=sorted(boundaries)
    # Prefix maximum also handles overlapping and out-of-order sessions.
    segment_starts,segment_ends=[],[]
    for a,b in sorted((s['start'],s['end']) for s in segments):
        segment_starts.append(a)
        segment_ends.append(max(b,segment_ends[-1]) if segment_ends else b)
    forecast=forecast_context or ForecastContext(now,weather,outside,model,settings)
    profile=settings.get('modulation_profile')
    anchor=settings.get('modulation_anchor')
    return_offset=settings.get('modulation_return_offset',0.)
    rows=[]; r,f=room,floor; ur,uf=room,floor;low=high=room; energy=0.; all_segments=[]
    upper_power=forecast_upper_power(profile)
    fire_upper_delta=settings.get('fire_upper_delta',fire)
    risk_enabled=upper_power is not None or fire_upper_delta>fire or has_upper_risk(settings)
    # Attribute a strict rejection only if the fireplace was the sole
    # difference between the two trajectories up to the crossing.
    fire_only = (rejections is not None and strict_upper and fire_upper_delta>max(0.,fire)
                 and model['fire_gain']>0)
    actuator=settings.get('actuator') or {};command=actuator.get('action');command_at=actuator.get('changed_at',0.)
    for block in range(count):
        a=start+1800*block; b=a+1800
        cuts=sorted({a,b,*[a+300*j for j in range(1,6)],
                     *boundaries[bisect_right(boundaries,a):bisect_left(boundaries,b)]})
        heats=[]; used=0.; fine=[]
        for begin,finish in zip(cuts,cuts[1:]):
            deadline=(number(command_at) or 0)+(600 if command=='heat' else 900)
            pieces=[begin,deadline,finish] if actuator and begin<deadline<finish else [begin,finish]
            for t,u in zip(pieces,pieces[1:]):
                index=bisect_right(segment_starts,t)-1
                active=index>=0 and segment_ends[index]>=u
                tm=datetime.fromtimestamp(t,now.tzinfo); dt=(u-t)/3600
                kw=modulation_power(f,profile,3.,anchor,(t-start)/60,return_offset) if profile is not None else power_kw
                wanted,lo,hi,zone=comfort_at(tm,settings)
                hi=safe_upper(hi,zone,settings)
                if actuator:
                    permitted=(not blocked(t,u,outages) and (settings['strategy']!='Тільки в дозволені години' or
                        extension(t,u) or in_window(tm,settings['start'],settings['end']) and
                        in_window(datetime.fromtimestamp(u-.001,now.tzinfo),settings['start'],settings['end'])))
                    stop=not permitted or r>=hi or actuator.get('safety_stop') and t<start+300
                    wanted='heat' if active and not stop else 'off'
                    applied=held_action(command,command_at,t,wanted,urgent=stop)
                    if applied!=command:command,command_at=applied,t
                    active=applied=='heat' and permitted
                if active and (r>=hi or f>=50):
                    return None
                _,_,out,gains=forecast.at(tm)
                fire_decay=model['fire_gain']*math.exp(-(t-start)/7200)
                fire_gain=max(0.,fire)*fire_decay
                delivered_kw=kw if active else 0.
                r,f=forecast.integrate(r,f,out,delivered_kw,fire_gain,dt,gains[0])
                risk_kw=max(delivered_kw,upper_power) if active and upper_power is not None else delivered_kw
                if fire_only and (risk_kw!=delivered_kw or gains[0]!=gains[1]):
                    fire_only = False
                ur,uf=(forecast.integrate(ur,uf,out,risk_kw,max(0.,fire_upper_delta)*fire_decay,dt,gains[1])
                       if risk_enabled else (r,f))
                low=min(low,r); high=max(high,r)
                fine.append(dict(ts=u,temperature=r,upper_temperature=max(r,ur),**{'return':f}))
                if max(r,ur)>(hi if strict_upper else max(room,hi)+.01) and (active or all_segments or heats):
                    if fire_only and r<=hi<ur:
                        rejections['fireplace_upper'] = rejections.get('fireplace_upper',0)+1
                    return None
                if active:
                    if r>hi or f>50 or upper_power is not None and uf>50:
                        return None
                    s=dict(start=t,end=u,power_kw=round(kw,3),kwh=kw*dt)
                    s['conditional']=not schedule_covered(data,t,u)
                    heats.append(s);used+=s['kwh']
        energy+=used;all_segments.extend(heats)
        wanted,lo,hi,zone=comfort_at(datetime.fromtimestamp(b-.001,now.tzinfo),settings)
        rows.append(dict(ts=b,temperature=round(r,2),return_=round(f,2),
                         target=wanted,lower=lo,upper=hi,comfort_zone=zone,
                         **{'return':round(f,2)},heat=bool(heats),kwh=round(used,4),
                         heat_segments=heats,outside_minutes=sum((s['end']-s['start'])/60 for s in heats
                             if not in_window(datetime.fromtimestamp(s['start'],now.tzinfo),settings['start'],settings['end'])),_fine=fine,
                         schedule_known=schedule_covered(data,a,b),
                         weather_known=forecast.known_until is not None and forecast.known_until>=b))
    if not priority and not morning_runs_valid(rows,now,settings.get('morning_min_minutes',30),
                              settings.get('morning_elapsed_minutes',0)):
        return None
    if priority and settings['_reserve_needed'] and context and context['morning_end'] and context['morning_end']>start:
        current=[s for s in all_segments if context['morning_start']<=s['start']<context['morning_end']]
        if max(number(settings.get('confirmed_completed_minutes')) or 0.,number(settings.get('morning_elapsed_minutes')) or 0.)<settings.get('morning_min_minutes',30) and not current and not reserve_checked:
            return None
    calculation_rows=rows
    rows=[r for r in rows if r['ts']<=public_finish+.001]
    all_segments=[s for r in rows for s in r['heat_segments']]
    energy=sum(r['kwh'] for r in rows)
    low=min([room]+[p['temperature'] for r in rows for p in r['_fine']])
    high=max([room]+[p['temperature'] for r in rows for p in r['_fine']])
    mix=dict(evening=0.,morning=0.,other=0.)
    for s in all_segments:
        tm=datetime.fromtimestamp(s['start'],now.tzinfo)
        kind='evening' if in_window(tm,'23:00','01:00') else 'morning' if in_window(tm,'05:00','07:00') else 'other'
        mix[kind]+=s['kwh']
    schedule_until=data.get('known_until') if data.get('valid') else None
    coverage=weather_coverage(weather,public_finish)
    result=dict(heat=bool(all_segments and all_segments[0]['start']==start),curve=rows,
                energy=round(energy,2),minimum=round(low,2),maximum=round(high,2),
                horizon_hours=24.,validated=bool(model.get('validated')),
                morning_min_minutes=settings.get('morning_min_minutes',30),
                morning_runs_minutes=[round((b-a)/60,1) for a,b in morning_runs(rows,now.tzinfo)],
                split_comfort_applied=split,session_kwh={k:round(v,3) for k,v in mix.items()},
                morning_priority_applied=priority and split,
                night_air_target=(settings['night_lower']+.05 if priority else
                                  max(settings['lower'],settings['target']-.5)),
                split_reason='Часи сеансів збережено; прогноз оновлено за фактичними вимірами',
                schedule_known_until=schedule_until,**coverage,
                conditional_heat_minutes=round(sum((s['end']-s['start'])/60 for s in all_segments if s['conditional']),1),
                schedule_complete=schedule_covered(data,start,finish),
                outage_mode=data.get('mode','scheduled' if data.get('valid') else 'unknown'),
                outage_shifted=False,outage_preheat=False,outside_minutes=sum(r['outside_minutes'] for r in rows),
                approved_window_extensions=[list(pair) for pair in window_extensions],
                day_insurance_window=list(day_window) if day_window and day_window[1]>start else None,
                extension_outages=[dict(start=o['start'],end=o['end']) for o in outages] if window_extensions else [],
                outage_status=data.get('reason','Графік не підключений'),
                comfort_shortfall=any(r['temperature']<r['lower'] for r in rows),heat_segments=all_segments,
                schedule_updated=data.get('updated'),plan_stable=True,_calculation_curve=calculation_rows)
    attach_reserve(now,room,model,weather,settings,result,context)
    result['curve']=[{k:v for k,v in row.items() if k!='_fine'} for row in rows]
    return result


def heat_runs(segments):
    runs = []
    for start, end in sorted((s['start'], s['end']) for s in segments):
        if runs and start <= runs[-1][1]+.001:
            runs[-1] = runs[-1][0], max(end, runs[-1][1])
        else:
            runs.append((start, end))
    return tuple(runs)


def insure_day(now, room, floor, outside, fire, model, weather, settings, power_kw, baseline,
               forecast_context):
    reserve=baseline.get('morning_reserve') or {}
    deficit=(reserve.get('comfort_deficit') or {}).get('day_deficit_degree_hours',0.)
    start=now.timestamp()
    if (settings.get('day_insurance')!='enabled' or deficit<settings.get('day_insurance_deficit',.5)
            or not baseline.get('weather_complete') or settings.get('cycle_energy_budget')
            or (settings.get('actuator') or {}).get('safety_stop')):
        return baseline
    points=[p for row in baseline['_calculation_curve'] for p in row['_fine']]
    allowed_start=settings.get('day_insurance_start','10:00')
    allowed_end=settings.get('day_insurance_end','20:00')
    day=now.date()
    if start>=local_boundary(day,allowed_end,now.tzinfo).timestamp():
        day+=timedelta(days=1)
    earliest=max(start,local_boundary(day,allowed_start,now.tzinfo).timestamp())
    latest=local_boundary(day,allowed_end,now.tzinfo).timestamp()
    breach=next((p['ts'] for p in points if earliest<=p['ts']<start+86400 and
                 datetime.fromtimestamp(p['ts'],now.tzinfo).date()==day and
                 (limits:=comfort_at(datetime.fromtimestamp(p['ts'],now.tzinfo),settings))[3]=='День'
                 and p['temperature']<limits[1]-.01),None)
    if breach is None:
        return baseline
    last=max(earliest,min(latest-600,breach-3600))
    runs=heat_runs(s for row in baseline['_calculation_curve'] for s in row['heat_segments'])
    candidates=[]
    for offset in (0,1800,3600,5400,7200,9000,10800):
        begin=max(earliest,last-offset)
        for minutes in (10,15,20,25,30,40,60):
            end=begin+minutes*60
            window=begin,end
            if day_insurance_window(now,settings,window) and not any(
                    begin<b+900 and a-900<end for a,b in runs):
                candidates.append((minutes, -begin, window))
    best=None
    deadline=monotonic()+.20
    for _,_,window in sorted(set(candidates))[:24]:
        if monotonic()>=deadline:
            return baseline
        proposal=sorted((*runs,window))
        result=replay(now,room,floor,outside,fire,model,weather,settings,
                      [dict(start=a,end=b) for a,b in proposal],baseline['split_comfort_applied'],
                      power_kw,reserve_checked=True,context_override=reserve,
                      window_extensions=approved_extensions(settings,baseline),
                      forecast_context=forecast_context,strict_upper=True,day_window=window)
        if result is None or heat_runs(s for row in result['_calculation_curve']
                                      for s in row['heat_segments'])!=tuple(proposal):
            continue
        actual=result['morning_reserve']['comfort_deficit']
        original=reserve['comfort_deficit']
        if (actual['day_deficit_degree_hours']>=deficit-.01
                or actual['night_deficit_degree_hours']>original['night_deficit_degree_hours']+.001
                or actual['comfort_minutes']<original['comfort_minutes']-.01
                or actual['minimum_before_next_heat']<original['minimum_before_next_heat']-.001):
            continue
        if actual['day_deficit_degree_hours']<=.01:
            best=result
            break
        if best is None or actual['day_deficit_degree_hours']<best['morning_reserve']['comfort_deficit']['day_deficit_degree_hours']:
            best=result
    if best is None:
        return baseline
    result=dict(baseline)
    result.update(best,outage_shifted=baseline.get('outage_shifted',False),
                  outage_preheat=baseline.get('outage_preheat',False),plan_stable=False)
    return apply_search_diagnostics(now,settings,result)


def night_variants(runs, left, right, step):
    for index, (start, end) in enumerate(runs):
        for first, last in ((start-step,end),(start,end+step),(start-step,end-step),
                            (start+step,end+step)):
            if left <= first <= last <= right:
                yield (*runs[:index], (first,last), *runs[index+1:])
    cursor = left
    gaps = []
    for start, end in (*runs, (right, right)):
        cut = min(start, right)
        if cut > cursor:
            gaps.append((cursor,cut))
        cursor = max(cursor,end)
    for start, end in reversed(gaps):
        if end-start <= 2*step:
            yield (*runs, (start,end))
        if end-start >= step:
            yield (*runs, (end-step,end))
            yield (*runs, (start,start+step))


def full_night_variant(runs, left, right, outages):
    """One maximum-duration candidate, retaining all other planned sessions."""
    available = [(left, right)]
    for outage in sorted(outages, key=lambda item: item["start"]):
        available = [(a, b) for lo, hi in available
                     for a, b in ((lo, min(hi, outage["start"])),
                                  (max(lo, outage["end"]), hi)) if b > a]
    # Existing intervals outside the cycle are left intact, including any
    # previously authorised preheat. Replay checks every safety/hold constraint.
    outside = [(a, min(b, left)) for a, b in runs if a < left]
    outside += [(max(a, right), b) for a, b in runs if b > right]
    return heat_runs(dict(start=a, end=b) for a, b in (*outside, *available))


def night_gap_variants(runs, left, right, outages):
    """Fill complete usable gaps, longest first, without crossing an outage."""
    gaps = full_night_variant((), left, right,
                              [*outages, *[dict(start=a, end=b) for a, b in runs]])
    for a,b in sorted(gaps, key=lambda gap: (gap[1]-gap[0],gap[1]), reverse=True):
        yield (*runs, (a,b))


def _night_exchanges(runs, left, right, following, outages):
    """Trade the earliest rescues for the latest available stored heat.

    Durations are search probes, not an assumed heat conversion. A warmer
    floor changes both the loss rate and the time to reach the room.
    """
    day = [(max(a,right),min(b,following)) for a,b in runs if a<following and b>right]
    gaps = full_night_variant((),left,right,[*outages,*[dict(start=a,end=b) for a,b in runs]])
    if not day or not gaps:
        return
    duration = sum(b-a for a,b in day)
    for fraction,ratios in ((1.,(2/3,.9,1.,5/6,7/6)),(.75,(.9,2/3,1.)),
                            (.5,(.9,2/3)),(.25,(.9,2/3))):
        remaining = max(300,round(duration*fraction/300)*300) if fraction<1 else duration
        cuts = []
        for a,b in day:
            if remaining<1:
                break
            end = min(b,a+remaining)
            # Leave a usable remainder, or remove the entire run.
            if b-end<600:
                end=b
            cuts.append((a,end))
            remaining -= end-a
        trimmed = _interval_difference(runs,cuts)
        removed = sum(b-a for a,b in cuts)
        for ratio in ratios:
            need = max(300,round(removed*ratio/300)*300)
            extra = []
            for a,b in reversed(gaps):
                if need<=0:
                    break
                begin = max(a,b-need)
                if a<begin<a+900 and any(y==a for _,y in runs):
                    begin = a+900
                if begin<b:
                    extra.append((begin,b))
                    need -= b-begin
            if extra:
                yield (*trimmed,*extra)


def _night_use(now, plan, settings):
    """Full-horizon rescue kWh and tariff cost, not the 24h display totals."""
    reserve = plan['morning_reserve']
    right,following = reserve['cycle_end'],reserve['next_allowed_heat_at']
    night_price = number(settings.get('night_price')) or .5
    day_price = number(settings.get('day_price')) or 1.
    rescue = cost = 0.
    for row in plan['_calculation_curve']:
        for segment in row['heat_segments']:
            a,b = segment['start'],segment['end']
            kwh = segment['kwh']
            rescue += kwh*max(0.,min(b,following)-max(a,right))/(b-a)
            when = datetime.fromtimestamp(a,now.tzinfo)
            cost += kwh*(night_price if in_window(when,'23:00','07:00') else day_price)
    return round(rescue,6),round(cost,6)


def _better_exchange(now, settings, current, candidate):
    old,new = current['morning_reserve'],candidate['morning_reserve']
    before,after = old['comfort_deficit'],new['comfort_deficit']
    if (old['assessment_until']!=new['assessment_until']
            or new['minimum_unmet_minutes']>old['minimum_unmet_minutes']
            or new['deficit_degree_hours']>old['deficit_degree_hours']
            or after['deficit_degree_hours']>before['deficit_degree_hours']
            or after['comfort_minutes']<before['comfort_minutes']
            or after['minimum_before_next_heat']<before['minimum_before_next_heat']
            or after['day_max_shortfall']>before['day_max_shortfall']
            or after['day_deficit_minutes']>before['day_deficit_minutes']
            or after['night_deficit_degree_hours']>before['night_deficit_degree_hours']
            or after['day_deficit_degree_hours']>before['day_deficit_degree_hours']):
        return False
    new_use,old_use = _night_use(now,candidate,settings),_night_use(now,current,settings)
    if new_use[0]>=old_use[0] or new_use[1]>old_use[1]:
        return False
    # Do not pay for a better night with worse daytime comfort, or mask a
    # shortfall after 23:00 with an improvement earlier in the same day.
    def deficits(plan):
        return night_period_deficits(now,plan,settings,old['cycle_start'],old['cycle_end'],
                                     old['assessment_until'],following=old['next_allowed_heat_at'])
    return all(a<=b+1e-8 for a,b in zip(deficits(candidate),deficits(current)))


def refine_night_plan(now, room, floor, outside, fire, model, weather, settings, power_kw, baseline,
                      *, forecast_context=None):
    """Bounded search on the same physical forecast and confirmed execution rules."""
    reserve = baseline.get('morning_reserve') or {}
    before = reserve.get('comfort_deficit') or {}
    until = reserve.get('assessment_until')
    start = now.timestamp()
    prefer = settings.get('strategy')=='Переважно вночі'
    additive = before.get('deficit_degree_hours',0.) > .01
    if (not until or not (additive or prefer)
            or not settings.get('split_comfort') or 'night_target' not in settings
            or ((settings.get('actuator') or {}).get('safety_stop') and
                (settings.get('actuator') or {}).get('safety_stop_reason') not in
                ('temporary_supply','temporary_equipment'))):
        return baseline
    left, right = max(start,reserve['cycle_start']), reserve['cycle_end']
    if right-left < 900:
        return baseline
    runs = heat_runs(s for row in baseline.get('_calculation_curve',baseline['curve'])
                     for s in row['heat_segments'])
    following = reserve.get('next_allowed_heat_at')
    exchange = (prefer and following and any(b>right and a<following for a,b in runs)
                and not provisional_auto(settings.get('modulation_profile') or {}))
    if not (additive or exchange):
        return baseline
    budget = settings.get('cycle_energy_budget')
    extensions = baseline.get('approved_window_extensions') or []
    forecast_context = forecast_context or ForecastContext(now,weather,outside,model,settings)
    deadline = monotonic()+.25
    seen = {runs}
    rejections = {} if prefer else None
    checked = 0
    best, best_runs, best_metrics = baseline, runs, before
    schedule = availability(settings.get('outage_schedule') or {}, start, right)
    outages = schedule.get('outages', []) if schedule.get('valid') else []
    # Share the original time and replay budgets. If today's deficit is
    # entirely before this night, adding heat alone cannot affect it.
    stages = [(0,1),(-1,4),(900,16),(300,8)]
    if exchange:
        future = night_period_deficits(now,baseline,settings,left,right,until)[1:]
        stages = ([(0,1),(-1,4),(900,8),(300,4)] if additive and any(future) else []) + [(-2,12)]
    expired = shifted = False
    for step, limit in stages:
        changed = 0
        variants = (_night_exchanges(best_runs,left,right,following,outages) if step==-2 else
                    (full_night_variant(best_runs,left,right,outages),) if step == 0 else
                    night_gap_variants(best_runs,left,right,outages) if step == -1 else
                    night_variants(best_runs,left,right,step))
        for variant in variants:
            if monotonic() >= deadline:
                expired = True
                break
            proposal = heat_runs(dict(start=a,end=b) for a,b in variant)
            if proposal in seen:
                continue
            seen.add(proposal)
            if (any(b-a<600 and (a,b) not in runs for a,b in proposal)
                    or any(c-b<900 and ((a,b) not in runs or (c,d) not in runs)
                           for (a,b),(c,d) in zip(proposal,proposal[1:]))
                    or (runs and runs[0][0] <= start and (not proposal or proposal[0]!=runs[0]))):
                continue
            checked += 1
            changed += 1
            candidate = replay(now,room,floor,outside,fire,model,weather,settings,
                               [dict(start=a,end=b) for a,b in proposal],
                               baseline['split_comfort_applied'],power_kw,reserve_checked=True,
                               context_override=reserve,window_extensions=extensions,
                               forecast_context=forecast_context,
                               reserve_needed=reserve['morning_required_minutes']>0,strict_upper=True,
                               rejections=rejections)
            if candidate is not None:
                candidate_reserve = candidate['morning_reserve']
                metrics = candidate_reserve['comfort_deficit']
                simulated = [s for row in candidate['_calculation_curve'] for s in row['heat_segments']]
                retained = heat_runs(simulated)==proposal
                if budget and step==-2:
                    used = sum(s['kwh']*max(0.,min(s['end'],budget['end'])
                                           -max(s['start'],budget['start']))/(s['end']-s['start'])
                               for s in simulated)
                    retained = retained and used<=budget['remaining_kwh']+1e-8
                elif budget:
                    used = sum(s['power_kw']*max(0.,min(s['end'],budget['end'])
                                               -max(s['start'],budget['start']))/3600 for s in simulated)
                    retained = retained and used<=budget['remaining_kwh']+.001
                if step==-2:
                    if retained and _better_exchange(now,settings,best,candidate):
                        best,best_runs,best_metrics = candidate,proposal,metrics
                        shifted = True
                        if not any(a<following and b>right for a,b in proposal):
                            break
                elif (retained and candidate_reserve['minimum_unmet_minutes']<=reserve['minimum_unmet_minutes']
                        and metrics['deficit_degree_hours'] < best_metrics['deficit_degree_hours']-.01
                        and metrics['day_deficit_degree_hours'] <= before['day_deficit_degree_hours']+.001
                        and metrics['night_deficit_degree_hours'] <= before['night_deficit_degree_hours']+.001
                        and metrics['comfort_minutes'] >= before['comfort_minutes']-.01
                        and metrics['day_max_shortfall'] <= before['day_max_shortfall']+.001
                        and metrics['minimum_before_next_heat'] >= before['minimum_before_next_heat']-.001):
                    best,best_runs,best_metrics = candidate,proposal,metrics
            if changed>=limit or (step!=-2 and best_metrics['deficit_degree_hours']<=.001):
                break
        if expired:
            break
    status = ('timeout' if expired else 'no_improvement') if best is baseline else (
        'shifted' if shifted and best_metrics['deficit_degree_hours']==before['deficit_degree_hours'] else 'improved')
    result = dict(baseline,local_search_status=status,local_alternatives_evaluated=checked)
    if status=='no_improvement' and rejections:
        result['candidate_rejections'] = {**(baseline.get('candidate_rejections') or {}),**rejections}
    if best is not baseline:
        if shifted:
            best['morning_reserve']['no_morning_counterfactual'] = reserve.get('no_morning_counterfactual')
            best['split_reason'] = 'Нічний нагрів замінює частину денного без погіршення комфорту'
        result.update(best, outage_shifted=baseline.get('outage_shifted',False),
                      outage_preheat=baseline.get('outage_preheat',False))
        result['local_deficit_reduction_degree_hours'] = round(
            before['deficit_degree_hours']-best_metrics['deficit_degree_hours'],5)
    else:
        result['morning_reserve'] = dict(reserve)
    return apply_search_diagnostics(now,settings,result)


def provisional_auto(profile):
    return (profile.get('physical_mode')=='auto' and profile.get('source_schema')=='kws_auto_v1'
            and profile.get('power_source')=='kws_phases'
            and profile.get('assumption')=='electrical_auto_estimate'
            and profile.get('electrical_validated') is True and profile.get('validated') is not True
            and forecast_upper_power(profile) is not None)


def _interval_difference(chosen, base):
    """Return the portions of chosen intervals not already in the main plan."""
    extras=[]
    for start,end in chosen:
        cursor=start
        for base_start,base_end in base:
            if base_end<=cursor:continue
            if base_start>=end:break
            if base_start>cursor:extras.append((cursor,min(base_start,end)))
            cursor=max(cursor,base_end)
            if cursor>=end:break
        if cursor<end:extras.append((cursor,end))
    return tuple((a,b) for a,b in extras if b-a>=.001)


def attach_auto_opportunity(now,room,floor,outside,fire,model,weather,settings,power_kw,result):
    """Attach the best bounded nominal AUTO scenario, never an executable plan."""
    reserve=result.get('morning_reserve') or {}
    profile=settings.get('modulation_profile') or {}
    reserve.pop('adaptive_auto_opportunity',None)
    reserve.pop('adaptive_auto_rejection_reason',None)
    if not provisional_auto(profile) or not model.get('validated'):
        reserve['adaptive_auto_rejection_reason']='Недостатньо перевірених даних AUTO для умовного резерву'
        return result
    if reserve.get('deficit_degree_hours',0.)<=.01:
        reserve['adaptive_auto_rejection_reason']='Дефіциту до наступного дозволеного нагріву немає'
        return result
    if reserve.get('unused_cycle_minutes',0.)<1.:
        reserve['adaptive_auto_rejection_reason']='Немає доступного невикористаного нічного проміжку'
        return result
    left=max(now.timestamp(),reserve['cycle_start']);right=reserve['cycle_end']
    if right<=left:
        reserve['adaptive_auto_rejection_reason']='Немає доступного невикористаного нічного проміжку'
        return result
    data=availability(settings.get('outage_schedule') or {},now.timestamp(),right)
    outages=data.get('outages',[]) if data.get('valid') else []
    runs=heat_runs(s for row in result.get('_calculation_curve',result['curve']) for s in row['heat_segments'])
    full=full_night_variant(runs,left,right,outages)
    extras=full_night_variant((),left,right,[*outages,*[dict(start=a,end=b) for a,b in runs]])
    if not extras or full==runs:
        reserve['adaptive_auto_rejection_reason']='Немає доступного невикористаного нічного проміжку'
        return result

    # Only the hypothetical nominal temperature/energy projection omits the
    # continuous-max-power assumption. The real conservative plan is unchanged.
    nominal_profile=dict(profile)
    nominal_profile.pop('assumption',None)
    nominal_settings=dict(settings,modulation_profile=nominal_profile)
    replay_options=dict(reserve_checked=True,context_override=reserve,
                        window_extensions=approved_extensions(settings,result),
                        reserve_needed=reserve['morning_required_minutes']>0,strict_upper=True,
                        day_window=result.get('day_insurance_window'))
    nominal_base=replay(now,room,floor,outside,fire,model,weather,nominal_settings,
                        [dict(start=a,end=b) for a,b in runs],result['split_comfort_applied'],power_kw,
                        **replay_options)
    if nominal_base is None:
        reserve['adaptive_auto_rejection_reason']='Немає допустимого номінального основного сценарію'
        return result
    base_metrics=(nominal_base.get('morning_reserve') or {}).get('comfort_deficit') or {}
    budget=settings.get('cycle_energy_budget')
    rejected=set()
    rejection_evidence=[]
    deadline=monotonic()+.25
    prefer_night=settings.get('strategy')=='Переважно вночі'
    best=None;best_extra=();best_metrics=None;best_energy=None

    def evaluate(proposal,extra):
        nonlocal best,best_extra,best_metrics,best_energy
        candidate_minutes=sum(b-a for a,b in extra)/60.
        def reject(reason):
            rejected.add(reason)
            rejection_evidence.append((candidate_minutes,reason))
            return False
        if monotonic()>=deadline:
            return reject('timeout')
        if any(c-b<900 and ((a,b) not in runs or (c,d) not in runs)
               for (a,b),(c,d) in zip(proposal,proposal[1:])):
            return reject('pause')
        candidate=replay(now,room,floor,outside,fire,model,weather,nominal_settings,
                         [dict(start=a,end=b) for a,b in proposal],result['split_comfort_applied'],
                         power_kw,**replay_options)
        if candidate is None:
            return reject('safety')
        simulated=[s for row in candidate['_calculation_curve'] for s in row['heat_segments']]
        if heat_runs(simulated)!=proposal:
            return reject('retention')
        # A short boundary fragment can be a safe extension of an existing
        # session (for example the plan begins one minute after the window).
        # The combined physical session remains above the minimum. An
        # isolated short session, however, is never accepted.
        report_extra=[]
        for extra_start,extra_end in extra:
            if extra_end-extra_start>=600:
                report_extra.append((extra_start,extra_end));continue
            if not any(abs(extra_end-base_start)<=.001 or abs(extra_start-base_end)<=.001
                       for base_start,base_end in runs):
                return reject('minimum_session')
            report_extra.append((extra_start,extra_end))
        extra=tuple(report_extra)
        if not extra:
            return reject('minimum_session')
        metrics=(candidate.get('morning_reserve') or {}).get('comfort_deficit') or {}
        if metrics.get('deficit_degree_hours',float('inf'))>=base_metrics.get('deficit_degree_hours',float('inf'))-.01:
            return reject('no_deficit_reduction')
        if metrics.get('day_deficit_degree_hours',float('inf'))>base_metrics.get('day_deficit_degree_hours',float('inf'))+.001:
            return reject('day_deficit')
        if metrics.get('night_deficit_degree_hours',float('inf'))>base_metrics.get('night_deficit_degree_hours',float('inf'))+.001:
            return reject('night_deficit')
        if metrics.get('comfort_minutes',0.)<base_metrics.get('comfort_minutes',0.)-.01:
            return reject('comfort')
        if metrics.get('day_max_shortfall',float('inf'))>base_metrics.get('day_max_shortfall',float('inf'))+.001:
            return reject('day_shortfall')
        if metrics.get('minimum_before_next_heat',float('-inf'))<base_metrics.get('minimum_before_next_heat',float('-inf'))-.001:
            return reject('minimum')
        if budget:
            used=sum(s['power_kw']*max(0.,min(s['end'],budget['end'])-
                      max(s['start'],budget['start']))/3600 for s in simulated)
            if used>budget['remaining_kwh']+.001:
                return reject('budget')
        minutes=sum(b-a for a,b in extra)/60
        score=(metrics['deficit_degree_hours'],-minutes)
        if best is None or score<(best_metrics['deficit_degree_hours'],-sum(b-a for a,b in best_extra)/60):
            best,best_extra,best_metrics,best_energy=candidate,extra,metrics,candidate['energy']
        return True

    # Try the complete available scenario before accepting any partial one.
    full_extra=_interval_difference(full,runs)
    full_accepted=evaluate(full,full_extra)
    if not full_accepted:
        gaps=sorted(extras,key=lambda gap:(gap[1]-gap[0],gap[1]),reverse=True)
        # Prefer coverage of several safe gaps over searching many trims
        # of the first one while untouched night windows remain.
        if prefer_night:
            for a,b in gaps:
                if monotonic()>=deadline:break
                current=runs
                # The comparison horizon extends beyond the visible 24 h.
                if best:
                    current=heat_runs(s for row in best['_calculation_curve'] for s in row['heat_segments'])
                proposal=heat_runs(dict(start=x,end=y) for x,y in (*current,(a,b)))
                evaluate(proposal,_interval_difference(proposal,runs))
        for gap_start,gap_end in gaps:
            if monotonic()>=deadline:break
            gap_minutes=(gap_end-gap_start)/60
            variants=[(gap_start,gap_end)]
            step=15 if gap_minutes>=30 else 5
            max_minutes=int(gap_minutes//step)*step
            durations=range(max_minutes-step,9,-step) if max_minutes>=step else ()
            for minutes in durations:
                duration=minutes*60
                variants.extend(((gap_start,gap_start+duration),(gap_end-duration,gap_end)))
            for a,b in variants:
                if b-a<600:continue
                seed=heat_runs(s for row in best['_calculation_curve'] for s in row['heat_segments']) if prefer_night and best else runs
                proposal=heat_runs([dict(start=x,end=y) for x,y in (*seed,(a,b))])
                extra=_interval_difference(proposal,runs)
                evaluate(proposal,extra)
                if monotonic()>=deadline:break

    if best is None:
        last_reason=max(rejection_evidence,key=lambda item:item[0])[1] if rejection_evidence else None
        reason=('Бюджет циклу не дозволяє безпечно використати весь залишок' if last_reason=='budget' else
                'Доступна пауза між сеансами менша за 15 хвилин' if last_reason=='pause' else
                'Доступні частини коротші за мінімальну тривалість сеансу' if last_reason=='minimum_session' else
                'Перевірені кандидати не зменшують прогнозований тепловий дефіцит' if 'no_deficit_reduction' in rejected else
                'Кандидати порушують чинні температурні або часові обмеження')
        reserve['adaptive_auto_rejection_reason']=reason
        return result
    if prefer_night:
        best,best_extra,guaranteed=trim_assisted_day(
            now,room,floor,outside,fire,model,weather,settings,power_kw,result,best,best_extra,
            runs,left,right,nominal_settings,replay_options,deadline)
        if guaranteed is not None:
            result.update(guaranteed,plan_stable=False,plan_id=uuid4().hex,
                          parent_plan_id=result.get('plan_id'),
                          outage_shifted=result.get('outage_shifted',False),
                          outage_preheat=result.get('outage_preheat',False))
            apply_search_diagnostics(now,settings,result)
            reserve=result['morning_reserve']
        best_energy=best['energy']
        best_metrics=best['morning_reserve']['comfort_deficit']
        result['intended_night_plan']=intended_night_plan(best,best_extra)
    remaining=max(0.,reserve.get('available_cycle_minutes',0.)-
                     reserve.get('planned_cycle_minutes',0.)-
                     sum(b-a for a,b in best_extra)/60.)
    remainder_reason=None
    if remaining>.5:
        last_reason=max(rejection_evidence,key=lambda item:item[0])[1] if rejection_evidence else None
        remainder_reason=('Бюджет циклу' if last_reason=='budget' else
                          'Пауза між сеансами менша за 15 хвилин' if last_reason=='pause' else
                          'Мінімальна тривалість сеансу' if last_reason=='minimum_session' else
                          'Ліміт часу пошуку' if last_reason=='timeout' else
                          'Немає іншого сценарію, що зменшує дефіцит без погіршення нічного або денного результату'
                          if last_reason in {'no_deficit_reduction','day_deficit','night_deficit','comfort','day_shortfall','minimum'} else
                          'Немає іншого допустимого сценарію за чинними обмеженнями')
    reserve['adaptive_auto_opportunity']=dict(conditional=True,created_at=now.timestamp(),
        cycle_start=reserve['cycle_start'],cycle_end=right,model_version=model.get('version'),
        equipment_version=settings.get('equipment_version'),upper_kw=forecast_upper_power(profile),
        intervals=[dict(start=a,end=b) for a,b in best_extra],minutes=round(sum(b-a for a,b in best_extra)/60,2),
        expected_total_kwh=best_energy,expected_minimum=best['minimum'],
        expected_deficit_degree_hours=best_metrics['deficit_degree_hours'],
        remainder_reason=remainder_reason,
        reason='Умовний AUTO: додатковий нагрів лише за безпечними фактичними вимірами')
    return result


def night_period_deficits(now,forecast,settings,left,right,until,*,following=None):
    """Integrate by local period, optionally separating the next night."""
    previous=now.timestamp()
    periods=[(previous,left),(left,right),(right,until)]
    if following is not None and following<until:
        periods[2:]=[(right,following),(following,until)]
    totals=[0.]*len(periods)
    for row in forecast['_calculation_curve']:
        for point in row['_fine']:
            stop=min(point['ts'],until)
            for period,(a,b) in enumerate(periods):
                begin,end=max(a,previous),min(b,stop)
                if end>begin:
                    when=datetime.fromtimestamp((begin+end)/2,now.tzinfo)
                    _,lower,_,_=comfort_at(when,settings)
                    lower=planning_lower_at(when,settings,lower)
                    totals[period]+=max(0.,lower-point['temperature'])*(end-begin)/3600
            previous=stop
            if stop>=until:
                return totals
    return totals


def trim_assisted_day(now,room,floor,outside,fire,model,weather,settings,power_kw,base,best,extra,
                      runs,left,right,nominal_settings,replay_options,deadline):
    """Use the nominal night to test whether an executable day tail still helps."""
    segments=best['_calculation_curve']
    combined=heat_runs(s for row in segments for s in row['heat_segments'])
    until=base['morning_reserve']['assessment_until']
    limit=night_period_deficits(now,best,settings,left,right,until)
    min_temperature=best['minimum']
    budget=settings.get('cycle_energy_budget')
    selected=None
    # Post-night tails first, then pre-night tails. Preserve the start of any
    # daytime recovery, and preserve all intended night heat in every trial.
    edges=[(max(a,right),b) for a,b in reversed(combined) if b>right]
    edges += [(a,min(b,left)) for a,b in reversed(combined) if a<left]
    for a,b in edges:
        for length in (b-a, min(900., b-a)):
            if monotonic()>=deadline:
                return best,extra,selected
            if length<.01:
                continue
            cut=((b-length,b),)
            proposal=_interval_difference(combined,cut)
            guaranteed=_interval_difference(runs,cut)
            if proposal==combined or any(y-x<600 for x,y in proposal):
                continue
            candidate=replay(now,room,floor,outside,fire,model,weather,nominal_settings,
                [dict(start=x,end=y) for x,y in proposal],base['split_comfort_applied'],power_kw,**replay_options)
            if candidate is None or heat_runs(s for row in candidate['_calculation_curve'] for s in row['heat_segments'])!=proposal:
                continue
            deficits=night_period_deficits(now,candidate,settings,left,right,until)
            # 0.02 °C·h per period is at most 0.02 °C over an hour.
            # Also cap the change in worst shortfall to avoid a brief deep dip.
            if any(after>before+.02 for after,before in zip(deficits,limit)):
                continue
            if candidate['minimum']<min_temperature-.05:
                continue
            safe=replay(now,room,floor,outside,fire,model,weather,settings,
                [dict(start=x,end=y) for x,y in guaranteed],base['split_comfort_applied'],power_kw,**replay_options)
            if safe is None or heat_runs(s for row in safe['_calculation_curve'] for s in row['heat_segments'])!=guaranteed:
                continue
            if budget and any(sum(
                    s['power_kw']*max(0.,min(s['end'],budget['end'])-max(s['start'],budget['start']))/3600
                    for row in plan['_calculation_curve'] for s in row['heat_segments'])
                    >budget['remaining_kwh']+.001 for plan in (safe,candidate)):
                continue
            offer=_interval_difference(proposal,guaranteed)
            if any(x<left or y>right for x,y in offer):
                continue
            best,extra,selected,combined,runs=candidate,offer,safe,proposal,guaranteed
            break
    return best,extra,selected


def intended_night_plan(forecast,extra):
    """Compact nominal projection; the adaptive intervals never enter the reference."""
    segments=[]
    for s in (s for row in forecast['_calculation_curve'] for s in row['heat_segments']):
        a,b=s['start'],s['end']
        cuts=sorted({a,b,*[t for interval in extra for t in interval if a<t<b]})
        for x,y in zip(cuts,cuts[1:]):
            adaptive=any(left<=x and y<=right for left,right in extra)
            segments.append(dict(s,start=x,end=y,kwh=s['kwh']*(y-x)/(b-a),
                                 conditional=s['conditional'] or adaptive,adaptive_auto=adaptive))
    curve=[{k:v for k,v in row.items() if k not in ('heat_segments','_fine','comfort_zone')}
           for row in forecast['curve']]
    public_end=curve[-1]['ts']
    outlook=[{k:row[k] for k in ('ts','temperature','kwh')} for row in forecast['_calculation_curve']]
    return dict(curve=curve,heat_segments=[s for s in segments if s['end']<=public_end],
                energy=forecast['energy'],minimum=forecast['minimum'],
                outlook=outlook,outlook_segments=segments)


def adaptive_auto_safe(now,room,floor,probe,outside,fire,model,weather,settings,offer,return_limit=50.):
    """A live, short worst-case heat+coast check for an advisory opportunity.

    The continuous upper power is NOT reduced. Re-evaluate from current
    measurements at every tick and again before dispatch. No authority here.
    """
    stamp=now.timestamp();profile=settings.get('modulation_profile') or {}
    if (not isinstance(offer,dict) or not offer.get('conditional') or not provisional_auto(profile)
            or not model.get('validated') or offer.get('model_version')!=model.get('version')
            or offer.get('equipment_version')!=settings.get('equipment_version')
            or not all(number(x) is not None for x in (room,floor,probe,outside,return_limit))
            or (settings.get('actuator') or {}).get('safety_stop')):
        return False
    issued=number(offer.get('created_at'));upper_kw=forecast_upper_power(profile)
    cycle=heating_cycle(now,settings)
    if (issued is None or not 0<=stamp-issued<=600 or upper_kw!=offer.get('upper_kw')
            or not cycle or any(offer.get(k)!=cycle[k] for k in ('cycle_start','cycle_end'))
            or not cycle['cycle_start']<=stamp<cycle['cycle_end']
            or not any(a['start']<=stamp<a['end'] for a in offer.get('intervals',[]))):
        return False
    limit=min(50.,return_limit)
    if not 0<probe<limit or not 0<floor<limit:
        return False
    actuator=settings.get('actuator') or {}
    active=actuator.get('action')=='heat'
    if not active and stamp-(number(actuator.get('changed_at')) or 0.)<900:
        return False
    end=cycle['cycle_end']
    data=availability(settings.get('outage_schedule') or {},stamp,end)
    outages=data.get('outages',[]) if data.get('valid') else []
    if blocked(stamp,stamp+15,outages):
        return False
    end=min([end]+[o['start'] for o in outages if o['start']>stamp])
    duration=min(600.,end-stamp)
    if duration<15 or (not active and duration<600):
        return False
    budget=settings.get('cycle_energy_budget') or {}
    if budget and (number(budget.get('remaining_kwh')) is None or
                   budget['remaining_kwh']<upper_kw*duration/3600):
        return False
    # Do not rely on forecast cooling to authorize heating near the return limit.
    if max(floor,probe)+max(0.,model['heat_gain'])*upper_kw*duration/3600>=limit:
        return False
    context=ForecastContext(now,weather,outside,model,settings)
    r,f=room,max(floor,probe)
    fire_upper=max(0.,number(settings.get('fire_upper_delta',fire)) or 0.)
    # A full worst-case minimum run, then the established three-hour
    # thermal coast. No assumption of a lower AUTO stage.
    elapsed=0.
    while elapsed<duration+10800:
        heat=elapsed<duration
        dt=min(300.,(duration if heat else duration+10800)-elapsed)
        tm=datetime.fromtimestamp(stamp+elapsed,now.tzinfo)
        _,_,hi,zone=comfort_at(tm,settings)
        if r>=safe_upper(hi,zone,settings) or f>=limit:
            return False
        _,_,out,gains=context.at(tm)
        r,f=context.integrate(r,f,out,upper_kw if heat else 0.,
            model['fire_gain']*fire_upper*math.exp(-elapsed/7200),dt/3600,gains[1])
        elapsed+=dt
        _,_,hi,zone=comfort_at(datetime.fromtimestamp(stamp+elapsed,now.tzinfo),settings)
        if r>=safe_upper(hi,zone,settings) or f>=limit:
            return False
    return True


def stress_scenarios(now,room,floor,outside,fire,model,weather,settings,nominal,power_kw=3.):
    """Frozen-plan sensitivity, never an outage prediction or an actuation request."""
    rows=[]
    calculation=nominal.get('_calculation_curve')
    segments=([s for r in calculation for s in r['heat_segments']] if calculation is not None else
              nominal.get('heat_segments',[]))
    context=nominal.get('morning_reserve')
    delta=max(0.,min(10.,number(settings.get('risk_cold_delta')) if number(settings.get('risk_cold_delta')) is not None else 2.))
    low_solar={**(settings.get('environment') or {}),'solar':{}}
    cold=[dict(r,temperature=r['temperature']-delta) for r in weather]
    cases=[('cold_low_solar',dict(settings,environment=low_solar),segments,outside-delta,cold)]
    data=settings.get('outage_schedule') or {}
    if data.get('mode')=='unknown' or data.get('emergency'):
        end=(context or {}).get('cycle_end',now.timestamp()+86400)
        for key,default in (('risk_blackout_short_minutes',60),('risk_blackout_long_minutes',120)):
            minutes=max(5.,min(480.,number(settings.get(key)) or default))
            start=max(now.timestamp(),end-minutes*60);trimmed=[]
            for segment in segments:
                for a,b in ((segment['start'],min(start,segment['end'])),(max(end,segment['start']),segment['end'])):
                    if b>a:trimmed.append(dict(segment,start=a,end=b))
            outage=dict(data,mode='scheduled',valid=True,outages=[*data.get('outages',[]),dict(start=start,end=end)])
            # Evaluate curtailed delivery, even when it can no longer meet the
            # nominal minimum run. This never changes the actual plan's policy.
            cases.append(('blackout_'+format(minutes,'g'),dict(settings,outage_schedule=outage,morning_min_minutes=0),trimmed,outside,weather))
    for name,scenario,requests,out,weather_rows in cases:
        result=replay(now,room,floor,out,fire,model,weather_rows,scenario,requests,
                      nominal.get('split_comfort_applied',False),power_kw,reserve_checked=True,context_override=context,
                window_extensions=approved_extensions(settings,nominal),
                day_window=nominal.get('day_insurance_window'))
        rows.append(dict(name=name,hypothetical=True,scope='frozen_plan_without_replanning',
            assessment_until=(context or {}).get('assessment_until',now.timestamp()+86400),
            available=result is not None,energy=result.get('energy') if result else None,
            minimum=result.get('minimum') if result else None,maximum=result.get('maximum') if result else None,
            deficit_degree_hours=(result.get('morning_reserve') or {}).get('deficit_degree_hours') if result else None,
            reason=None if result else 'Scenario violates existing safety or exception constraints'))
    return rows


def equivalent_night_plan(current, candidate, stamp):
    """Prefer a freshly replayed safe schedule only for negligible future shifts."""
    left,right=(p.get('morning_reserve') or {} for p in (current,candidate))
    if (not left.get('assessment_until') or left['assessment_until']!=right.get('assessment_until')
            or current.get('day_insurance_window')!=candidate.get('day_insurance_window')
            or current.get('approved_window_extensions')!=candidate.get('approved_window_extensions')):
        return False
    for x,y,field,limit in ((current,candidate,'energy',.05),(current,candidate,'minimum',.01),
                            (current,candidate,'maximum',.01),(left,right,'deficit_degree_hours',.005),
                            (left,right,'night_deficit_degree_hours',.005),(left,right,'day_max_shortfall',.005),
                            (left,right,'overheat_degree_hours',0.)):
        if number(x.get(field)) is None or number(y.get(field)) is None or abs(x[field]-y[field])>limit:
            return False
    def runs(plan):
        rows=plan.get('_calculation_curve')
        segments=([s for r in rows for s in r['heat_segments']] if rows else plan.get('heat_segments',[]))
        return heat_runs(segments)
    old,new=runs(current),runs(candidate)
    return bool(old and len(old)==len(new) and all(
        (a,b)==(c,d) or (min(a,c)>stamp+900 and max(abs(a-c),abs(b-d))<300)
        for (a,b),(c,d) in zip(old,new)))


def _stable_exchange(now, settings, current, alternative):
    """At equal deficit only replace a day tail, never move commitments."""
    if alternative.get('local_search_status') not in ('shifted','improved'):
        return False
    reserve=current['morning_reserve']
    left,right,following=reserve['cycle_start'],reserve['cycle_end'],reserve['next_allowed_heat_at']
    old,new=(heat_runs(s for row in p['_calculation_curve'] for s in row['heat_segments'])
             for p in (current,alternative))
    added,removed=_interval_difference(new,old),_interval_difference(old,new)
    if (not added or not removed or any(a<left or b>right for a,b in added)
            or any(a<right or b>following for a,b in removed)
            or (old and old[0][0]<=now.timestamp() and old[0]!=new[0])):
        return False
    return _better_exchange(now,settings,current,alternative)


def stable_plan(now, room, floor, outside, fire, model, weather, settings, power_kw=9., previous=None,
                *, include_auto_opportunity=True):
    settings=night_priority_settings(settings)
    prefer_night=settings.get('strategy')=='Переважно вночі'
    args = now,room,floor,outside,fire,model,weather,settings,power_kw
    failures=[]

    def search():
        forecast_context = ForecastContext(now,weather,outside,model,settings)
        baseline = optimise(*args,forecast_context=forecast_context,failures=failures)
        if baseline is None:
            return None
        try:
            refined=refine_night_plan(*args,baseline,forecast_context=forecast_context)
            return insure_day(*args,refined,forecast_context)
        except Exception:
            fallback = dict(baseline,local_search_status='failed')
            if baseline.get('morning_reserve'):
                fallback['morning_reserve'] = dict(baseline['morning_reserve'])
            return apply_search_diagnostics(now,settings,fallback)

    reason='Перший план'
    improved=None
    if previous:
        # Compare with the last optimisation, not the previous 5-minute sample.
        # Small changes therefore accumulate and cannot freeze the plan forever.
        small=(0<=now.timestamp()-previous['at'] and
               abs(room-expected(previous,now.timestamp(),'temperature','room'))<.25 and
               abs(floor-expected(previous,now.timestamp(),'return','floor'))<1. and
               abs(outside-previous['outside'])<1. and abs(fire-previous['fire'])<1. and
               model==previous['model'] and policy(settings)==previous['policy'])
        changed_weather=(bool(weather)!=bool(previous['weather']) or any(
            abs(x['temperature']-outdoor_at(previous['weather'],
                datetime.fromtimestamp(x['ts'],now.tzinfo),previous['outside']))>=1.
            for x in weather if x['ts']>=now.timestamp()))
        changed_power=any(abs(modulation_power(t,settings.get('modulation_profile'),return_offset=settings.get('modulation_return_offset',0.))-
                             modulation_power(t,previous.get('profile'),return_offset=previous.get('return_offset',0.)))>=1.5
                          for t in (floor,floor+2,floor+4))
        changed_gain=any(abs(gain_at(now+timedelta(hours=h),weather,settings)-
                            gain_at(now+timedelta(hours=h),weather,
                                    {'environment':previous.get('environment',{})}))>=.1
                         for h in (0,3,12,18))
        if small and prefer_night:
            previous_time=datetime.fromtimestamp(previous['at'],now.tzinfo)
            small=heating_cycle(previous_time,settings)==heating_cycle(now,settings)
        if small and not changed_weather and not changed_power and not changed_gain:
            key=search_input_key(now,room,floor,outside,fire,model,weather,settings)
            checked=previous.get('search_check_key')==key
            result=replay(now,room,floor,outside,fire,model,weather,settings,
                          previous['segments'],previous['split'],power_kw,reserve_checked=checked,
                          window_extensions=approved_extensions(settings,previous),
                          day_window=previous.get('day_insurance_window'))
            budget=settings.get('cycle_energy_budget') or {}
            if result and budget:
                remaining=sum(s.get('kwh',0.)*max(0.,min(s['end'],budget['end'])-max(s['start'],budget['start']))/
                    max(1.,s['end']-s['start']) for row in result.get('_calculation_curve',result['curve']) for s in row['heat_segments'])
                if remaining>budget['remaining_kwh']+.05:result=None
            if result and prefer_night:
                remaining=[s for s in previous['segments'] if s['end']>now.timestamp()]
                night=[s for s in remaining if night_only_segment(s,now.tzinfo)]
                if len(night)!=len(remaining):
                    counterfactual=replay(now,room,floor,outside,fire,model,weather,settings,
                        night,previous['split'],power_kw,reserve_checked=checked)
                    if counterfactual is not None:
                        def deficit(candidate):
                            until=(candidate.get('morning_reserve') or {}).get('assessment_until',now.timestamp()+86400)
                            return trajectory_metrics(now,room,candidate.get('_calculation_curve',candidate['curve']),settings,until,0.)['deficit_degree_hours']
                        if deficit(counterfactual)<=deficit(result)+.01:
                            # Re-run the normal night-first optimiser instead of
                            # persisting a stale daytime plan/reference.
                            result=None
            if result and result['maximum']<=max(settings['upper'],room)+.01:
                reserve=result.get('morning_reserve',{})
                improved=None
                result.update(previous.get('search',{}))
                if not checked and 'fireplace_upper' in (result.get('candidate_rejections') or {}):
                    result['candidate_rejections'] = {k:v for k,v in result['candidate_rejections'].items()
                                                      if k!='fireplace_upper'}
                for name in ('outage_shifted','outage_preheat'):
                    result[name]=previous.get(name,False)
                if settings.get('split_comfort') and 'night_target' in settings and reserve.get('deficit_degree_hours',0)>.00001 and not checked:
                    alternative=search()
                    other=(alternative or {}).get('morning_reserve',{}).get('deficit_degree_hours',0)
                    if (alternative is not None
                            and (other<reserve['deficit_degree_hours']-.00001
                                 or prefer_night and _stable_exchange(now,settings,result,alternative))
                            and not (prefer_night and equivalent_night_plan(result,alternative,now.timestamp()))):
                        improved=alternative
                    elif alternative is not None:
                        fields=(*SEARCH_FIELDS,'candidate_rejections')
                        if prefer_night and alternative.get('local_search_status')=='shifted':
                            # A rejected alternative did not shift the retained plan.
                            fields=tuple(k for k in fields if not k.startswith('local_'))
                        result.update({k:alternative.get(k) for k in fields})
                        previous=dict(previous,search_check_key=key,
                            search={k:result.get(k) for k in (*SEARCH_FIELDS,'candidate_rejections')})
                apply_search_diagnostics(now,settings,result)
                if improved is None:
                    result.update(stability_reason=('Розширений пошук не знайшов кращого запасу; перевірку збережено'
                                      if reserve.get('deficit_degree_hours',0)>.00001 else
                                      'Невеликі зміни вимірів; часи сеансів збережено'),
                                  plan_id=previous.get('plan_id') or uuid4().hex,
                                  parent_plan_id=previous.get('parent_plan_id'))
                    # Persist the identifier even when upgrading a legacy reference.
                    previous=dict(previous,plan_id=result['plan_id'])
                    if include_auto_opportunity:
                        attach_auto_opportunity(*args,result)
                        if not result['plan_stable']:
                            previous=reference(now,room,floor,outside,fire,model,weather,settings,result)
                    return result,previous
        reason='Нові умови, зміна запасу тепла або обмежень — план перебудовано'
    result=improved if improved is not None else search()
    if result is None:
        # A physical continuation is decided by the live safety arbiter.
        # This comparison assumes zero additional boiler input.
        coast_settings=dict(settings,actuator=None,morning_min_minutes=0)
        coast=replay(now,room,floor,outside,fire,model,weather,coast_settings,[],False,
                     power_kw,reserve_checked=True)
        coast.update(planning_status='no_feasible_plan',search_status='search_exhausted',search_failures=failures,
                     plan_stable=False,stability_reason='Пошук не знайшов допустимого плану. Прогноз без додаткового нагріву.',
                     plan_id=None,plan_fact_reporting_only=True)
        return coast,None
    same_sessions=False
    if previous and previous.get('plan_id') and previous['policy'].get('strategy')!=settings.get('strategy'):
        stamp=now.timestamp()
        old_runs=heat_runs(dict(s,start=max(stamp,s['start'])) for s in previous['segments'] if s['end']>stamp)
        new_runs=heat_runs(s for row in result.get('_calculation_curve',result['curve']) for s in row['heat_segments'])
        same_sessions=old_runs==new_runs
    result.update(plan_stable=False,stability_reason=reason,
                  plan_id=previous['plan_id'] if same_sessions else uuid4().hex,
                  parent_plan_id=previous.get('parent_plan_id' if same_sessions else 'plan_id') if previous else None)
    if include_auto_opportunity:
        attach_auto_opportunity(*args,result)
    return result,reference(now,room,floor,outside,fire,model,weather,settings,result)



def recommend_power(now,room,floor,outside,fire,model,weather,settings,calibrations=None):
    """Three bounded searches on identical inputs, never three command writers."""
    alternatives=[]
    forecast=ForecastContext(now,weather,outside,model,settings)
    for kw in (3,6,9):
        mode='fixed_'+str(kw)
        calibration=power_profile(mode,calibrations,{},settings.get('equipment_version'))
        scenario=dict(settings,modulation_profile=calibration,modulation_anchor=None)
        result=optimise(now,room,floor,outside,fire,model,weather,scenario,kw,forecast_context=forecast)
        reserve=(result or {}).get('morning_reserve') or {}
        feasible=bool(result and (reserve.get('predicted_sufficient') if reserve else not result.get('comfort_shortfall')))
        alternatives.append(dict(mode=mode,nominal_kw=kw,found=bool(result),feasible=feasible,
            calibrated=bool(calibration.get('validated')),minimum=(result or {}).get('minimum'),
            deficit_degree_hours=reserve.get('deficit_degree_hours'),energy_kwh=(result or {}).get('energy'),
            change_before=min((s['start'] for s in (result or {}).get('heat_segments',[]) if s['start']>now.timestamp()),default=None)))
    chosen=next((a for a in alternatives if a['feasible']),None)
    bound=None
    if not chosen:
        r,f=room,floor;allowed_seconds=0.;first_shortfall=None
        context=reserve_context(now,settings,model)
        finish=(context or {}).get('assessment_until',now.timestamp()+86400)
        data=availability(settings.get('outage_schedule') or {},now.timestamp(),finish)
        outages=data.get('outages',[]) if data.get('valid') else []
        stamp=now.timestamp()
        while stamp<finish:
            end=min(stamp+300,finish);when=datetime.fromtimestamp(stamp,now.tzinfo)
            allowed=(settings.get('strategy')!='Тільки в дозволені години' or in_window(when,settings['start'],settings['end'])) and not blocked(stamp,end,outages)
            allowed_seconds+=end-stamp if allowed else 0.
            r,f=forecast_step(r,f,outdoor_at(weather,when,outside),9. if allowed else 0.,
                fire*math.exp(-(stamp-now.timestamp())/7200),model,(end-stamp)/3600,when,weather,settings)
            _,lower,_,_=comfort_at(datetime.fromtimestamp(end,now.tzinfo),settings)
            if r<lower-.001 and first_shortfall is None:first_shortfall=end
            stamp=end
        bound=dict(allowed_minutes=allowed_seconds/60,first_shortfall=first_shortfall,
            optimistic_maximum_kw=9.,upper_and_storage_limits_relaxed=True,
            assumptions='Чинна теплова модель, задана погода; 9 кВт у кожний доступний інтервал; невідома мережа умовно доступна')

    return dict(created_at=now.isoformat(),mode=chosen['mode'] if chosen else None,
        status='feasible_found' if chosen else 'no_available_interval' if bound and not bound['allowed_minutes'] else 'model_bound_insufficient' if bound and bound['first_shortfall'] else 'search_not_found',
        confidence='validated_scenario' if chosen and chosen['calibrated'] else 'conditional_nominal_assumption',
        reason='Знайдено план за зазначеної потужності; змініть фізичний режим вручну за потреби' if chosen else
            'Пошук не знайшов допустимого плану; вищий режим може не допомогти через межі або відключення',
        change_before=chosen['change_before'] if chosen else None,alternatives=alternatives,
        physical_impossibility_proven=False,model_bound=bound,
        model_insufficiency_proven=bool(bound and bound['first_shortfall']))


def background_plan_worker(now,room,floor,outside,fire,model,weather,settings,*,power_kw=3.,previous=None,
                           plan_fn=stable_plan,replay_fn=replay,reference_fn=reference):
    """Calculate and revalidate the published plan entirely in the executor."""
    if any(number(value) is None for value in (room,floor,outside,fire,power_kw)):
        return dict(status='invalid_inputs',reason='non_finite_thermal_input')
    original,anchor=plan_fn(now,room,floor,outside,fire,model,weather,settings,
                           power_kw=power_kw,previous=previous,include_auto_opportunity=False)
    if anchor is None:
        return dict(status='no_feasible_plan',forecast=original,reference=None)
    fresh=replay_fn(now,room,floor,outside,fire,model,weather,settings,anchor['segments'],
                   anchor['split'],power_kw,reserve_checked=True,
                   window_extensions=approved_extensions(settings,anchor),
                   day_window=anchor.get('day_insurance_window'))
    if fresh is None:
        return dict(status='replay_rejected',forecast=original)
    fresh['plan_fact_reporting_only']=True
    for name in (*SEARCH_FIELDS,'candidate_rejections','plan_id','parent_plan_id',
                 'plan_stable','outage_shifted','outage_preheat','split_reason'):
        if name in original:fresh[name]=original[name]
    apply_search_diagnostics(now,settings,fresh)
    fresh=attach_auto_opportunity(now,room,floor,outside,fire,model,weather,settings,power_kw,fresh)
    if not fresh.get('plan_stable'):
        anchor=reference_fn(now,room,floor,outside,fire,model,weather,settings,fresh)
    return dict(status='ready',forecast=fresh,reference=anchor)
