"""Issue #87: bounded learning and night preference; no private inputs."""
import unittest
from datetime import datetime, timezone, timedelta
from heating_learning_windows import build_observation_windows, fit_interval_evidence, row_reasons, _continuous, IDENTITY
from heating_model import DEFAULT_MODEL, plan, night_only_segment, night_priority_settings, trajectory_metrics
from test_adaptive_learning_windows import samples

class LearningQualification(unittest.TestCase):
    def fixture(self):
        rows=samples(minutes=60,report_every=60,power=6.)
        for r in rows:
            r.update(thermal_inputs_ok=True, interval_kw=6.)
        return rows

    def mark_gap(self, row, missing=30):
        row.update(interval_kw=None, shadow_reasons=['unqualified_kws','unavailable_physical_input'],
                   fit_interval=fit_interval_evidence(300,300-missing,6*(300-missing)))

    def test_short_gap_fit_only_not_strict(self):
        rows=self.fixture();self.mark_gap(rows[4])
        result=build_observation_windows(rows,timezone.utc)
        self.assertEqual(len(result['windows']),1)
        w=result['windows'][0]
        self.assertTrue(w['fit_only'])
        self.assertEqual(w['fit_missing_seconds'],30)
        self.assertAlmostEqual(w['fit_energy_uncertainty_kwh'],.0875)
        _, reasons=_continuous(rows,[r['ts'] for r in rows],rows[0]['ts'],rows[-1]['ts'],tuple(rows[0][k] for k in IDENTITY))
        self.assertIn('missing_measured_interval',reasons)
        self.assertIn('unqualified_kws',reasons)

    def test_readiness_separate_only_with_evidence(self):
        rows=self.fixture();r=rows[4]
        r.update(shadow_reasons=['equipment_not_ready'],
                 fit_interval=fit_interval_evidence(300,300,1800))
        self.assertEqual(len(build_observation_windows(rows,timezone.utc)['windows']),1)
        self.assertIn('equipment_not_ready',row_reasons(r,strict=True))
        del r['fit_interval']
        self.assertFalse(build_observation_windows(rows,timezone.utc)['windows'])

    def test_excess_missing_or_bad_physics_rejected(self):
        for fault in ('too_much','unknown_voltage','unknown_grid','contradiction','room_conflict','restart','invalid_thermal','manual'):
            with self.subTest(fault=fault):
                rows=self.fixture();self.mark_gap(rows[4]);r=rows[4]
                if fault=='too_much':
                    for other in rows[5:9]:self.mark_gap(other)
                elif fault=='unknown_voltage':r['voltage_qualified']=False
                elif fault=='unknown_grid':r['grid']='unknown'
                elif fault=='contradiction':r['power_quality']='contradictory'
                elif fault=='room_conflict':r['room_source_disagreement']=True
                elif fault=='restart':r['epoch']='restart'
                elif fault=='invalid_thermal':r['thermal_inputs_ok']=False
                elif fault=='manual':r['manual_extra_active']=True
                self.assertFalse(build_observation_windows(rows,timezone.utc)['windows'])

    def test_limits_and_no_fabricated_measurements(self):
        self.assertIsNone(fit_interval_evidence(300,254,1500))
        self.assertIsNone(fit_interval_evidence(300,0,0))
        self.assertIsNone(fit_interval_evidence(300,300,3151))
        self.assertIsNone(fit_interval_evidence(300,270,-1))
        self.assertEqual(fit_interval_evidence(300,270,1620)['kw'],6)

class NightPreference(unittest.TestCase):
    def setUp(self):
        self.at=datetime(2026,11,30,12,0,tzinfo=timezone.utc)
        self.model=dict(DEFAULT_MODEL, floor_air=.04,room_loss=.01,floor_decay=.22,heat_gain=.8,validated=True)
        self.s=dict(start='23:00',end='07:00',strategy='Переважно вночі',target=22.,lower=20.,upper=23.,
                    night_target=21.,night_lower=20.,night_upper=22.5,sleep_start='23:00',sleep_end='07:00',
                    split_comfort=True,morning_min_minutes=30,night_price=2.16,day_price=4.32)
    def test_effective_window_no_mutation(self):
        original=dict(self.s,start='19:00',end='10:00')
        settings=night_priority_settings(original)
        self.assertEqual((settings['start'],settings['end']),('23:00','07:00'))
        self.assertEqual((original['start'],original['end']),('19:00','10:00'))
        strict=dict(original,strategy='Тільки в дозволені години')
        self.assertEqual(night_priority_settings(strict),strict)
    def test_no_soft_target_day_heating_when_night_can_suffice(self):
        # A house already above the lower limit, with warm outdoor conditions.
        p=plan(self.at,20.8,21.,20.,0,self.model,[],self.s,6.)
        self.assertTrue(all(night_only_segment(s,self.at.tzinfo) for s in p['heat_segments']))
    def test_day_compensation_only_for_deficit(self):
        p=plan(self.at,19.,21.,0.,0,self.model,[],self.s,6.)
        strict=plan(self.at,19.,21.,0.,0,self.model,[],dict(self.s,strategy='Тільки в дозволені години'),6.)
        self.assertTrue(any(not night_only_segment(s,self.at.tzinfo) for s in p['heat_segments']))
        self.assertLess(p['morning_reserve']['deficit_degree_hours'],strict['morning_reserve']['deficit_degree_hours'])
        self.assertLessEqual(p['maximum'],max(19.,self.s['upper'])+.01)

if __name__=='__main__':unittest.main()
