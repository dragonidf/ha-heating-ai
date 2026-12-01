"""A sensor dropout or fireplace threshold crossing is not house heating."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import unittest
import ast
import inspect
import re
from jinja2 import Environment
import heating_learning_windows as learning

ROOMS=('sensor.room_a','sensor.room_b','climate.thermostat','sensor.fireplace')
NOW=datetime(2026,12,1,12,tzinfo=timezone.utc)
SOURCE="{% set ts = as_timestamp(now()) %}\n{% set ns = namespace(values=[], living=none) %}\n{% for e in [states.sensor.room_a, states.sensor.room_b] %}\n  {% set v = e.state | float(none) %}\n  {% set age = ts - as_timestamp(e.last_reported, 0) %}\n  {% if v is not none and 5 <= v <= 40 and 0 <= age <= 7200 %}\n    {% set ns.values = ns.values + [v] %}\n    {% if e.entity_id == 'sensor.room_a' %}\n      {% set ns.living = v %}\n    {% endif %}\n  {% endif %}\n{% endfor %}\n{% set e = states.climate.thermostat %}\n{% set v = state_attr('climate.thermostat', 'current_temperature') | float(none) %}\n{% if e.state not in ['unknown', 'unavailable'] and v is not none and 6 <= v <= 41 and 0 <= ts - as_timestamp(e.last_reported, 0) <= 1800 %}\n  {% set ns.values = ns.values + [v - 1] %}\n{% endif %}\n{% set count = ns.values | count %}\n{% set e = states.sensor.fireplace %}\n{% set v = e.state | float(none) %}\n{% if ns.living is not none and v is not none and 5 <= v <= 40 and 0 <= ts - as_timestamp(e.last_reported, 0) <= 7200 and v <= ns.living + 1 %}\n  {% set ns.values = ns.values + [v] %}\n{% endif %}\n{{ (ns.values | average | round(2)) if count >= 2 else none }}"
CFG={'room_dependencies':tuple(sorted(ROOMS)), 'thermostat':ROOMS[2], 'fireplace':ROOMS[3],
     'observation_cohort':'new', 'observation_templates':{'template':(SOURCE,None)}}


def record(entity,value,age=0):
    return {'entity_id':entity,'state':'off' if entity.startswith('climate.') else str(value),
            'attributes':{'current_temperature':value} if entity.startswith('climate.') else {},
            'last_reported':(NOW-timedelta(seconds=age)).isoformat()}


class Attr(dict):
    __getattr__=dict.__getitem__


def render(records):
    groups=Attr()
    for entity,row in records.items():
        domain,key=entity.split('.')
        groups.setdefault(domain,Attr())[key]=Attr(row)
    env=Environment()
    env.filters['average']=lambda xs:sum(xs)/len(xs)
    env.filters['float']=lambda x,default=None: learning.number(x) if learning.number(x) is not None else default
    return env.from_string(SOURCE).render(states=groups,now=lambda:NOW,
        as_timestamp=lambda x,default=0:x.timestamp() if isinstance(x,datetime) else datetime.fromisoformat(x).timestamp(),
        state_attr=lambda e,k:records[e]['attributes'].get(k))


class MeanTest(unittest.TestCase):
    def test_recognition(self):
        self.assertEqual(learning.adaptive_mean_sources(CFG),(*ROOMS,1))
        self.assertEqual(learning.adaptive_mean_sources({**CFG,'observation_templates':
            {'template':(SOURCE.replace('+ 1 %}','+ 2 %}'),None)}}),(*ROOMS,2))
        self.assertEqual(learning.adaptive_mean_sources({**CFG,'observation_templates':
            {'template':(SOURCE.replace('[v - 1]','[v]'),None)}}),())

    def test_matches_helper_and_survives_one_missing_source(self):
        base=dict(zip(ROOMS,[23.,21.,22.,24.]))
        for fire,child_age,therm_age,living_age in [(24,0,0,0),(24.01,0,0,0),(24,7201,0,0),
                (24,0,1801,0),(24,0,0,7201),(24,7201,1801,0)]:
            values={**base,ROOMS[3]:fire}; ages=dict(zip(ROOMS,[living_age,child_age,therm_age,0]))
            records={e:record(e,v,ages[e]) for e,v in values.items()}
            members,value=learning.adaptive_mean_members((*ROOMS,1),records.get,NOW.timestamp())
            self.assertEqual(learning.number(render(records).strip()),value)
            if child_age>7200 and therm_age==0 and living_age==0:
                self.assertTrue(members);self.assertNotIn(ROOMS[1],members)
            if fire>24:self.assertNotIn(ROOMS[3],members)
            if fire==24 and child_age==therm_age==living_age==0:self.assertIn(ROOMS[3],members)

    def test_learning_boundary(self):
        path=Path(__file__).resolve().parents[1]/'custom_components/heating_ai_legacy/production.py'
        tree=ast.parse(path.read_text());node=next(n for n in ast.walk(tree)
            if isinstance(n,ast.FunctionDef) and n.name=='_learning_tick')
        ns={'learning':learning,'time':SimpleNamespace(time=lambda:NOW.timestamp()),'uuid4':uuid4,'number':learning.number}
        exec(compile(ast.Module(body=[node],type_ignores=[]),'production.py','exec'),ns)
        records={e:record(e,v) for e,v in zip(ROOMS,[23.,21.,22.,24.])}
        c=SimpleNamespace(cfg=CFG,memory={'plan_reference':{}},_learning_thermal_inputs_ok=True,
            _learning_fit_invalid=False,planning_grid_state='off',voltage_status={},power_quality='unknown',
            equipment_status={},_learning_input_reasons=[],_learning_zero_now=False,_learning_control_mode='auto',
            _learning_generation=0,_learning_breaks=set(),last_sample=1,_learning_epoch='old',raw=lambda k:'auto',
            get_state=lambda e,**kw:records.get(e),
            val=lambda _:learning.adaptive_mean_members((*ROOMS,1),records.get,NOW.timestamp())[1])
        tick=ns['_learning_tick'];tick(c,None,0.,'Вітальня',False,1,False);epoch=c._learning_epoch
        self.assertNotEqual(epoch,'old');self.assertNotIn('plan_reference',c.memory)
        c._learning_fit_invalid=False;c._learning_breaks.clear();tick(c,None,0.,'Вітальня',False,1,False)
        self.assertEqual(epoch,c._learning_epoch);self.assertFalse(c._learning_fit_invalid)
        records[ROOMS[3]]=record(ROOMS[3],24.1);tick(c,None,0.,'Вітальня',False,1,False)
        self.assertNotEqual(epoch,c._learning_epoch);self.assertTrue(c._learning_fit_invalid)
