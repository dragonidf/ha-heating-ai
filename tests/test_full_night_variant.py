"""Maximum available night candidate uses exact outage boundaries."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/heating_ai"))
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch
from heating_stability import full_night_variant, night_gap_variants, refine_night_plan, replay, heat_runs
from heating_model import DEFAULT_MODEL


class FullNightVariantTests(unittest.TestCase):
    def test_preserve_outside_and_subtract_outages(self):
        self.assertEqual(full_night_variant(((100, 200), (1200, 1800), (5000, 6000)),
                         1000, 5000, [{"start": 1900, "end": 2500},
                                      {"start": 2400, "end": 3000}]),
                         ((100, 200), (1000, 1900), (3000, 6000)))

    def test_no_available_window(self):
        self.assertEqual(full_night_variant((), 1000, 5000,
                         [{"start": 0, "end": 6000}]), ())

    def test_gap_candidates_never_cross_outages(self):
        runs=((1000,2000),(4000,5000))
        variants=list(night_gap_variants(runs,1000,7000,[dict(start=2500,end=3500)]))
        self.assertEqual(variants[0], (*runs,(5000,7000)))
        self.assertEqual(set(v[-1] for v in variants), {(2000,2500),(3500,4000),(5000,7000)})

    def test_full_available_window(self):
        self.assertEqual(full_night_variant(((1200, 1800), (3000, 4000)),
                         1000, 5000, []), ((1000, 5000),))


class FullNightReplayTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,1,23,0,tzinfo=ZoneInfo("Europe/Kyiv"))
        self.start=self.now.timestamp()
        # Cold, slow-floor example; rounded coefficients, not a private HA export.
        self.model=dict(DEFAULT_MODEL,floor_air=.0284,room_loss=.0082,
                        floor_decay=.2488,heat_gain=1.0368,validated=True)
        self.settings=dict(start="23:00",end="07:00",strategy="Тільки в дозволені години",
            target=21.5,lower=21.,upper=22.5,night_target=21.,night_lower=20.5,night_upper=22.,
            sleep_start="23:00",sleep_end="06:30",split_comfort=True,morning_min_minutes=30,
            night_price=2.16,day_price=4.32,
            outage_schedule=dict(valid=True,mode="scheduled",known_until=self.start+172800,
                outages=[dict(start=self.start+7200,end=self.start+10800)],
                slots=[dict(start=self.start,end=self.start+172800,off=False)]))
        self.args=(self.now,19.8,20.,-8.,0.,self.model,[],self.settings)
        self.baseline=replay(*self.args,[dict(start=self.start+6*3600,end=self.start+7*3600)],
                             True,3.,reserve_checked=True)
        self.assertIsNotNone(self.baseline)

    def test_cold_deficit_uses_every_safe_available_minute(self):
        result=refine_night_plan(*self.args,3.,self.baseline)
        reserve=result["morning_reserve"]
        self.assertLess(reserve["deficit_degree_hours"],
                        self.baseline["morning_reserve"]["deficit_degree_hours"])
        # A cold case in which the independent full replay is safe: no
        # economically useful time may be omitted, except the known outage.
        expected=((self.start,self.start+7200),
                  (self.start+10800,self.start+8*3600))
        self.assertEqual(heat_runs(result["heat_segments"]),expected)
        self.assertEqual(reserve["available_cycle_minutes"],420.)
        self.assertEqual(reserve["planned_cycle_minutes"],420.)
        self.assertEqual(reserve["unused_cycle_minutes"],0.)

    def test_timeout_retains_the_validated_full_night(self):
        with patch("heating_stability.monotonic",side_effect=(100.,100.,101.)):
            result=refine_night_plan(*self.args,3.,self.baseline)
        self.assertGreater(result["energy"],self.baseline["energy"])
        self.assertEqual(result["morning_reserve"]["unused_cycle_minutes"],0.)

    def test_budget_and_safety_stop_never_overridden(self):
        budget=dict(start=self.start,end=self.start+8*3600,remaining_kwh=3.)
        limited=dict(self.settings,cycle_energy_budget=budget)
        result=refine_night_plan(*self.args[:-1],limited,3.,self.baseline)
        self.assertLessEqual(result["energy"],3.01)
        stopped=dict(self.settings,actuator=dict(safety_stop=True,safety_stop_reason='temporary_supply'))
        with patch('heating_stability.replay', wraps=replay) as replay_call:
            result=refine_night_plan(*self.args[:-1],stopped,3.,self.baseline)
        self.assertGreater(replay_call.call_count,0)
        self.assertTrue(all(s["start"]>=self.start+300 for s in result["heat_segments"]))


if __name__ == "__main__":
    unittest.main()
