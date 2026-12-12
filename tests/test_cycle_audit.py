import unittest
from datetime import datetime,timedelta,timezone
from heating_recovery import HeatingRecovery,cycle_quality_summary
from test_adaptive_learning_windows import samples
import heating_learning_windows as learn


class AuditTests(unittest.TestCase):
    def cycle(self,n=60,skip=(),mode=lambda i:'automatic'):
        app=HeatingRecovery()
        app.memory={}
        app.cfg={'power_accounting_method':'kws'}
        app.power_source='kws_phases'
        app.power_quality='measured'
        at=datetime(2026,11,2,23,tzinfo=timezone.utc)
        for i in range(n+1):
            if i in skip:continue
            kind=mode(i)
            app.observe_cycle_energy(at+timedelta(seconds=i*15),dict(start='23:00',end='07:00'),
                6000.,100.+(n*.025 if i==n else 0.),'on',kind=='automatic',allocation_mode=kind)
        return next(iter(app.memory['cycle_energy'].values()))

    def test_batches(self):
        for n in (60,120):
            e=self.cycle(n)
            self.assertAlmostEqual(e['automatic_kwh'],n*.025)
            self.assertEqual(e['transition_kwh'],0)
            self.assertAlmostEqual(e['phase_allocated_kwh'],e['observed_kwh'])

    def test_mixed_and_gap(self):
        e=self.cycle(mode=lambda i:'manual' if i<20 else 'fallback' if i<40 else 'automatic')
        self.assertGreater(e['manual_kwh'],.4)
        self.assertGreater(e['fallback_kwh'],.4)
        self.assertAlmostEqual(e['other_kwh'],e['manual_kwh']+e['fallback_kwh'])
        self.assertAlmostEqual(e['automatic_kwh']+e['other_kwh']+e['transition_kwh'],1.5)
        self.assertAlmostEqual(e['transition_kwh'],.05)
        self.assertEqual(self.cycle(skip=range(1,9))['transition_kwh'],1.5)

    def test_baselines(self):
        e=dict(start=0,end=100,initial_plan={'kwh':2},last_prestart={'kwh':3,'auto_kwh':5},
               observed_kwh=4,complete=True)
        q=cycle_quality_summary(e,101)
        self.assertEqual(q['prestart_error_kwh'],1)
        self.assertEqual(q['auto_error_kwh'],-1)
        self.assertIsNone(cycle_quality_summary(dict(e,complete=False),101)['auto_error_kwh'])

    def test_dense_reports_supply_storage_windows(self):
        for power in (0.,6.):
            rows=samples(70,5,power=power)
            for r in rows:r['return']=27.
            windows=learn.build_observation_windows(rows,timezone.utc,storage_span=True)['windows']
            self.assertEqual(len(windows),2)
            self.assertLess(windows[0]['end'],windows[1]['start'])
            self.assertTrue(all(w['end']-w['start']>=1800 for w in windows))
            rows[3]['power_quality']='contradictory'
            self.assertFalse(any(w['start']==rows[0]['ts'] for w in
                learn.build_observation_windows(rows,timezone.utc,storage_span=True)['windows']))

    def test_replay_without_changing_model(self):
        import heating_model
        model=dict(heating_model.DEFAULT_MODEL,version=6)
        rows=samples(180,30,power=6.)
        for r in rows:r["weather_issue_at"]=r["ts"]-300
        m=learn.measured_replay(rows,model)
        self.assertEqual(m['3']['n'],1)
        self.assertGreater(m['1']['n'],0)
        rows[5]['power_quality']='contradictory'
        self.assertEqual(learn.measured_replay(rows,model)['3']['n'],0)

    def test_night_priority_retain_only_equivalent_plans(self):
        from heating_stability import equivalent_night_plan
        r=dict(deficit_degree_hours=.4,day_max_shortfall=.1,night_deficit_degree_hours=.05,
               overheat_degree_hours=0.,assessment_until=70000)
        old=dict(morning_reserve=r,energy=12.,maximum=21.,minimum=20.4,
                 heat_segments=[dict(start=20000,end=23600)])
        new=dict(old,heat_segments=[dict(start=20100,end=23700)],
                 morning_reserve=dict(r,deficit_degree_hours=.399))
        self.assertTrue(equivalent_night_plan(old,new,10000))
        self.assertFalse(equivalent_night_plan(old,new,19990))
        self.assertFalse(equivalent_night_plan(old,dict(new,minimum=20.6),10000))
        self.assertFalse(equivalent_night_plan(old,dict(new,energy=11.),10000))

    def test_replay_cache_matches_only_same_immutable_ring(self):
        from heating_model import DEFAULT_MODEL
        model=dict(DEFAULT_MODEL,version=6)
        rows=samples(120,30)
        saved=learn.replay_report(rows,model,{})
        self.assertIs(learn.replay_report(rows,model,saved)['metrics'],saved['metrics'])
        self.assertNotEqual(learn.replay_report(rows[:-1],model,saved)['key'],saved['key'])
        self.assertNotEqual(learn.replay_report(rows,dict(model,version=7),saved)['key'],saved['key'])

    def test_unresolved_fallback_is_historical_only_when_current_tick_healthy(self):
        at=datetime(2026,12,12,12,tzinfo=timezone.utc)
        app=HeatingRecovery()
        app.now=lambda:at
        app.memory=dict(last_successful_tick=at.isoformat(),
            diagnostic_errors={'fallback_command':dict(active=True,last_at=at.timestamp()-90000)})
        values={}
        app.publish=lambda *args,**kw:values.update(kw)
        app.publish_diagnostic_health()
        self.assertIn('fallback_command',values['historical_diagnostic_errors'])
        self.assertTrue(app.memory['diagnostic_errors']['fallback_command']['active'])
        app.memory['temporary_fallback']={'reason':'test'}
        app.publish_diagnostic_health()
        self.assertIn('fallback_command',values['diagnostic_errors'])

    def test_adjacent_conditional_auto_and_base_keep_separate_labels(self):
        from heating_ui import forecast_for_panel
        rows=[dict(start=i*600,end=(i+1)*600,kwh=1.,conditional=True,adaptive_auto=bool(i))
              for i in range(2)]
        self.assertEqual(len(forecast_for_panel(dict(heat_segments=rows))['heat_segments']),2)

    def test_residual_dayparts_require_measured_idle(self):
        from heating_model import DEFAULT_MODEL
        rows=samples(60,30)
        for r in rows:r['solar_factor']=.5
        w=learn.build_observation_windows(rows,timezone.utc)['windows']
        self.assertEqual(learn.solar_dayparts(w,DEFAULT_MODEL,timezone.utc)['morning']['n'],1)
        w[0]['idle']=0
        self.assertEqual(learn.solar_dayparts(w,DEFAULT_MODEL,timezone.utc),{})

    def test_prestart_auto_clips_daytime_and_cycle_boundaries(self):
        from heating_model import heating_cycle
        at=datetime(2026,12,12,22,tzinfo=timezone.utc)
        settings=dict(start='23:00',end='07:00')
        app=HeatingRecovery()
        app.memory={}
        app.observe_cycle_energy(at,settings,0,10,'on',False)
        cycle=heating_cycle(at,settings)
        t=cycle['cycle_start']
        nominal=[dict(start=t-600,end=t+600,kwh=2.),dict(start=t+600,end=t+1200,kwh=1.)]
        f=dict(morning_reserve=dict(cycle,end_cycle_planned_kwh=1.),intended_night_plan=dict(outlook_segments=nominal))
        report=app.cycle_budget(at,f,{})
        self.assertEqual(report['auto_cycle_kwh'],2.)
        self.assertEqual(report['projected_total_kwh'],1.)

    def test_historical_error_requires_unique_reports_and_days(self):
        from heating_recovery import error_band
        at=datetime(2026,12,12,tzinfo=timezone.utc)
        obs=[dict(actual_at=at.timestamp()-i*21600,actual_horizon_hours=3,error=.2,
                  actual_temperature_basis='sensor_report',equipment_version=2,
                  observation_cohort='a',weather_known=True,schedule_known=True) for i in range(32)]
        self.assertEqual(error_band(obs,at,3,2,'a'),.2)
        self.assertIsNone(error_band(obs*2,at,3,3,'a'))
        self.assertIsNone(error_band(obs[:15]*3,at,3,2,'a'))
