import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch
from test_adapter_modulation import HeatingClimate

class FallbackRecoveryTests(unittest.TestCase):
    def app(self,hour=19,grid='on'):
        app=HeatingClimate()
        app.climate_tz=ZoneInfo('Europe/Kiev')
        app.at=datetime(2026,10,12,hour,10,tzinfo=app.climate_tz)
        app.now=lambda:app.at
        app.next_compute=app.at.timestamp()+300
        app.cfg=dict(allow_actuation=True,thermostat='climate.test',mode='mode')
        app.memory=dict(owned=True,last_command='off',command_at=app.at.timestamp()-1000,command_generation=1)
        app.command_pending_until=0
        app.values=dict(thermostat='heat',mode='Автоматичне керування',armed='on',strategy='Тільки в дозволені години',start='23:00',end='07:00')
        app.attrs=dict(current_temperature=23,temperature=26,min_temp=5,max_temp=35,target_temp_step=.5)
        app.raw=lambda key,attribute=None:dict(attributes=app.attrs) if key=='thermostat' and attribute=='all' else app.values.get(key)
        app.get_state=lambda *args,**kwargs:None
        app.val=lambda key,default=None,attribute=None:app.attrs.get(attribute,default) if key=='thermostat' else dict(upper=22.5,native_setpoint=26,power=0).get(key,default)
        app.fresh=lambda *args:False
        app.source_temperature=lambda:(21.8,'Вітальня',21.8,23)
        app.grid_state=lambda:grid
        app.save=lambda:None
        app.publish=lambda *args,**kwargs:None
        app.journal=lambda *args:None
        app.notify_once=lambda *args:None
        app.run_in=lambda *args,**kwargs:None
        app.calls=[]
        def call(service,**kwargs):
            app.calls.append((service,kwargs))
            if service=='climate/set_temperature':
                app.attrs['temperature']=kwargs['temperature']
                if 'hvac_mode' in kwargs:app.values['thermostat']=kwargs['hvac_mode']
            if service=='climate/set_hvac_mode':app.values['thermostat']=kwargs['hvac_mode']
        app.call_service=call
        return app
    def run_action(self,app,action,stamp=None):
        with patch('heating_climate.time.time',return_value=stamp or app.at.timestamp()):app.apply_action(action,False)
    def test_stable_available_temperature_does_not_trigger_auto(self):
        app=self.app();self.run_action(app,'off')
        self.assertEqual(app.values['thermostat'],'heat')
        self.assertEqual(app.attrs['temperature'],21)
        self.assertNotIn('temporary_fallback',app.memory)
    def test_night_only_fallback_uses_safe_target_and_separate_auto_call(self):
        app=self.app();self.run_action(app,'fallback')
        self.assertEqual(app.attrs['temperature'],21)
        self.assertEqual(app.values['thermostat'],'auto')
        self.assertEqual([x[0] for x in app.calls],['climate/set_temperature','climate/set_hvac_mode'])
        self.assertEqual(app.memory['temporary_fallback']['retry_at'],app.next_compute)
    def test_fallback_inside_window_uses_native_target(self):
        app=self.app(23);app.attrs['temperature']=21
        self.run_action(app,'fallback')
        self.assertEqual(app.attrs['temperature'],26)
        self.assertEqual(app.values['thermostat'],'auto')
    def test_auto_is_held_between_full_updates_then_control_is_retried(self):
        app=self.app();self.run_action(app,'fallback')
        self.run_action(app,'off',app.at.timestamp()+15)
        self.assertEqual(app.values['thermostat'],'auto')
        with patch('heating_climate.time.time',return_value=app.next_compute):
            app.resume_temporary_fallback();app.apply_action('off',False)
            app.verify_command(dict(expected='heat',target=21,generation=app.memory['command_generation']))
        self.assertEqual(app.values['thermostat'],'heat')
        self.assertNotIn('temporary_fallback',app.memory)
        self.assertFalse(app.memory.get('recovering_from_fallback'))
    def test_failed_heat_command_goes_to_auto_without_observation(self):
        app=self.app()
        with patch('heating_climate.time.time',return_value=app.at.timestamp()):
            app.verify_command(dict(expected='heat',target=21,generation=1))
        self.assertEqual(app.values['thermostat'],'auto')
        self.assertEqual(app.values['mode'],'Автоматичне керування')
        self.assertFalse(any(x[0]=='input_select/select_option' for x in app.calls))
    def test_missing_power_response_uses_same_temporary_recovery(self):
        app=self.app();app.memory['last_command']='heat'
        with patch('heating_climate.time.time',return_value=app.at.timestamp()):app.verify_boiler_response()
        self.assertEqual(app.values['thermostat'],'auto')
        self.assertIn('temporary_fallback',app.memory)
    def test_grid_loss_never_requests_auto(self):
        app=self.app(grid='off');self.run_action(app,'fallback')
        self.assertEqual(app.values['thermostat'],'heat')
        self.assertEqual(app.attrs['temperature'],21)
        self.assertNotIn('temporary_fallback',app.memory)
    def test_fallback_does_not_republish_recovered_control_incident(self):
        signature="TypeError: unsupported operand type(s) for -: 'NoneType' and 'float'"
        for active in (False,True):
            with self.subTest(active=active):
                app=self.app(23)
                app.memory.update(last_command='heat',control_incident=dict(
                    active=active,incident_id='fixture-old-incident',signature=signature))
                app.published={}
                app.publish=lambda entity,state,**attrs:app.published.update({entity:dict(state=state,**attrs)})
                with patch('heating_recovery.time.time',return_value=app.at.timestamp()):
                    app.verify_boiler_response()
                row=app.published['sensor.heating_controller']
                self.assertEqual(row['state'],'Тимчасовий auto')
                self.assertEqual(row['reason'],'Запит нагріву прийнято, але потужність не підтверджена')
                self.assertEqual(row.get('error'),signature if active else None)
                self.assertEqual(row.get('incident_id'),'fixture-old-incident' if active else None)
                self.assertEqual(app.memory['control_incident']['signature'],signature)  # keep history

    def arm_heat_watchdog(self):
        app=self.app(23)
        stamp=app.at.timestamp()
        app.watchdogs=[]
        app.run_in=lambda callback,delay,**kwargs:app.watchdogs.append((callback,kwargs)) if delay==180 else None
        app.memory['manual_energy']=dict(status='active')
        app.manual_energy_demand=True
        app.attrs['temperature']=21
        self.run_action(app,'heat',stamp)
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertEqual(len(app.watchdogs),1)
        return app,stamp

    def invoke_heat_watchdog(self,watchdog,stamp):
        callback,kwargs=watchdog
        with patch('heating_recovery.time.time',return_value=stamp):
            callback(kwargs)

    def test_old_heat_watchdog_cannot_cancel_new_continuous_heat_episode(self):
        from copy import deepcopy
        app,stamp=self.arm_heat_watchdog()
        old=app.watchdogs[0]
        app.memory['manual_energy']['status']='cancelled'
        app.manual_energy_demand=False
        app._manual_energy_ending=True
        self.run_action(app,'off',stamp+70)
        self.assertEqual(app.memory['last_command'],'off')
        app.memory['manual_energy']=dict(status='active')
        app.manual_energy_demand=True
        app._manual_energy_ending=False
        self.run_action(app,'heat',stamp+159)
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertEqual(len(app.watchdogs),2)
        new=app.watchdogs[1]
        app.calls.clear()
        diag=deepcopy(app.memory.get('command_diagnostic'))
        self.invoke_heat_watchdog(old,stamp+180)
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertNotIn('temporary_fallback',app.memory)
        self.assertEqual(app.memory.get('command_diagnostic'),diag)
        self.assertEqual(app.calls,[])
        self.invoke_heat_watchdog(new,stamp+159+180)
        self.assertEqual(app.memory['last_command'],'fallback')
        self.assertEqual(app.memory['temporary_fallback']['reason'],
                         'Запит нагріву прийнято, але потужність не підтверджена')

    def test_same_episode_setpoint_changes_do_not_invalidate_power_watchdog(self):
        app,stamp=self.arm_heat_watchdog()
        old=app.watchdogs[0]
        generation=app.memory['command_generation']
        app.attrs['current_temperature']=22.5
        self.run_action(app,'heat',stamp+60)
        self.assertGreater(app.memory['command_generation'],generation)
        self.assertEqual(app.memory['command_at'],stamp)
        self.assertEqual(len(app.watchdogs),1)
        self.invoke_heat_watchdog(old,stamp+180)
        self.assertEqual(app.memory['last_command'],'fallback')
        self.assertIn('temporary_fallback',app.memory)

    def test_own_heat_watchdog_keeps_confirmed_power_without_fallback(self):
        app,stamp=self.arm_heat_watchdog()
        app.val=lambda key,default=None,attribute=None:app.attrs.get(attribute,default) if key=='thermostat' else dict(upper=22.5,native_setpoint=26,power=6000).get(key,default)
        app.calls.clear()
        self.invoke_heat_watchdog(app.watchdogs[0],stamp+180)
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertNotIn('temporary_fallback',app.memory)
        self.assertTrue(app.memory['command_diagnostic']['boiler_confirmed'])
        self.assertEqual(app.calls,[])

    def test_duplicate_current_watchdog_delivery_is_consumed_once(self):
        from copy import deepcopy
        app,stamp=self.arm_heat_watchdog()
        measured=[6000]
        app.val=lambda key,default=None,attribute=None:app.attrs.get(attribute,default) if key=='thermostat' else dict(upper=22.5,native_setpoint=26,power=measured[0]).get(key,default)
        app.calls.clear()
        self.invoke_heat_watchdog(app.watchdogs[0],stamp+180)
        self.assertTrue(app.memory['command_diagnostic']['boiler_confirmed'])
        previous=deepcopy(app.memory['command_diagnostic'])
        measured[0]=0
        self.invoke_heat_watchdog(app.watchdogs[0],stamp+181)
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertNotIn('temporary_fallback',app.memory)
        self.assertEqual(app.memory['command_diagnostic'],previous)
        self.assertEqual(app.calls,[])

    def test_current_watchdog_does_not_act_when_grid_missing_or_disarmed(self):
        from copy import deepcopy
        for cause in ('off','unknown','disarmed'):
            with self.subTest(cause=cause):
                app,stamp=self.arm_heat_watchdog()
                app.grid_state=lambda:'on' if cause=='disarmed' else cause
                if cause=='disarmed':app.values['armed']='off'
                previous=deepcopy(app.memory['command_diagnostic'])
                app.calls.clear()
                self.invoke_heat_watchdog(app.watchdogs[0],stamp+180)
                self.assertNotIn('temporary_fallback',app.memory)
                self.assertEqual(app.memory['command_diagnostic'],previous)
                self.assertEqual(app.calls,[])

    def test_manual_disarm_and_observation_are_not_overridden(self):
        app=self.app();app.values['armed']='off'
        with patch('heating_climate.time.time',return_value=app.at.timestamp()):
            app.verify_command(dict(expected='heat',target=21,generation=1))
        self.assertFalse(app.calls)
        app=self.app();self.run_action(app,'fallback');app.values['mode']='Спостереження'
        with patch('heating_climate.time.time',return_value=app.next_compute):app.resume_temporary_fallback()
        self.assertIn('temporary_fallback',app.memory)
        self.run_action(app,'observe')
        self.assertNotIn('temporary_fallback',app.memory)
    def test_late_reports_in_auto_do_not_permanently_pause_the_model(self):
        app=self.app();app.memory['temporary_fallback']=dict(retry_at=app.next_compute)
        with patch('heating_climate.time.time',return_value=app.at.timestamp()):
            app.climate_changed('climate.test','all',None,dict(state='auto',attributes=dict(temperature=26)))
        self.assertFalse(app.calls)
    def test_refused_auto_is_rate_limited_and_keeps_recovery(self):
        app=self.app()
        app.call_service=lambda service,**kwargs:app.calls.append((service,kwargs))
        self.run_action(app,'fallback');count=len(app.calls)
        with patch('heating_climate.time.time',return_value=app.at.timestamp()+12):
            app.verify_command(dict(expected='auto',target=21,generation=app.memory['command_generation']))
        self.assertEqual(len(app.calls),count)
        self.assertIn('temporary_fallback',app.memory)
        self.assertEqual(app.values['mode'],'Автоматичне керування')
    def test_cycle_failure_enters_auto_and_can_retry_next_full_update(self):
        app=self.app();app.log=lambda *args,**kwargs:None
        def failure():raise ValueError('test cycle fault')
        app.tick_inner=failure
        with patch('heating_climate.time.time',return_value=app.at.timestamp()):app.tick()
        self.assertEqual(app.values['thermostat'],'auto')
        self.assertEqual(app.memory['temporary_fallback']['retry_at'],app.next_compute)
    def test_recovery_explicitly_exits_auto_even_when_target_matches(self):
        app=self.app();app.values['thermostat']='auto';app.attrs['temperature']=21
        self.run_action(app,'off')
        self.assertEqual([c[0] for c in app.calls],['climate/set_hvac_mode'])
        self.assertEqual(app.values['thermostat'],'heat')
        self.assertEqual(app.attrs['temperature'],21)
    def test_full_update_can_retry_earlier_when_new_data_arrives(self):
        app=self.app();self.run_action(app,'fallback')
        with patch('heating_recovery.time.time',return_value=app.at.timestamp()+60):
            app.resume_temporary_fallback()
        self.assertNotIn('temporary_fallback',app.memory)
        self.assertTrue(app.memory['recovering_from_fallback'])

