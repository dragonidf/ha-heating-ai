"""Regression coverage for independent thermal learning."""
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest

from heating_learning_windows import build_observation_windows
import test_065_learning


class ThermalAdaptation(unittest.TestCase):
    def test_model_writer_can_learn_during_blackout_with_actuation_fenced(self):
        eligible = test_065_learning.LearnerGates().method('_learning_eligible')
        controller = SimpleNamespace(
            _writer=True, _closing=False, cfg={}, memory={},
            _learning_current_ok=False, _learning_control_eligible=lambda: False,
            command_ledger_status={'fenced': True},
        )
        self.assertTrue(eligible(controller))
        controller.memory['state_load_error'] = 'unreadable'
        self.assertFalse(eligible(controller))

    def test_unmetered_night_can_use_return_without_claiming_zero_heat(self):
        start = datetime(2026, 11, 30, 2, tzinfo=timezone.utc).timestamp()
        rows = []
        for index in range(13):
            stamp = start + index * 300
            rows.append({
                'ts': stamp, 'room': 20 - index * .02, 'room_reported_at': stamp,
                'report_verified': index in (0, 12), 'room_valid': True,
                'source': 'Вітальня', 'epoch': 'stable', 'thermal_model_version': 7,
                'equipment_version': 1, 'boiler_power_mode': 'auto', 'grid': 'off',
                'power': None, 'power_quality': 'unknown', 'voltage_qualified': False,
                'manual_extra_active': False, 'execution': 'idle', 'fire': 0.,
                'fire_valid': True, 'outside': -2., 'return': 22.,
                'thermal_inputs_ok': True, 'astronomical_night': True,
            })
        report = build_observation_windows(rows, timezone.utc)
        window, = report['windows']
        self.assertTrue(window['return_conditioned'])
        self.assertTrue(all(step[2] is None for step in window['steps']))
        self.assertEqual(window['idle'], 0)
        self.assertEqual(report['eligibility_counts']['electrical_intervals'], 0)
        rows[6]['fire_valid'] = False
        self.assertEqual(build_observation_windows(rows, timezone.utc)['windows'], [])

    def test_astronomical_night_does_not_need_forecast(self):
        from heating_learning_windows import solar_weather_evidence
        date = datetime(2026, 11, 30, 2, tzinfo=timezone.utc)
        start = date.replace(hour=0).timestamp()
        geometry = {'latitude': 50., 'days': {date.date().isoformat(): {
            'sunrise': start + 7*3600, 'noon': start + 12*3600,
            'sunset': start + 16*3600, 'declination': -20.,
        }}}
        evidence = solar_weather_evidence(date.timestamp(), timezone.utc, [], None, geometry)
        self.assertEqual(evidence['forecast_basis'], 'astronomical_night')

    def test_scheduled_learning_uses_new_evidence_after_two_hours(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        schedule = test_065_learning.LearnerGates().method('schedule_learning')
        date = datetime(2026, 11, 30, 2, tzinfo=timezone.utc)
        controller = SimpleNamespace(
            memory={'adaptive_schedule': {'at': date.timestamp()-7200, 'room_report': 1000.,
                                           'auto_evidence': 0.}},
            _learning_last_report=1001., _learning_job=None,
            _learning_eligible=lambda: True, run_diagnostic=Mock(), daily_learn=Mock(),
        )
        schedule(controller, date)
        controller.run_diagnostic.assert_called_once()
        controller.run_diagnostic.reset_mock()
        controller._learning_last_report = 1000.
        schedule(controller, date)
        controller.run_diagnostic.assert_not_called()

    def test_coast_with_no_fireplace_credit_preserves_upper_guard(self):
        from heating_model import DEFAULT_MODEL, coast_trajectory

        now = datetime(2026, 11, 30, 2, tzinfo=timezone.utc)
        settings = {'fire_upper_delta': 20.}
        nominal = coast_trajectory(now, 20., 21., 0., 0., DEFAULT_MODEL, settings)
        upper = coast_trajectory(now, 20., 21., 0., 0., DEFAULT_MODEL, settings, upper=True)
        self.assertEqual(nominal, coast_trajectory(now, 20., 21., 0., 0., DEFAULT_MODEL, {}))
        self.assertGreater(upper[-1]['temperature'], nominal[-1]['temperature'])

    def test_cooling_bootstrap_scores_later_windows_and_only_changes_loss(self):
        from heating_learning_windows import _errors, evaluate_windows
        from heating_model import DEFAULT_MODEL

        model = {**DEFAULT_MODEL, 'version': 7, 'validated': True}
        actual = {**model, 'room_loss': model['room_loss'] * 1.01}
        windows = []
        for index in range(6):
            window = dict(start=index*3600, end=index*3600+1800, day='2026-11-30',
                          room_start=21., room_end=0., floor=21., sun=0., heat=0., idle=0.,
                          equipment=[6, 1, 'auto'], return_conditioned=True,
                          steps=[[300., -2., None, 0., 21.]]*6)
            window['room_end'] = _errors([window], actual)[0]
            windows.append(window)
        result = evaluate_windows(windows, model, (1, 'auto'))
        self.assertEqual(result['status'], 'holdout_passed')
        self.assertEqual(result['coefficients'], {'room_loss': actual['room_loss']})
        self.assertEqual(result['parameter_support']['room_loss']['training']['windows'], 4)
        self.assertEqual(result['parameter_support']['room_loss']['holdout']['windows'], 2)
        self.assertEqual(result['shadow']['mae'], 0.)



class BroadCoolingHoldout(unittest.TestCase):
    def _rows(self, warm_error):
        from heating_learning_windows import _errors
        model = dict(floor_air=.02839661755318365, room_loss=.008192,
                     floor_decay=.248832, heat_gain=1.0368, fire_gain=.025,
                     version=7, validated=True)
        def window(hour, floor=20., error=.04):
            row = dict(start=hour*3600., end=(hour+1)*3600., day='2026-11-30',
                       room_start=20., room_end=20., floor=floor,
                       steps=[[3600., 0., None, 0., floor]], heat=0., idle=0., sun=0.,
                       equipment=[7,19,'auto'], return_conditioned=True)
            row['room_end'] = 20. + _errors([row],model)[0] - error
            return row
        return model, [window(i) for i in range(4)]+[
            window(4),window(5,24.,warm_error),window(6)]

    def test_wider_later_cohort_vetoes_narrow_pass(self):
        from heating_learning_windows import evaluate_cooling
        model, rows = self._rows(-.4)
        result = evaluate_cooling(rows,model)
        self.assertEqual(result['status'],'holdout_rejected')
        self.assertIsNone(result['coefficients'])
        self.assertIn('broader_holdout_regression',result['blockers'])
        self.assertLess(result['shadow']['mae'],result['old']['mae'])
        self.assertGreater(result['broader_holdout']['shadow']['p95'],
                           result['broader_holdout']['old']['p95'])

    def test_narrow_and_wider_pass(self):
        from heating_learning_windows import evaluate_cooling
        model, rows = self._rows(.4)
        result = evaluate_cooling(rows,model)
        self.assertEqual(result['status'],'holdout_passed')
        self.assertAlmostEqual(result['coefficients']['room_loss'],model['room_loss']*1.01)
        self.assertEqual(result['broader_holdout']['old']['n'],3)
