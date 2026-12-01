"""Cold-night recovery regression: synthetic inputs only, no private HA data."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from heating_model import DEFAULT_MODEL, reserve_context
from heating_stability import available_cycle_runs, deficit_fill_variants, heat_runs, replay, refine_night_plan


class DeficitFillTests(TestCase):
    def setUp(self):
        self.now = datetime(2026,1,10,16,0,tzinfo=timezone.utc)
        self.model = dict(DEFAULT_MODEL,validated=True,room_loss=.012,heat_gain=.5)
        self.settings = dict(start='23:00',end='07:00',strategy='Тільки в дозволені години',
            target=21.5,lower=21.,upper=22.5,night_target=21.,night_lower=20.5,night_upper=22.,
            sleep_start='23:00',sleep_end='06:30',split_comfort=True,morning_min_minutes=30,
            day_price=4.32,night_price=2.16)
        self.weather = [dict(ts=self.now.timestamp()+i*3600,temperature=-8.) for i in range(40)]
        self.context = reserve_context(self.now,self.settings,self.model)
        self.left = self.context['cycle_start']
        self.right = self.context['cycle_end']

    def test_full_window_is_first_and_outage_is_not_bridged(self):
        a,b=self.left,self.right
        data=dict(valid=True,mode='scheduled',outages=[dict(start=a+1800,end=a+3600)])
        available=tuple(available_cycle_runs(self.now,dict(self.settings,outage_schedule=data),a,b))
        self.assertEqual(available,((a,a+1800),(a+3600,b)))
        first=next(deficit_fill_variants(((a+7200,a+9000),),available))
        self.assertEqual(first,available)

    def baseline(self, settings=None):
        settings=settings or self.settings
        segments=[dict(start=self.left+1800,end=self.left+5400),
                  dict(start=self.right-3600,end=self.right)]
        result=replay(self.now,19.,20.,-8.,0.,self.model,self.weather,settings,
                      segments,True,3.,reserve_checked=True)
        self.assertIsNotNone(result)
        self.assertGreater(result['morning_reserve']['deficit_degree_hours'],.01)
        return result

    def refine(self, baseline, settings=None):
        return refine_night_plan(self.now,19.,20.,-8.,0.,self.model,self.weather,
                                 settings or self.settings,3.,baseline)

    def test_full_safe_night_beats_short_baseline_even_when_grid_is_off_now(self):
        settings=dict(self.settings,actuator=dict(action='off',changed_at=self.now.timestamp()-1800,
                                                  safety_stop=True))
        baseline=self.baseline(settings)
        result=self.refine(baseline,settings)
        self.assertLess(result['morning_reserve']['deficit_degree_hours'],
                        baseline['morning_reserve']['deficit_degree_hours'])
        self.assertGreaterEqual(result['night_fill_alternatives'],1)
        self.assertLessEqual(result['local_alternatives_evaluated'],24)
        cycle=heat_runs(s for s in result['heat_segments'] if self.left<=s['start']<self.right)
        self.assertEqual(cycle,((self.left,self.right),))
        self.assertFalse(result['heat'])

    def test_verified_improvement_survives_search_deadline(self):
        baseline=self.baseline()
        with patch('heating_stability.monotonic',side_effect=[0.,1.,1.,1.]):
            result=self.refine(baseline)
        self.assertLess(result['morning_reserve']['deficit_degree_hours'],
                        baseline['morning_reserve']['deficit_degree_hours'])
        self.assertEqual(result['local_search_status'],'improved')

    def test_full_fill_still_rejected_by_existing_safety_replay(self):
        baseline=self.baseline()
        with patch('heating_stability.replay',return_value=None):
            result=self.refine(baseline)
        self.assertEqual(result['heat_segments'],baseline['heat_segments'])
        self.assertGreaterEqual(result['night_fill_safety_rejections'],1)
        self.assertLessEqual(result['local_alternatives_evaluated'],24)

    def test_unsafe_auto_upper_bound_is_not_relaxed(self):
        # Synthetic unvalidated AUTO: worst-case continuous 9.84 kW must
        # remain unsafe even though nominal expected delivery is much lower.
        profile=dict(physical_mode='auto',assumption='electrical_auto_estimate',
                     observed_upper_kw=9.84,source_schema='kws_auto_v1',
                     bands=[dict(return_min=lo,return_max=lo+2,power_kw=4.)
                            for lo in range(10,50,2)])
        settings=dict(self.settings,modulation_profile=profile)
        model=dict(self.model,heat_gain=1.8,floor_decay=.25)
        baseline=replay(self.now,19.,20.,-8.,0.,model,self.weather,settings,
                        [],True,3.,reserve_checked=True)
        self.assertIsNotNone(baseline)
        self.assertIsNone(replay(self.now,19.,20.,-8.,0.,model,self.weather,settings,
            [dict(start=self.left,end=self.right)],True,3.,reserve_checked=True,
            strict_upper=True))
        result=refine_night_plan(self.now,19.,20.,-8.,0.,model,self.weather,
                                 settings,3.,baseline)
        self.assertGreaterEqual(result['night_fill_safety_rejections'],1)
        self.assertLessEqual(result['morning_reserve']['deficit_degree_hours'],
                             baseline['morning_reserve']['deficit_degree_hours'])

    def test_energy_budget_is_not_bypassed_by_gap_filling(self):
        baseline=self.baseline()
        budget=dict(start=self.left,end=self.right,remaining_kwh=6.)
        settings=dict(self.settings,cycle_energy_budget=budget)
        result=self.refine(baseline,settings)
        total=sum(s['kwh'] for s in result['heat_segments']
                  if self.left<=s['start']<self.right)
        self.assertLessEqual(total,6.001)