if __name__=='__main__':unittest.main()

class FallbackSafetyRegressionTests(unittest.TestCase):
    app=FallbackRecoveryTests.app
    run_action=FallbackRecoveryTests.run_action
    def test_fallback_above_day_upper_uses_waiting_setpoint_without_sleep_helper(self):
        app=self.app(23)
        app.source_temperature=lambda:(23.,'Вітальня',23.,23.)
        self.run_action(app,'fallback')
        self.assertLessEqual(app.attrs['temperature'],21.)
    def test_fallback_during_published_outage_does_not_request_native_heat(self):
        app=self.app(23)
        app.read_outage_schedule=lambda:dict(valid=True,outages=[dict(start=app.at.timestamp()-60,end=app.at.timestamp()+600)])
        self.run_action(app,'fallback')
        self.assertLessEqual(app.attrs['temperature'],21.)

class FinalDispatchGuardTests(unittest.TestCase):
    app=FallbackRecoveryTests.app
    run_action=FallbackRecoveryTests.run_action
    def test_predicted_inertial_overheat_vetoes_minimum_on_hold(self):
        app=self.app(23)
        app.memory.update(last_command='heat',command_at=app.at.timestamp()-30)
        app.decision_context=dict(coast_overheat=True)
        self.run_action(app,'off')
        self.assertLessEqual(app.attrs['temperature'],21.)
    def test_grid_or_upper_change_before_dispatch_vetoes_planned_heat(self):
        for grid,room in [('off',21.8),('unknown',21.8),('on',23.)]:
            with self.subTest(grid=grid,room=room):
                app=self.app(23,grid=grid)
                app.source_temperature=lambda:(room,'Вітальня',room,23.)
                self.run_action(app,'heat')
                self.assertLessEqual(app.attrs['temperature'],21.)
    def test_strategy_change_between_decision_and_dispatch_vetoes_old_heat(self):
        app=self.app(19)
        stamp=app.at.timestamp()
        app.decision_context=dict(settings=dict(strategy='Комфорт протягом доби'),
            forecast=dict(heat_segments=[dict(start=stamp,end=stamp+600)]),planned_demand=True)
        self.run_action(app,'heat')
        self.assertLessEqual(app.attrs['temperature'],21.)

    def test_manual_disarm_or_observe_before_dispatch_blocks_heat_and_fallback(self):
        for action in ('heat','fallback'):
            for guard in ('armed','mode'):
                with self.subTest(action=action,guard=guard):
                    app=self.app(23)
                    app.values[guard]='off' if guard=='armed' else 'Спостереження'
                    self.run_action(app,action)
                    self.assertFalse(any(c[0]=='climate/set_hvac_mode' and c[1].get('hvac_mode')=='auto' for c in app.calls))
                    self.assertLessEqual(app.attrs['temperature'],21.)
    def test_manual_request_starts_immediately_after_stop(self):
        app=self.app(17)
        stamp=app.at.timestamp()
        app.memory.update(last_command='off',command_at=stamp-30,
                          manual_energy=dict(status='active',target_kwh=1))
        app.manual_energy_demand=True
        app.decision_context=dict(forecast=dict(heat_segments=[]))
        app.attrs['temperature']=21
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertEqual(app.attrs['temperature'],25)

    def test_automatic_and_inactive_manual_request_keep_restart_pause(self):
        for status in (None,'cancelled','completed'):
            with self.subTest(status=status):
                app=self.app(23)
                stamp=app.at.timestamp()
                app.memory.update(last_command='off',command_at=stamp-30,
                                  manual_energy=dict(status=status))
                # Even an old manual flag cannot bypass the automatic pause.
                app.manual_energy_demand=bool(status)
                app.decision_context=dict(forecast=dict(heat_segments=[dict(start=stamp,end=stamp+1800)]))
                app.attrs['temperature']=21
                self.run_action(app,'heat')
                self.assertEqual(app.memory['last_command'],'off')
                self.assertLessEqual(app.attrs['temperature'],21)

    def test_immediate_manual_start_ignores_planned_pre_outage_stop_with_real_grid(self):
        app=self.app(23)
        stamp=app.at.timestamp()
        # Scheduled outage starts soon, but an active, explicit manual request uses actual grid.
        app.read_outage_schedule=lambda:dict(valid=True,mode='scheduled',
            outages=[dict(start=stamp+600,end=stamp+7200)],slots=[])
        app.memory.update(last_command='off',command_at=stamp-30,
                          manual_energy=dict(status='active'))
        app.manual_energy_demand=True
        app.decision_context=dict(forecast=dict(heat_segments=[]))
        app.attrs['temperature']=21
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertEqual(app.attrs['temperature'],25)

    def test_scheduled_guard_still_blocks_auto_and_inactive_manual_flags(self):
        for status in (None,'cancelled','completed'):
            with self.subTest(status=status):
                app=self.app(23)
                stamp=app.at.timestamp()
                app.read_outage_schedule=lambda:dict(valid=True,mode='scheduled',
                    outages=[dict(start=stamp+600,end=stamp+7200)],slots=[])
                app.memory.update(last_command='off',command_at=stamp-1000,
                                  manual_energy=dict(status=status))
                app.manual_energy_demand=bool(status)
                app.decision_context=dict(forecast=dict(heat_segments=[dict(start=stamp,end=stamp+600)]))
                app.attrs['temperature']=21
                self.run_action(app,'heat')
                self.assertEqual(app.memory['last_command'],'off')
                self.assertLessEqual(app.attrs['temperature'],21)

    def test_manual_completion_inside_schedule_guard_cannot_inherit_stale_planned_demand(self):
        app=self.app(23)
        stamp=app.at.timestamp()
        app.read_outage_schedule=lambda:dict(valid=True,mode='scheduled',
            outages=[dict(start=stamp+600,end=stamp+7200)],slots=[])
        app.memory.update(last_command='heat',command_at=stamp-30,
                          manual_energy=dict(status='completed'))
        app.manual_energy_demand=False
        app._manual_energy_ending=True
        app.decision_context=dict(forecast=dict(heat_segments=[dict(start=stamp,end=stamp+600)]))
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'off')
        self.assertLessEqual(app.attrs['temperature'],21)

    def test_immediate_manual_start_does_not_bypass_grid_upper_or_manual_mode(self):
        for guard in ('grid_off','grid_unknown','upper','disarm','observe'):
            with self.subTest(guard=guard):
                app=self.app(17,grid={'grid_off':'off','grid_unknown':'unknown'}.get(guard,'on'))
                stamp=app.at.timestamp()
                app.memory.update(last_command='off',command_at=stamp-30,
                                  manual_energy=dict(status='active'))
                app.manual_energy_demand=True
                app.decision_context=dict(forecast=dict(heat_segments=[]))
                app.attrs['temperature']=21
                if guard=='upper':app.source_temperature=lambda:(23.,'Вітальня',23.,23.)
                if guard=='disarm':app.values['armed']='off'
                if guard=='observe':app.values['mode']='Спостереження'
                self.run_action(app,'heat')
                self.assertEqual(app.memory['last_command'],'off')
                self.assertLessEqual(app.attrs['temperature'],21)

    def test_manual_only_heat_then_plan_handoff_does_not_issue_stop(self):
        app=self.app(23)
        stamp=app.at.timestamp()
        app.manual_energy_demand=True
        app.decision_context=dict(forecast=dict(heat_segments=[]))
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertEqual(app.attrs['temperature'],25)
        app.calls.clear()
        app.manual_energy_demand=False
        app._manual_energy_ending=True
        app.decision_context=dict(forecast=dict(heat_segments=[dict(start=stamp,end=stamp+600)]))
        self.run_action(app,'heat',stamp+30)
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertFalse(app.calls)
        # Explicit manual-only release must beat the normal 10 minute hold.
        app.decision_context=dict(forecast=dict(heat_segments=[]))
        self.run_action(app,'off',stamp+60)
        self.assertEqual(app.memory['last_command'],'off')
        self.assertLessEqual(app.attrs['temperature'],21)

    def test_manual_energy_cannot_override_final_grid_or_temperature_interlock(self):
        for grid,room in [('off',21.8),('unknown',21.8),('on',23.)]:
            with self.subTest(grid=grid,room=room):
                app=self.app(23,grid=grid)
                app.manual_energy_demand=True
                app.source_temperature=lambda:(room,'Вітальня',room,23.)
                app.decision_context=dict(forecast=dict(heat_segments=[]))
                self.run_action(app,'heat')
                self.assertEqual(app.memory['last_command'],'off')
                self.assertLessEqual(app.attrs['temperature'],21.)

    def test_adaptive_only_dispatch_requires_live_confirmation_and_revocation_beats_hold(self):
        app=self.app(23)
        stamp=app.at.timestamp()
        app.attrs['temperature']=21
        app.decision_context=dict(forecast=dict(heat_segments=[]),adaptive_night_opportunity=True)
        app.confirm_adaptive_night=lambda context:False
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'off')
        self.assertFalse(app.memory.get('adaptive_night_active'))
        app.confirm_adaptive_night=lambda context:True
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertTrue(app.memory['adaptive_night_active'])
        # A later tick withdrew the offer, but the generic minimum-on logic
        # still requests heat. The final command gate must stop immediately.
        app.decision_context['adaptive_night_opportunity']=False
        self.run_action(app,'heat',stamp+30)
        self.assertEqual(app.memory['last_command'],'off')
        self.assertLessEqual(app.attrs['temperature'],21)
        self.assertFalse(app.memory.get('adaptive_night_active'))

    def test_adaptive_stop_and_valid_main_plan_handoff(self):
        for handoff in (False,True):
            with self.subTest(handoff=handoff):
                app=self.app(23)
                stamp=app.at.timestamp()
                app.attrs['temperature']=25
                app.memory.update(last_command='heat',command_at=stamp-30,
                                  adaptive_night_active=True)
                app.decision_context=dict(forecast=dict(heat_segments=(
                    [dict(start=stamp,end=stamp+600)] if handoff else [])),
                    adaptive_night_opportunity=False)
                self.run_action(app,'heat' if handoff else 'off')
                self.assertEqual(app.memory['last_command'],'heat' if handoff else 'off')
                self.assertFalse(app.memory.get('adaptive_night_active'))
                if not handoff:self.assertLessEqual(app.attrs['temperature'],21)

    def test_manual_pause_with_missing_thermostat_temperature_never_enters_auto(self):
        app=self.app(23);app.values['armed']='off';app.attrs['current_temperature']=None
        self.run_action(app,'fallback')
        self.assertFalse(any(c[0]=='climate/set_hvac_mode' and c[1].get('hvac_mode')=='auto' for c in app.calls))


