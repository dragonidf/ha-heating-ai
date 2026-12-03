"""Numerical regression for a beam search without a safe candidate."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

from heating_model import DEFAULT_MODEL, plan
from heating_stability import background_plan_worker, recommend_power, stable_plan


class NoSolutionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 8, 34, tzinfo=ZoneInfo('Europe/Kyiv'))
        self.settings = dict(
            strategy='Переважно вночі', start='23:00', end='07:00',
            sleep_start='23:00', sleep_end='06:30', target=21.5, lower=21.,
            upper=22.5, night_target=21., night_lower=20.5, night_upper=22.,
            split_comfort=True, morning_min_minutes=30, day_price=None, night_price=None,
            actuator=dict(action='heat', changed_at=self.now.timestamp()-60))
        self.inputs = (self.now, 19.77, 54., -4., 0., DEFAULT_MODEL, [], self.settings)

    def test_both_numerical_searches_can_exhaust(self):
        self.assertIsNone(plan(*self.inputs, power_kw=3.))

    def test_worker_has_coast_outlook_without_command_authority(self):
        forecast, anchor = stable_plan(*self.inputs, power_kw=3.)
        self.assertIsNone(anchor)
        self.assertEqual(forecast['planning_status'], 'no_feasible_plan')
        self.assertEqual(len(forecast['curve']), 48)
        self.assertGreater(forecast['morning_reserve']['deficit_degree_hours'], 0.)
        self.assertEqual(forecast['heat_segments'], [])
        self.assertTrue(forecast['search_failures'])
        self.assertIn('no_safe_beam',{row['reason'] for row in forecast['search_failures']})
        self.assertNotIn('adaptive_auto_opportunity', forecast['morning_reserve'])
        result = background_plan_worker(*self.inputs)
        self.assertEqual(result['status'], 'no_feasible_plan')
        self.assertIsNone(result['reference'])

    def test_no_candidate_does_not_qualify_power_advice(self):
        advice = recommend_power(*self.inputs)
        self.assertIsNone(advice['mode'])
        self.assertTrue(all(not a['found'] for a in advice['alternatives']))


class StalePlanTests(unittest.TestCase):
    def test_all_strategy_transitions_invalidate_previous_dispatch(self):
        import asyncio
        from itertools import permutations
        from test_background_control import BackgroundTickSafetyTests

        strategies = ('Тільки в дозволені години', 'Переважно вночі', 'Комфорт протягом доби')
        fixture = BackgroundTickSafetyTests()
        for old, new in permutations(strategies, 2):
            with self.subTest(old=old, new=new):
                app, actions = fixture.app(strategy=old)
                raw = app.raw
                fixture.tick(app)
                self.assertEqual(actions[-1], 'heat')
                app.raw = lambda key, attribute=None: new if key == 'strategy' else raw(key, attribute)
                app.settings_changed('input_select.heating_strategy', 'state', old, new)
                fixture.tick(app)
                self.assertEqual(actions[-1], 'off')
                self.assertIn('sensor.heating_heartbeat', app.published)
                self.assertEqual(len(app.submitted), 1)

                args, kwargs = app.submitted[0]
                asyncio.run(kwargs['callback']({'result': args[0](*args[1:])}))
                fixture.tick(app)
                self.assertEqual(actions[-1], 'off')
                self.assertEqual(len(app.submitted), 2)
                self.assertEqual(app.calculation_jobs['plan']['args'][7]['strategy'], new)

    def test_worker_fault_keeps_control_and_sampling_active_with_retry_delay(self):
        import asyncio
        from test_background_control import BackgroundTickSafetyTests

        fixture = BackgroundTickSafetyTests()
        app, actions = fixture.app()
        app.log = lambda *args, **kwargs: None
        fixture.tick(app)
        args, kwargs = app.submitted[0]
        failure = dict(kind='plan', id=args[2], error='fixture failure',
                       error_type='TypeError', error_frames=['heating_model.py:1:test'])
        asyncio.run(kwargs['callback']({'result': failure}))
        sample_count = len(app.sample_calls)
        fixture.tick(app)
        fixture.tick(app)
        self.assertEqual(actions, ['heat', 'off', 'off'])
        self.assertEqual(len(app.submitted), 1)
        self.assertEqual(len(app.sample_calls), sample_count+2)
        self.assertIn('sensor.heating_heartbeat', app.published)
        self.assertEqual(app._planning_status, 'worker_error')
        self.assertEqual(app.calculation_rejections['plan']['error_type'], 'TypeError')
        self.assertEqual(app.next_compute, app.now().timestamp()+300)

    def test_same_sessions_keep_id_after_strategy_is_recalculated(self):
        inputs = NoSolutionTests()
        inputs.setUp()
        settings = dict(inputs.settings, actuator=None)
        args = (inputs.now, 22., 24., 27., 0., DEFAULT_MODEL, [])
        first, previous = stable_plan(*args, settings, power_kw=3.)
        new_settings = dict(settings, strategy='Комфорт протягом доби')
        second, updated = stable_plan(*args, new_settings, power_kw=3., previous=previous)
        self.assertEqual(first['heat_segments'], [])
        self.assertEqual(second['heat_segments'], [])
        self.assertEqual(second['plan_id'], first['plan_id'])
        self.assertEqual(updated['policy']['strategy'], new_settings['strategy'])
        self.assertFalse(second['plan_stable'])

    def test_meter_updates_preserve_authority_while_actual_budget_setting_invalidates(self):
        from test_background_control import BackgroundTickSafetyTests

        fixture = BackgroundTickSafetyTests()
        app, actions = fixture.app(monthly_budget=100, month_used=50)
        fixture.tick(app)
        original_get_state = app.get_state
        app.get_state = lambda entity, **kwargs: 52 if entity == 'monthly' else original_get_state(entity, **kwargs)
        fixture.tick(app)
        self.assertEqual(actions, ['heat', 'heat'])
        previous_value = app.val
        app.val = lambda key, default=None, attribute=None: 150 if key == 'monthly_budget' else previous_value(key, default, attribute)
        fixture.tick(app)
        self.assertEqual(actions[-1], 'off')
        self.assertEqual(len(app.submitted), 1)

    def test_supply_recovery_rejects_work_submitted_before_loss(self):
        import asyncio
        from test_background_control import BackgroundTickSafetyTests

        fixture = BackgroundTickSafetyTests()
        app, actions = fixture.app()
        fixture.tick(app)
        args, kwargs = app.submitted[0]
        app.grid_state = lambda: 'off'
        fixture.tick(app)
        app.grid_state = lambda: 'on'
        asyncio.run(kwargs['callback']({'result': args[0](*args[1:])}))
        fixture.tick(app)
        self.assertEqual(actions, ['heat', 'off', 'off'])
        self.assertEqual(len(app.submitted), 2)
        self.assertEqual(app.calculation_stale_results['plan']['job_id'], args[2])
        self.assertIn('sensor.heating_heartbeat', app.published)
