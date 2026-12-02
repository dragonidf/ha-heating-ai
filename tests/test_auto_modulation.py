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

    def test_external_demand_has_same_holdout_without_forging_controller_command(self):
        rows=auto_rows()
        for row in rows:
            row["auto_request_source"]="external"
            row["auto_request_at"]=row["heat_command_at"]
            row["heating_requested"]=False
            row["heat_command_at"]=None
            row["auto_interval"]["request_source"]="external"
        profile=learn_power_modes(rows,auto_equipment=2,tz=ZoneInfo('Europe/Kyiv'))['candidates']['auto']
        self.assertTrue(profile["electrical_validated"])
        self.assertFalse(profile["validated"])
        self.assertEqual([b["measured_kw"] for b in profile["bands"]],[9.,6.,3.,0.])
        for row in rows:
            row["auto_request_at"]=None
        self.assertEqual(learn_power_modes(rows,auto_equipment=2)['candidates']['auto']['observed_intervals'],0)

    def test_auto_uses_whole_sessions_when_first_training_day_is_short(self):
        zone = ZoneInfo('Europe/Kyiv')
        start = datetime(2026,10,26,9,tzinfo=zone).timestamp()
        source = auto_rows()

        def session(at, samples):
            command = at-120
            rows = [dict(row, ts=at+i*300, heat_command_at=command,
                        auto_interval={**row['auto_interval'],'identity':(command,2)})
                    for i,row in enumerate(source[:samples])]
            rows.append(dict(rows[-1],ts=at+samples*300,heating_requested=False,heat_command_at=None))
            return rows

        second_day = start+86400
        rows = (session(start,11)+session(second_day,25)+session(second_day+14400,25)
                +session(start+172800,25))
        profile = learn_power_modes(rows,auto_equipment=2,tz=zone)['candidates']['auto']
        self.assertTrue(profile['electrical_validated'],profile['status'])
        self.assertEqual(profile['electrical_holdout_days'],2)
        self.assertGreater(profile['minutes'],60)
        self.assertLess(profile['training_until'],second_day+14400)
        self.assertLess(profile['holdout_mae_kw'],profile['baseline_mae_kw'])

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

    def test_assumed_auto_uses_upper_9kw_without_charging_forecast_energy(self):
        now=datetime(2026,10,12,23,tzinfo=ZoneInfo('Europe/Kyiv'))
        profile=power_profile('auto',{},None,2,kws=True)
        settings=dict(start='23:00',end='07:00',strategy='Тільки в дозволені години',
                      target=23,lower=21.5,upper=25,night_price=2.16,day_price=4.32,
                      modulation_profile=profile)
        plan=_plan(now,20.,25.,5.,0.,DEFAULT_MODEL,[],settings,hours_override=.5)
        self.assertEqual(plan['energy'],1.5)
        steps=[p for r in plan['curve'] for p in r['_fine']]
        self.assertTrue(any(p['upper_temperature']>p['temperature'] for p in steps[1:]))

    def test_auto_upper_stops_heat_at_storage_limit_even_in_uncovered_band(self):
        now=datetime(2026,10,12,23,tzinfo=ZoneInfo('Europe/Kyiv'))
        settings=dict(start='23:00',end='07:00',strategy='Тільки в дозволені години',
                      target=25.,lower=23.,upper=27.,night_price=2.16,day_price=4.32)
        model=dict(DEFAULT_MODEL,floor_decay=.10,heat_gain=1.4)
        assumed=power_profile('auto',{},None,2,kws=True)
        covered_elsewhere=learn_power_modes(auto_rows(),auto_equipment=2)['candidates']['auto']
        covered_elsewhere.update(validated=True,thermal_validation_status='passed',conservative_upper_kw=9.)
        self.assertEqual(modulation_power(49.2,covered_elsewhere),3.)
        for profile in (assumed,covered_elsewhere):
            with self.subTest(profile=profile.get('source_schema')):
                plan=_plan(now,20.,49.2,5.,0.,model,[],dict(settings,modulation_profile=profile),
                           hours_override=.5)
                self.assertEqual(plan['energy'],0.)
                self.assertGreater(plan['candidate_rejections']['upper_temperature'],0)

    def test_collects_only_covered_seconds_at_real_controller_cadence(self):
        from test_native_v1_production import package
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from zipfile import ZipFile
        from tools.build_marketplace import build
        with TemporaryDirectory() as path:
            root=Path(path)
            build(root/'candidate.zip')
            with ZipFile(root/'candidate.zip') as z:
                z.extractall(root/'package')
            with package(root/'package') as (production, _):
                app=Mock(_auto_previous=None,_auto_interval=None,
                         cfg={"boiler_power_mode":"auto","power_accounting_method":"kws"},
                         memory={"command_at":700.,"equipment_version":2,"owned":True,"last_command":"heat"},
                         planning_grid_state="on",voltage_status={"voltage_qualified":True},
                         equipment_status={"ready":True},power_source="kws_phases",power_quality="measured",
                         _sample_return_qualified=True)
                for tick in range(21):
                    # A report held across two 15 s controller ticks; one missing tick,
                    # one additional block spans 9, 6 and measured zero duty.
                    watts=(9.,6.,0.)[(tick//4)%3]
                    app.power_quality='unknown' if tick==10 else 'measured'
                    with patch.object(production.time,'time',return_value=1000.+15*tick):
                        production.NativeController._capture_auto_power(app,watts,25.)
                captured=app._auto_interval
        row=dict(ts=1000.,boiler_power_mode='auto',boiler_mode_confirmed=True,
                 power_source='kws_phases',power_quality='measured',equipment_version=2,
                 grid='on',heating_requested=True,heat_command_at=700.)
        self.assertEqual(captured['seconds'],270.)
        self.assertLess(sum(captured['bands']['24']['stages'].values()),270.)
        rows=[row,dict(row,ts=1300.,auto_interval=captured),
              dict(row,ts=1600.,heating_requested=False)]
        profile=learn_power_modes(rows,auto_equipment=2)['candidates']['auto']
        self.assertEqual(profile['observed_intervals'],1)
        self.assertEqual(profile['observed_minutes'],4.5)
        self.assertEqual(profile['rejection_counts']['kws_measurement_unqualified'],1)
        for overrides,reason in (
            (dict(seconds=254.),'insufficient_confirmed_coverage'),
            (dict(rejections={'grid_or_voltage_unqualified':1}),'auto_interval_context_changed'),
        ):
            with self.subTest(reason=reason):
                rows[1]['auto_interval']={**captured,**overrides}
                profile=learn_power_modes(rows,auto_equipment=2)['candidates']['auto']
                self.assertEqual(profile['observed_intervals'],0)
                self.assertEqual(profile['rejection_counts'][reason],1)


    def test_native_external_auto_capture_requires_fresh_thermostat_demand(self):
        from test_native_v1_production import package
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from zipfile import ZipFile
        from tools.build_marketplace import build
        from datetime import timezone
        with TemporaryDirectory() as folder:
            root=Path(folder)
            build(root/'candidate.zip')
            with ZipFile(root/'candidate.zip') as z:
                z.extractall(root/'package')
            with package(root/'package') as (production, _):
                cls=production.NativeController
                app=Mock(_auto_previous=None,_auto_interval=None,
                         _auto_external_signature=None,_auto_external_request_at=None,
                         cfg={"boiler_power_mode":"auto","power_accounting_method":"kws"},
                         memory={"equipment_version":2,"owned":False,"last_command":"off"},
                         planning_grid_state="on",voltage_status={"voltage_qualified":True},
                         equipment_status={"ready":True},power_source="kws_phases",power_quality="measured",
                         _sample_return_qualified=True)
                app._external_auto_request=lambda now:cls._external_auto_request(app,now)
                for tick in range(27):
                    stamp=1000.+15*tick
                    row=dict(state="heat",last_reported=datetime.fromtimestamp(stamp,timezone.utc).isoformat(),
                             attributes=dict(temperature=24.,current_temperature=21.))
                    app.raw.side_effect=lambda key,attribute=None: "Спостереження" if key=="mode" else row
                    with patch.object(production.time,'time',return_value=stamp):
                        cls._capture_auto_power(app,0. if tick>=20 else 6.,25.)
                self.assertEqual(app._auto_external_request_at,1000.)
                self.assertEqual(app._auto_interval["request_source"],"external")
                self.assertEqual(app._auto_interval["seconds"],300.)
                self.assertGreater(app._auto_interval["bands"]["24"]["stages"]["0"],0.)
                for bad in (dict(state="off"),dict(attributes={"temperature":21.,"current_temperature":21.}),
                            dict(last_reported=datetime.fromtimestamp(1000.,timezone.utc).isoformat()),
                            dict(attributes={"hvac_action":"idle","temperature":24.,"current_temperature":21.})):
                    app._auto_external_request_at=1000.
                    app._auto_external_signature=("heat",24.,"temperature_demand")
                    record={**row,**bad}
                    app.raw.side_effect=lambda key,attribute=None:"Спостереження" if key=="mode" else record
                    with patch.object(production.time,'time',return_value=1420.):
                        cls._capture_auto_power(app,0.,25.)
                    self.assertIsNone(app._auto_external_request_at)
                    self.assertIsNone(app._auto_previous)

    def test_active_meter_does_not_wait_for_exact_stage(self):
        app=Mock(stage='6 кВт',kws_stage_candidate=None)
        HeatingClimate.kws_stage_update(app,9.)
        self.assertTrue(app.kws_stage_candidate)
        self.assertIn(('binary_sensor.heating_boiler_active','on'),
                      [event.args for event in app.publish.call_args_list])
        HeatingClimate.kws_stage_update(app,None)
        self.assertIn(('binary_sensor.heating_boiler_active',None),
                      [event.args for event in app.publish.call_args_list])