class ConfirmedSupplyDispatchTests(unittest.TestCase):
    app=FallbackRecoveryTests.app
    run_action=FallbackRecoveryTests.run_action

    def published_blackout(self,app,begin,end):
        return dict(valid=True,mode='scheduled',
                    outages=[dict(start=begin,end=end)],slots=[])

    def test_pre_stop_overrides_existing_heat_and_minimum_on(self):
        app=self.app(23)
        app.at=app.at.replace(minute=50)
        begin=app.at.timestamp()+600
        app.read_outage_schedule=lambda:self.published_blackout(app,begin,begin+10800)
        app.memory.update(last_command='heat',command_at=app.at.timestamp()-60)
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'off')
        self.assertEqual(app.values['thermostat'],'heat')
        self.assertLessEqual(app.attrs['temperature'],21)

    def test_temporary_fallback_cannot_heat_during_pre_stop(self):
        app=self.app(23)
        app.at=app.at.replace(minute=50)
        begin=app.at.timestamp()+600
        app.read_outage_schedule=lambda:self.published_blackout(app,begin,begin+10800)
        app.memory.update(last_command='heat',command_at=app.at.timestamp()-60,
                          temporary_fallback=dict(reason='test',retry_at=app.at.timestamp()+300))
        self.run_action(app,'fallback')
        self.assertEqual(app.memory['last_command'],'off')
        self.assertNotEqual(app.values['thermostat'],'auto')
        self.assertLessEqual(app.attrs['temperature'],21)

    def test_confirmed_early_supply_allows_heat_and_grid_loss_cancels(self):
        app=self.app(0)
        app.at=app.at.replace(minute=15)
        begin=app.at.timestamp()-900
        app.read_outage_schedule=lambda:self.published_blackout(app,begin,begin+10800)
        app._actual_grid_on_since=app.at.timestamp()-1800
        app._actual_grid_observed_at=app.at.timestamp()-15
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'heat')
        app.grid_state=lambda:'unknown'
        self.run_action(app,'heat',app.at.timestamp()+15)
        self.assertEqual(app.memory['last_command'],'off')
        self.assertIsNone(app._actual_grid_on_since)

    def test_pre_blackout_heat_survives_replans_until_ten_minutes_elapsed(self):
        from datetime import timedelta
        app=self.app(20)
        app.at=app.at.replace(minute=35)
        initial=app.at.timestamp()
        blackout=app.at.replace(hour=21,minute=0).timestamp()
        app.read_outage_schedule=lambda:self.published_blackout(app,blackout,blackout+10800)
        app.decision_context=dict(forecast=dict(
            heat_segments=[dict(start=initial-60,end=blackout-600)],
            approved_window_extensions=[[initial-900,blackout-600]]))
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertGreater(app._heat_exception_until,initial+599)
        self.assertEqual(app.attrs['temperature'],25)
        # A fresh optimisation deletes the old heat segment, but cannot stop
        # the just-started 10-minute minimum while supply and safety are good.
        app.decision_context=dict(forecast=dict(heat_segments=[]))
        app.at+=timedelta(minutes=2)
        self.run_action(app,'off')
        self.assertEqual(app.memory['last_command'],'heat')
        self.assertEqual(app.attrs['temperature'],25)
        app.at+=timedelta(minutes=8,seconds=1)
        self.run_action(app,'off')
        self.assertEqual(app.memory['last_command'],'off')
        self.assertLessEqual(app.attrs['temperature'],21)

    def test_hard_blackout_cutoff_vetoes_even_committed_heat(self):
        from datetime import timedelta
        app=self.app(20)
        app.at=app.at.replace(minute=46)
        blackout=app.at.replace(hour=21,minute=0).timestamp()
        app.read_outage_schedule=lambda:self.published_blackout(app,blackout,blackout+10800)
        app.memory.update(last_command='heat',command_at=app.at.timestamp()-60)
        app._heat_exception_policy=('Тільки в дозволені години','23:00','07:00')
        app._heat_exception_until=app.at.timestamp()+540
        app.at=app.at.replace(minute=50)
        self.run_action(app,'heat')
        self.assertEqual(app.memory['last_command'],'off')
        self.assertLessEqual(app.attrs['temperature'],21)

    def test_strict_window_end_remains_hard_even_during_minimum_on(self):
        from datetime import timedelta
        app=self.app(6)
        app.at=app.at.replace(minute=59)
        app.memory.update(last_command='heat',command_at=app.at.timestamp()-60)
        app.at+=timedelta(minutes=1)
        self.run_action(app,'off')
        self.assertEqual(app.memory['last_command'],'off')

    def test_short_confirmed_real_return_can_heat_only_after_scheduled_guard(self):
        for minute,second,expected in ((14,45,'off'),(15,0,'heat')):
            with self.subTest(minute=minute,second=second):
                app=self.app(0)
                app.at=app.at.replace(minute=minute,second=second)
                begin=app.at.replace(minute=0,second=0).timestamp()
                app.read_outage_schedule=lambda:self.published_blackout(app,begin,begin+10800)
                app._actual_grid_on_since=begin+300
                app._actual_grid_observed_at=app.at.timestamp()-15
                self.run_action(app,'heat')
                self.assertEqual(app.memory['last_command'],expected)


class HealthContractTests(unittest.TestCase):
    def test_health_exposes_fresh_heartbeat_and_writer_state(self):
        app=HeatingClimate();app.at=datetime(2026,10,12,19,10,tzinfo=ZoneInfo('Europe/Kiev'));app.now=lambda:app.at
        app.memory={'last_successful_tick':app.at.isoformat(),'owned':True}
        published={};app.publish=lambda entity,state,**attrs:published.update({entity:dict(state=state,**attrs)})
        app.publish_diagnostic_health()
        self.assertEqual(published['sensor.heating_diagnostics']['heartbeat_state'],'fresh')
        self.assertEqual(published['sensor.heating_diagnostics']['writer_state'],'owned')
        self.assertEqual(published['sensor.heating_diagnostics']['heartbeat_age_seconds'],0.)

