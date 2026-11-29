from datetime import datetime
import json
import unittest
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import test_adapter_modulation  # Installs the existing AppDaemon fixture.
from heating_climate import HeatingClimate
from heating_model import DEFAULT_MODEL, _plan, learn_power_modes, modulation_power, power_profile


def auto_rows():
    rows=[]
    for day in range(4):
        start=1793055600.+day*86400
        for i in range(25):
            band=i%4
            kw=(9.,6.,3.,0.)[band]
            temperature=25.+2*band
            rows.append(dict(ts=start+i*300,measurement_version=3, power_source='kws_phases',
                power_quality='measured',power=kw,grid='on',heating_requested=True,
                heat_command_at=start-120,boiler_power_mode='auto',boiler_mode_confirmed=True,
                equipment_version=2,**{'return':temperature},auto_interval=dict(identity=(start-120,2),
                    seconds=300.,bands={str(int(temperature)-1):dict(seconds=300.,kw_seconds=kw*300,
                    stages={str(int(kw)):300.})})))
        rows.append(dict(rows[-1],ts=start+25*300,heating_requested=False,heat_command_at=None))
    return rows


class AutoModulation(unittest.TestCase):
    def test_auto_holdout_uses_two_days_without_room_reports(self):
        rows=json.loads(json.dumps(auto_rows()))
        output=learn_power_modes(rows,auto_equipment=2,tz=ZoneInfo('Europe/Kyiv'))
        profile=output['candidates']['auto']
        self.assertTrue(profile['electrical_validated'])
        self.assertFalse(profile['validated'])
        self.assertEqual(profile['electrical_holdout_days'],2)
        self.assertEqual(profile['holdout_energy_mae_kwh'],0.)
        self.assertEqual([row['measured_kw'] for row in profile['bands']],[9.,6.,3.,0.])
        self.assertEqual([row['stage_minutes'] for row in profile['bands']],
                         [{str(k):60.} for k in (9,6,3,0)])

    def test_auto_rejects_legacy_and_other_revisions(self):
        rows=auto_rows()
        for row in rows:
            row.pop('auto_interval')
        fit=learn_power_modes(rows,auto_equipment=2)
        self.assertEqual(fit['candidates']['auto']['intervals'],0)
        fit=learn_power_modes(auto_rows(),auto_equipment=3)
        self.assertEqual(fit['candidates']['auto']['intervals'],0)

    def test_auto_falls_back_in_unobserved_band(self):
        profile=dict(physical_mode='auto',source_schema='kws_auto_v1',validated=True,
                     bands=[dict(return_c=25,return_min=24,return_max=26,power_kw=6.)])
        self.assertEqual(modulation_power(25,profile),6.)
        self.assertEqual(modulation_power(26.1,profile),3.)
        self.assertEqual(modulation_power(27.,profile,return_offset=-2.),6.)
        self.assertEqual(modulation_power(27.,profile,return_offset=-2.,ahead_minutes=60),3.)
        old=dict(bands=profile['bands'],intervals=4)
        self.assertEqual(modulation_power(25,power_profile('auto',{},old,1,kws=True)),3.)

    def test_validated_curve_changes_simulated_energy_and_kw_per_step(self):
        profile=learn_power_modes(auto_rows(),auto_equipment=2)['candidates']['auto']
        profile.update(validated=True,thermal_validation_status='passed',conservative_upper_kw=9.)
        now=datetime(2026,10,12,23,tzinfo=ZoneInfo('Europe/Kyiv'))
        settings=dict(start='23:00',end='07:00',strategy='Тільки в дозволені години',
                      target=23,lower=21.5,upper=25,night_price=2.16,day_price=4.32,
                      modulation_return_offset=-1.)
        fixed=dict(physical_mode='auto',bands=[])
        baseline,candidate=(_plan(now,20.,25.,5.,0.,DEFAULT_MODEL,[],
            dict(settings,modulation_profile=p),hours_override=1) for p in (fixed,profile))
        segments=[s for row in candidate['curve'] for s in row['heat_segments']]
        self.assertEqual({s['power_kw'] for s in segments},{6.,9.})
        self.assertEqual(baseline['energy'],3.)
        self.assertAlmostEqual(candidate['energy'],sum(s['kwh'] for s in segments))
        self.assertGreater(candidate['energy'],6.)

    def test_active_meter_does_not_wait_for_exact_stage(self):
        app=Mock(stage='6 кВт',kws_stage_candidate=None)
        HeatingClimate.kws_stage_update(app,9.)
        self.assertTrue(app.kws_stage_candidate)
        self.assertIn(('binary_sensor.heating_boiler_active','on'),
                      [event.args for event in app.publish.call_args_list])
        HeatingClimate.kws_stage_update(app,None)
        self.assertIn(('binary_sensor.heating_boiler_active',None),
                      [event.args for event in app.publish.call_args_list])
