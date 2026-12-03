"""Rounded, synthetic reconstruction of a cold day with provisional AUTO."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

from heating_model import DEFAULT_MODEL
from heating_stability import adaptive_auto_safe, background_plan_worker
from heating_ui import forecast_for_panel


def cold_day():
    now = datetime(2026, 12, 3, 10, 24, tzinfo=ZoneInfo('Europe/Kyiv'))
    stamp = now.timestamp()
    settings = dict(
        strategy='Переважно вночі', start='23:00', end='07:00',
        sleep_start='23:00', sleep_end='06:30', target=21.5, lower=21.,
        upper=22.5, night_target=21., night_lower=20.5, night_upper=22.,
        split_comfort=True, morning_min_minutes=30, day_price=4.32, night_price=2.16,
        day_insurance='disabled', equipment_version=1,
        actuator=dict(action='off', changed_at=stamp-3600, safety_stop=True,
                      safety_stop_reason='temporary_supply'),
        modulation_profile=dict(physical_mode='auto', source_schema='kws_auto_v1',
            power_source='kws_phases', assumption='electrical_auto_estimate', validated=False,
            electrical_validated=True, observed_upper_kw=9.84,
            bands=[dict(return_min=t, return_max=t+2, return_c=t+1, power_kw=6.2)
                   for t in range(20, 44, 2)]),
        outage_schedule=dict(valid=True, mode='scheduled', known_until=stamp+13.6*3600,
            slots=[dict(start=stamp, end=stamp+13.6*3600, off=False)],
            outages=[dict(start=stamp, end=stamp+900),
                     dict(start=stamp+4*3600, end=stamp+8*3600)]))
    model = dict(DEFAULT_MODEL, floor_air=.0284, room_loss=.0082,
                 floor_decay=.2488, heat_gain=1.0368, validated=True)
    return now, 19.82, 21.75, -5., 0., model, [], settings


class NightPriorityIntentTests(unittest.TestCase):
    def test_cold_day_integrates_guarded_night_heat_without_execution_authority(self):
        result = background_plan_worker(*cold_day())
        self.assertEqual(result['status'], 'ready')
        forecast = result['forecast']
        intended = forecast['intended_night_plan']
        reserve = forecast['morning_reserve']
        self.assertTrue(reserve['adaptive_auto_opportunity']['intervals'])
        self.assertGreater(intended['energy'], forecast['energy'])
        self.assertTrue(any(s.get('adaptive_auto') and s['conditional'] for s in intended['heat_segments']))
        self.assertTrue(all(not s.get('adaptive_auto') for s in result['reference']['segments']))
        panel = forecast_for_panel(forecast)
        self.assertAlmostEqual(sum(s['kwh'] for s in panel['heat_segments']), intended['energy'], places=1)
        self.assertTrue(panel['intended_night_heat'])
        now, room, floor, outside, fire, model, weather, settings = cold_day()
        offer = reserve['adaptive_auto_opportunity']
        start = datetime.fromtimestamp(offer['intervals'][0]['start'], now.tzinfo)
        live = dict(settings, actuator=dict(action='off', changed_at=start.timestamp()-3600))
        fresh = dict(offer, created_at=start.timestamp())
        self.assertTrue(adaptive_auto_safe(start,room,floor,floor,outside,fire,model,weather,live,fresh))
        self.assertFalse(adaptive_auto_safe(start,room,floor,50.,outside,fire,model,weather,live,fresh))
        self.assertFalse(adaptive_auto_safe(start,room,floor,floor,outside,fire,model,weather,live,offer))


    def test_reconstruction_increases_night_coverage_with_less_daytime_heat(self):
        from heating_stability import heat_runs

        result = background_plan_worker(*cold_day())
        planned = result['forecast']
        intended = planned['intended_night_plan']
        reserve = planned['morning_reserve']
        left, right = reserve['cycle_start'], reserve['cycle_end']
        runs = heat_runs(intended['heat_segments'])
        night = sum(max(0., min(b, right)-max(a, left)) for a,b in runs)/60
        pre = sum(max(0., min(b, left)-a) for a,b in runs)/60
        post = sum(max(0., b-max(a, right)) for a,b in runs)/60
        self.assertTrue(all(b-a>=600 for a,b in runs))
        self.assertGreaterEqual(night, 375.)
        self.assertGreater(pre, 60.)  # Actual daytime deficit remains actionable.
        self.assertLess(pre+post, 300.)  # Frozen 0.6.14 fixture used 315 day minutes.
        self.assertLess(reserve['adaptive_auto_opportunity']['expected_deficit_degree_hours'], 11.)

    def test_already_warm_house_does_not_start_an_unnecessary_day_session(self):
        now, _, _, _, fire, model, weather, settings = cold_day()
        settings = dict(settings, actuator=dict(action='off',changed_at=now.timestamp()-3600),
                        outage_schedule={}, modulation_profile=dict(physical_mode='fixed_6'))
        forecast = background_plan_worker(now,21.7,27.,15.,fire,model,weather,settings)['forecast']
        left = forecast['morning_reserve']['cycle_start']
        self.assertTrue(all(s['start']>=left for s in forecast['heat_segments']))

    def test_night_outage_allows_necessary_daytime_heat_at_fixed_stages(self):
        now, room, floor, outside, fire, model, weather, settings = cold_day()
        left = now.replace(hour=23,minute=0).timestamp()
        right = left+8*3600
        schedule=dict(valid=True, mode='scheduled', known_until=right+86400,
            slots=[dict(start=now.timestamp(),end=right+86400,off=False)],
            outages=[dict(start=left,end=right)])
        for mode in ('fixed_3','fixed_6','fixed_9'):
            with self.subTest(mode=mode):
                changed=dict(settings, outage_schedule=schedule, modulation_profile=dict(physical_mode=mode))
                forecast=background_plan_worker(now,room,floor,outside,fire,model,weather,changed)['forecast']
                self.assertTrue(any(s['start']<left for s in forecast['heat_segments']))
                self.assertTrue(all(s['end']<=left or s['start']>=right for s in forecast['heat_segments']))
                self.assertNotIn('intended_night_plan',forecast)
