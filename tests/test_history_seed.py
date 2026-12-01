"""Historical temperature import uses the same bounded adaptive learner."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import heating_learning_windows as l

MODEL=dict(floor_air=.02839661755318365,room_loss=.008192,floor_decay=.248832,
           heat_gain=1.0368,fire_gain=.025,version=7,validated=True)
NOW=datetime(2026,12,1,8,tzinfo=timezone.utc)


class HistorySeed(unittest.TestCase):
    def test_mean_is_recognized_without_guessing_arbitrary_template(self):
        deps=('sensor.room_one','sensor.room_two')
        formula="""{% set a = states('sensor.room_one') | float(none) %}
{% set b = states('sensor.room_two') | float(none) %}
{{ ((a + b) / 2) | round(2) if a is not none and b is not none else none }}"""
        cfg=dict(room_dependencies=deps,observation_templates={'template':(formula,'')})
        self.assertEqual(l.fixed_mean_sources(cfg),deps)
        cfg['observation_templates']['template']=(formula.replace('(a + b) / 2','a + b'),'')
        self.assertEqual(l.fixed_mean_sources(cfg),())

    def test_recorded_rooms_seed_once_without_electrical_assumptions(self):
        start=NOW.timestamp()-14400; end=start+3600
        rows=[[(start,20.),(end,19.6)],[(start,20.),(end,19.6)],
              [(start+i*300,20.5) for i in range(13)],[(start,-10.)],[(start,20.)]]
        w,=l.historical_room_windows(rows,start,end,lambda _:True,timezone.utc)
        self.assertEqual(w['room_start'],20.)
        self.assertEqual(w['room_end'],19.6)
        self.assertTrue(w['historical_room'])
        self.assertEqual(w['equipment'],[None,None,'unknown'])
        self.assertTrue(all(s[2] is None for s in w['steps']))
        with TemporaryDirectory() as d:
            p=Path(d)/'evidence.json'; calls=[]
            def loader():
                calls.append(True)
                return [w]
            result=l.run_learning(p,[],[],MODEL,{},NOW,True,dict(mode='auto',equipment=19,eligible=True),loader)
            self.assertEqual(result['history_seed']['windows'],1,result)
            self.assertGreater(result['proposed']['room_loss'],MODEL['room_loss'])
            l.run_learning(p,[],[],MODEL,{},NOW,True,dict(mode='auto',equipment=19,eligible=True),loader)
            self.assertEqual(len(calls),1)
        rows[4]=[(start,30.)]
        self.assertEqual(l.historical_room_windows(rows,start,end,lambda _:True,timezone.utc),[])
        rows[4]=[(start,20.)]
        self.assertEqual(l.historical_room_windows(rows,start,end,lambda _:False,timezone.utc),[])
        rows[2]=[(start,20.5)]
        self.assertEqual(l.historical_room_windows(rows,start,end,lambda _:True,timezone.utc),[])
