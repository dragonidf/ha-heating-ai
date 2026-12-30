"""Explicit manual heat integrates through the native writer, never the plan."""
import asyncio
from datetime import datetime, timezone
import time
import unittest
from unittest.mock import Mock, AsyncMock
import test_native_v1_production as fixtures
import test_planned_execution as planned

MODE = 'Ручний нагрів'

class ManualUpperModeTests(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.ProductionTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.ProductionTests.tearDownClass.__func__)
    config = fixtures.ProductionTests.config

    def controller(self, component):
        hass, app = fixtures.ProductionTests.controller(self, component)
        app.cfg.update(room='sensor.room', upper='input_number.upper', strategy='input_select.strategy', power_accounting_method='kws', energy='sensor.energy')
        app.cfg['return'] = 'sensor.return'
        app.args.update(app.cfg)
        stamp=time.time()
        for entity,value in [('sensor.room',20),('sensor.return',30),('input_number.upper',22.2),('input_select.strategy','Авто'),('sensor.energy',12)]:
            hass.rows[entity]=fixtures.State(entity,value,at=stamp)
        t=hass.rows['climate.boiler']
        t.state='off'
        t.attributes.update(current_temperature=21,temperature=20,min_temp=5,max_temp=35,target_temp_step=.5)
        t.last_updated=t.last_reported=datetime.fromtimestamp(stamp,timezone.utc)
        app.temperature_quality={'primary_status':'normal','primary_usable':True}
        app.source_temperature=lambda:(float(hass.rows['sensor.room'].state),'Вітальня',float(hass.rows['sensor.room'].state),21)
        app.val=lambda role,default=None,attribute=None: (float(hass.rows['sensor.energy'].state) if role=='energy' else (hass.rows[app.cfg[role]].attributes.get(attribute,default) if attribute else float(hass.rows[app.cfg[role]].state)) if role in app.cfg and app.cfg[role] in hass.rows else default)
        app.save=Mock()
        app.publish=Mock()
        app.decision_event=Mock()
        app.grid_state=lambda:'on'
        app.async_voltage_status=lambda:{'voltage_qualified':True,'status':'NORMAL','affected_phases':[],'reason':'normal'}
        app.async_kws_status=lambda:{'ready':True,'hard_stop':False,'reason':'ready'}
        app.outage_execution_schedule=lambda **kwargs:{'valid':True,'outages':[{'start':stamp-60,'end':stamp+600}]}
        app.active_upper=lambda:22.2
        app.minimum_heat_commit=lambda *args:False
        app.update_in_progress=lambda:False
        app._reconcile_writer_fence=lambda:None
        app._manual_verified_power=lambda stamp:(0.,stamp)
        app.run_in=Mock()
        async def service(domain, service, data, **kwargs):
            row=hass.rows[data['entity_id']]
            if service=='set_temperature':row.attributes['temperature']=data['temperature']
            elif service=='set_hvac_mode':row.state=data['hvac_mode']
            row.context=kwargs['context']
            row.last_updated=row.last_reported=datetime.fromtimestamp(time.time(),timezone.utc)
        hass.services.async_call=AsyncMock(side_effect=service)
        return hass,app

    async def select(self,hass,app,old='Автоматичне керування'):
        hass.rows['input_select.mode'].replace(MODE,context='explicit-owner')
        await asyncio.to_thread(app.manual_intent_changed,'input_select.mode','all',{'state':old},{'state':MODE},{})

    async def test_manual_upper_overrides_plan_and_stops_once_at_upper(self):
        with fixtures.package(self.root/'package') as (component,_):
            hass,app=self.controller(component)
            await self.select(hass,app)
            await asyncio.to_thread(app.apply_action,'off',False)
            self.assertEqual(hass.rows['climate.boiler'].state,'heat')
            self.assertGreater(hass.rows['climate.boiler'].attributes['temperature'],21)
            hass.rows['sensor.room'].state='22.2'
            await asyncio.to_thread(app.apply_action,'heat',False)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            hass.rows['sensor.room'].state='20'
            await asyncio.to_thread(app.apply_action,'heat',False)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')

    async def test_manual_upper_mode_persisted_on_start_does_not_start_heat(self):
        with fixtures.package(self.root/'package') as (component,_):
            hass,app=self.controller(component)
            hass.rows['input_select.mode'].replace(MODE,context='restored-ha-storage')
            await asyncio.to_thread(app.apply_action,'heat',False)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            self.assertEqual(hass.services.async_call.await_count,0)

    async def test_exhausted_manual_exit_stop_never_suppresses_hard_safety(self):
        for hazard in ('voltage','kws'):
            with self.subTest(hazard=hazard), fixtures.package(self.root/'package') as (component,_):
                hass,app = self.controller(component)
                hass.rows['input_select.mode'].replace('Спостереження',context='explicit-owner')
                hass.rows['climate.boiler'].state='heat'
                app._manual_upper_run=dict(status='cancelled',stop_pending=True,stop_attempts=8)
                if hazard=='voltage':
                    app.async_voltage_status=lambda:{'voltage_qualified':False,'status':'HIGH_VOLTAGE',
                        'affected_phases':['L3'],'reason':'overvoltage','physical_grid':'on','contact_on':True,
                        'minimum_v':185,'maximum_v':260,'phases_v':[230.,230.,265.]}
                else:
                    app.async_kws_status=lambda:{'ready':False,'hard_stop':True,'reason':'kws_protection',
                        'kws_fault_state':'on','kws_fault':4}
                await asyncio.to_thread(app.apply_action,'observe',False)
                self.assertEqual(hass.rows['climate.boiler'].state,'off')

    async def test_restart_never_claims_an_existing_heat_request_was_stopped(self):
        with fixtures.package(self.root/'package') as (component,_):
            hass,app=self.controller(component)
            hass.rows['input_select.mode'].replace(MODE,context='restored-ha-storage')
            hass.rows['climate.boiler'].state='heat'
            await asyncio.to_thread(app.apply_action,'heat',False)
            self.assertEqual(hass.rows['climate.boiler'].state,'heat')
            self.assertEqual(hass.services.async_call.await_count,0)
            self.assertEqual(app.publish.call_args.kwargs['manual_upper_status'],'cancelled')
            self.assertIn('не вимкнено',app.publish.call_args.kwargs['reason'])

    async def test_manual_upper_waits_for_actual_grid_not_schedule(self):
        with fixtures.package(self.root/'package') as (component,_):
            hass,app=self.controller(component)
            app.grid_state=lambda:'off'
            await self.select(hass,app)
            await asyncio.to_thread(app.apply_action,'heat',False)
            self.assertEqual(hass.services.async_call.await_count,0)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            app.grid_state=lambda:'on'
            await asyncio.to_thread(app.apply_action,'off',False)
            self.assertEqual(hass.rows['climate.boiler'].state,'heat')

class ManualUpperAdvisoryTests(unittest.TestCase):
    def test_full_and_fast_planner_tick_leave_manual_mode_advisory(self):
        fixture=planned.PlannedExecutionTests()
        actions,status=fixture.cycle(planned=True,mode=MODE,outage_sequence=['off','off'])
        self.assertEqual(fixture.planner_calls,1)
        self.assertEqual(actions,['observe','observe'])
        self.assertEqual(fixture.forecast_status['execution_state'],'advisory')
        self.assertEqual(fixture.created_app.memory['plan_execution']['status'],'advisory')

if __name__=='__main__':unittest.main()
