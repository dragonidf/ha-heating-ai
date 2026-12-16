"""Prefer-night: shift useful heat, not a day's existing shortfall."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

from heating_model import DEFAULT_MODEL, comfort_at
from heating_stability import heat_runs, night_period_deficits, refine_night_plan, replay


def runs(plan):
    return heat_runs(s for row in plan['_calculation_curve'] for s in row['heat_segments'])


class NightSubstitutionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 12, tzinfo=ZoneInfo('Europe/Kyiv'))
        t = self.now.timestamp()
        self.model = dict(DEFAULT_MODEL, floor_air=.0284, room_loss=.0082,
                          floor_decay=.2488, heat_gain=1.0368, validated=True)
        self.settings = dict(
            strategy='Переважно вночі', start='23:00', end='07:00',
            lower=20.7, upper=22.2, target=21.2, night_target=20.8, night_lower=20.3,
            night_upper=21.7, split_comfort=True, sleep_start='23:00', sleep_end='06:30',
            morning_min_minutes=30, day_price=4., night_price=2.,
            actuator=dict(action='off', changed_at=t-3600),
            modulation_profile=dict(physical_mode='fixed_6'),
            outage_schedule=dict(valid=True, mode='scheduled', known_until=t+12*3600,
                                 outages=[dict(start=t+4*3600, end=t+10*3600)],
                                 slots=[dict(start=t, end=t+12*3600, off=False)]))
        # Synthetic noon plan; the entire assisted day tail is beyond 24 hours.
        self.args = self.now, 20.7, 24., 2., 0., self.model, [], self.settings
        intervals = [(55,85), (115,220), (600,625), (835,955), (1045,1140)]
        intervals += [(1560+i*50, 1570+i*50) for i in range(10)]
        self.segments = [dict(start=t+a*60, end=t+b*60) for a,b in intervals]
        self.base = replay(*self.args, self.segments, True, 6., reserve_checked=True, strict_upper=True)
        self.assertIsNotNone(self.base)
        mr = self.base['morning_reserve']
        self.periods = mr['cycle_start'], mr['cycle_end'], mr['assessment_until']

    def test_substitute_rescue_even_if_earlier_shortfall_is_unchanged(self):
        left,right,_ = self.periods
        before = night_period_deficits(self.now,self.base,self.settings,*self.periods)
        self.assertGreater(before[0],.1)
        self.assertEqual(before[1:], [0.,0.])
        coast = replay(*self.args, self.segments[:5], True, 6., reserve_checked=True)
        self.assertGreater(night_period_deficits(self.now,coast,self.settings,*self.periods)[2],1.)
        candidate = refine_night_plan(*self.args, 6., self.base)
        self.assertFalse(any(b > right for a,b in runs(candidate)))
        self.assertEqual(tuple(run for run in runs(candidate) if run[0]<left),runs(self.base)[:3])
        self.assertEqual(night_period_deficits(self.now,candidate,self.settings,*self.periods),before)
        self.assertGreater(candidate['energy'],self.base['energy'])
        self.assertTrue(candidate['morning_reserve']['conditional'])
        self.assertEqual(candidate['morning_reserve']['minimum_unmet_minutes'],0.)
        for row in candidate['_calculation_curve']:
            for p in row['_fine']:
                when = datetime.fromtimestamp(p['ts']-.001,self.now.tzinfo)
                self.assertLessEqual(p['upper_temperature'],comfort_at(when,self.settings)[2])

    def test_no_room_in_budget_keeps_safe_daytime_rescue(self):
        left,right,_ = self.periods
        self.settings['cycle_energy_budget'] = dict(start=left,end=right,remaining_kwh=21.5)
        candidate = refine_night_plan(*self.args, 6., self.base)
        self.assertEqual(runs(candidate),runs(self.base))

    def test_recheck_can_replace_stale_daytime_plan_at_equal_deficit(self):
        from heating_stability import reference, stable_plan
        from unittest.mock import patch
        previous = reference(*self.args, dict(self.base,plan_id='stale'))
        with patch('heating_stability.optimise', return_value=self.base):
            candidate,saved = stable_plan(*self.args, 6., previous=previous)
        self.assertEqual(candidate['parent_plan_id'], 'stale')
        self.assertFalse(any(b>self.periods[1] for a,b in runs(candidate)))
        self.assertEqual(heat_runs(saved['segments']), runs(candidate))
        self.assertEqual(candidate['local_search_status'],'shifted')
        self.assertEqual(candidate['local_deficit_reduction_degree_hours'],0.)

    def test_preserves_following_night_and_skips_unprofitable_transfer(self):
        t = self.now.timestamp()
        later = dict(start=t+2110*60,end=t+2130*60)
        base = replay(*self.args, self.segments+[later], True, 6., reserve_checked=True,strict_upper=True)
        self.assertIsNotNone(base)
        candidate = refine_night_plan(*self.args, 6., base)
        self.assertEqual(runs(candidate)[-1],(later['start'],later['end']))
        self.assertFalse(any(a<later['start'] and b>self.periods[1] for a,b in runs(candidate)))
        self.settings.update(night_price=12.,day_price=2.)
        self.assertEqual(runs(refine_night_plan(*self.args, 6., base)),runs(base))

    def test_deadline_does_not_publish_partially_checked_trials(self):
        from unittest.mock import patch
        with patch('heating_stability.monotonic', side_effect=(100.,101.)):
            candidate=refine_night_plan(*self.args, 6., self.base)
        self.assertEqual(candidate['local_search_status'],'timeout')
        self.assertEqual(candidate['local_alternatives_evaluated'],0)
        self.assertEqual(runs(candidate),runs(self.base))

    def test_reports_actual_fireplace_rejections_without_changing_the_plan(self):
        from heating_ui import forecast_for_panel
        self.settings['fire_upper_delta'] = 18.
        base = replay(*self.args, self.segments, True, 6., reserve_checked=True, strict_upper=True)
        base['candidate_rejections'] = {'outage': 2}
        result = refine_night_plan(*self.args, 6., base)
        self.assertEqual(result['local_search_status'], 'no_improvement')
        self.assertEqual(runs(result), runs(base))
        self.assertEqual(result['_calculation_curve'], base['_calculation_curve'])
        self.assertEqual(base['candidate_rejections'], {'outage': 2})
        self.assertEqual(result['candidate_rejections']['outage'], 2)
        rejected = result['candidate_rejections'].get('fireplace_upper', 0)
        self.assertGreater(rejected, 0)
        self.assertLessEqual(rejected, result['local_alternatives_evaluated'])
        reserve = forecast_for_panel(result)['morning_reserve']
        self.assertIn('ризик перегріву від каміна', reserve['impossibility_reason'])
        self.assertFalse(reserve['physical_impossibility_proven'])

    def test_no_fireplace_claim_for_a_mixed_risk_or_nominal_breach(self):
        # Both runs are rejected, but neither isolates a fireplace-only crossing.
        for change in (dict(upper=20.8, fire_upper_delta=.0001), dict(environment=dict(residual=dict(
                at=self.now.timestamp(), rate=.3)))):
            with self.subTest(change=change):
                settings = dict(self.settings, fire_upper_delta=30.) | change
                rejected = {}
                self.assertIsNone(replay(*self.args[:-1], settings, self.segments, True, 6.,
                                         reserve_checked=True, strict_upper=True,
                                         rejections=rejected))
                self.assertEqual(rejected, {})

    def test_stale_fireplace_rejections_do_not_follow_a_retained_plan(self):
        from heating_model import search_input_key
        from heating_stability import reference, stable_plan
        from unittest.mock import patch
        self.settings['fire_upper_delta'] = 18.
        prior = reference(*self.args, dict(self.base, plan_id='earlier',
            local_search_status='no_improvement', search_check_key=search_input_key(*self.args),
            candidate_rejections={'outage': 2, 'fireplace_upper': 1}))
        with patch('heating_stability.optimise', return_value=None):
            checked,_ = stable_plan(*self.args, 6., previous=prior, include_auto_opportunity=False)
            self.settings['fire_upper_delta'] = 0.
            current,_ = stable_plan(*self.args, 6., previous=prior, include_auto_opportunity=False)
        self.assertEqual(current['plan_id'], 'earlier')
        self.assertEqual(current['candidate_rejections'], {'outage': 2})
        self.assertNotIn('каміна', current['morning_reserve']['impossibility_reason'])
        self.assertIn('каміна', checked['morning_reserve']['impossibility_reason'])
        self.assertEqual(prior['search']['candidate_rejections']['fireplace_upper'], 1)
