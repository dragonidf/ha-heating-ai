"""Synthetic, end-to-end Prefer Night regression: outage today, rescue tomorrow."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

from heating_model import DEFAULT_MODEL, comfort_at
from heating_outages import operational_schedule
from heating_stability import heat_runs, night_period_deficits, stable_plan


def winter_noon():
    now = datetime(2026, 1, 5, 12, tzinfo=ZoneInfo('Europe/Kyiv'))
    t = now.timestamp()
    published = dict(
        valid=True, mode='scheduled', known_until=t+12*3600,
        slots=[dict(start=t+a*3600, end=t+b*3600, off=off)
               for a, b, off in ((0, 4, False), (4, 10, True), (10, 12, False))],
        outages=[dict(start=t+4*3600, end=t+10*3600)])
    settings = dict(
        strategy='Переважно вночі', start='23:00', end='07:00',
        sleep_start='23:00', sleep_end='06:30', split_comfort=True,
        lower=20.7, upper=22.2, target=21.2, night_lower=20.3, night_upper=21.7,
        night_target=20.8, morning_min_minutes=30, day_price=4.32, night_price=2.16,
        day_insurance='disabled', equipment_version=1,
        actuator=dict(action='off', changed_at=t-3600),
        modulation_profile=dict(physical_mode='fixed_6'),
        outage_schedule=operational_schedule(published, t))
    model = dict(DEFAULT_MODEL, floor_air=.0284, room_loss=.0082,
                 floor_decay=.2488, heat_gain=1.0368, validated=True)
    return now, 20.7, 24., 0., 0., model, [], settings, 6.


class NightSwapIntegrationTests(unittest.TestCase):
    def test_replace_rescue_beyond_public_horizon_and_retain_safe_reference(self):
        args = winter_noon()
        now, settings = args[0], args[7]
        t = now.timestamp()
        plan, reference = stable_plan(*args)
        reserve = plan['morning_reserve']
        left, right = reserve['cycle_start'], reserve['cycle_end']
        runs = heat_runs(reference['segments'])
        self.assertEqual(runs, heat_runs(s for row in plan['_calculation_curve'] for s in row['heat_segments']))

        # v0.6.20 kept 210 min at night and 145 min tomorrow, all beyond
        # the public 24 hours. Today's deficit cannot be fixed by heating later.
        pre = [((a-t)/60, (b-t)/60) for a, b in runs if a < left]
        self.assertEqual(pre, [(0, 30), (120, 220), (600, 630)])
        def minutes(start, end):
            return sum(max(0., min(b, end)-max(a, start)) for a, b in runs)/60

        self.assertEqual(minutes(right, reserve['next_allowed_heat_at']), 0)
        self.assertGreater(minutes(left, right), 210)
        deficits = night_period_deficits(now, plan, settings, left, right, reserve['assessment_until'])
        self.assertAlmostEqual(deficits[0], .25421, places=5)
        self.assertEqual(deficits[1:], [0., 0.])
        self.assertEqual(reserve['minimum_unmet_minutes'], 0.)

        self.assertTrue(all(b-a >= 600 for a, b in runs))
        self.assertTrue(all(c-b >= 900 for (_, b), (c, _) in zip(runs, runs[1:])))
        self.assertTrue(all(b <= t+230*60 or a >= t+600*60 for a, b in runs))
        unknown = [s for s in plan['heat_segments'] if s['start'] >= t+12*3600]
        self.assertTrue(unknown and all(s['conditional'] for s in unknown))
        for row in plan['_calculation_curve']:
            for point in row['_fine']:
                when = datetime.fromtimestamp(point['ts']-.001, now.tzinfo)
                self.assertLessEqual(point['upper_temperature'], comfort_at(when, settings)[2])
                self.assertLessEqual(point['return'], 50.)

        again, saved = stable_plan(*args, previous=reference)
        self.assertTrue(again['plan_stable'])
        self.assertEqual(again['plan_id'], plan['plan_id'])
        self.assertEqual(heat_runs(saved['segments']), runs)

    def test_legacy_reference_with_zero_deficit_still_has_avoidable_day_heat(self):
        from heating_stability import reference, replay
        now, room, floor, _, fire, model, weather, settings, power = winter_noon()
        now = now.replace(hour=23)
        t = now.timestamp()
        settings['actuator']['changed_at'] = t-1500
        args = now, room, floor, 2., fire, model, weather, settings
        # v0.6.20: 270 min overnight, then four daytime rescue sessions.
        runs = [(150, 330), (360, 390), (420, 480)] + [(a, a+10) for a in (1200, 1225, 1260, 1290)]
        intervals = [dict(start=t+60*a, end=t+60*b) for a, b in runs]
        old = replay(*args, intervals, True, power, reserve_checked=True, strict_upper=True)
        self.assertEqual(old['morning_reserve']['deficit_degree_hours'], 0.)
        previous = reference(*args, dict(old, plan_id='legacy'))
        previous['policy']['night_priority_policy'] = 2

        plan, saved = stable_plan(*args, power, previous=previous)
        self.assertEqual(plan['parent_plan_id'], 'legacy')
        self.assertGreater(plan['morning_reserve']['planned_cycle_minutes'], 270)
        self.assertEqual(plan['morning_reserve']['deficit_degree_hours'], 0.)
        self.assertTrue(all(b <= t+8*3600 or a >= t+24*3600 for a, b in heat_runs(saved['segments'])))
