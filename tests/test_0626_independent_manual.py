"""Independent native manual upper-temperature contract; actual HA service gateway mocked only at I/O."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import test_native_v1_production as h
import test_0626_independent_recovery as r


class ManualAcceptance(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(h.ProductionTests.setUpClass.__func__)
    tearDownClass = classmethod(h.ProductionTests.tearDownClass.__func__)
    config = h.ProductionTests.config
    controller = h.ProductionTests.controller
    fixture = h.ProductionTests.voltage_restore_fixture
    sample = r.RecoveryAcceptance.sample
    observe = r.RecoveryAcceptance.observe
    commands = r.RecoveryAcceptance.commands

    async def configured(self, component):
        hass,app=self.fixture(component,previous='off')
        app.cfg.update(upper='input_number.upper', strategy='input_select.strategy',
                       start='input_datetime.start',end='input_datetime.end')
        app.args.update(upper='input_number.upper',strategy='input_select.strategy',
                        start='input_datetime.start',end='input_datetime.end')
        app.climate_tz=timezone.utc
        for key,value in (('input_number.upper',22.2),('input_select.strategy','Тільки в дозволені години'),
                          ('input_datetime.start','23:00:00'),('input_datetime.end','07:00:00')):
            hass.rows[key]=h.State(key,value)
        hass.rows['climate.boiler'].attributes.update(min_temp=5,max_temp=35,target_temp_step=.5)
        hass.rows['input_boolean.armed'].state='on'
        hass.rows['input_select.mode'].state='Автоматичне керування'
        app.memory.update(last_command='off',command_at=1150,owned=False)
        app._remember_manual_snapshot()
        # Independent temperature reports and all actual phase measurements stay fresh.
        for t in (1000,1030,1060,1090,1120,1150):
            report=await self.observe(component,hass,app,t)
        self.assertTrue(report['ready'])
        app.model['validated']=False
        app.decision_context={'forecast':{'heat_segments':[]},'coast_overheat':True}
        # Fake thermostat echoes both real gateway calls, including attributes.
        async def echo(domain,service,data,**kwargs):
            if domain=='climate' and service=='set_temperature':
                row=hass.rows[data['entity_id']]
                row.attributes['temperature']=data['temperature']
                row.context=kwargs.get('context',row.context)
                import time
                row.last_updated=row.last_reported=datetime.fromtimestamp(time.time(),timezone.utc)
            else:
                await hass.service(domain,service,data,**kwargs)
        hass.services.async_call.side_effect=echo
        app.run_in=lambda *a,**k:None
        return hass,app

    async def mode(self, component, hass, app, stamp, new):
        row=hass.rows['input_select.mode']
        old=row.as_dict()
        row.state=new
        row.context=SimpleNamespace(id='user-selection')
        row.last_updated=row.last_reported=datetime.fromtimestamp(stamp,timezone.utc)
        with patch.object(component.time,'time',return_value=stamp):
            await asyncio.to_thread(app.manual_intent_changed,'input_select.mode','all',old,row.as_dict(),{})

    async def evaluate(self, component, hass, app, stamp, **sample):
        await self.observe(component,hass,app,stamp,**sample)
        # A fresh, independently measured KWS power snapshot supplied by the native tick.
        # Not nominal power: modelled fixture readings are each fresh and aggregate exactly.
        watts=6000. if self.heating(hass) else 0.
        for p in 'abc':
            key='sensor.energy_meter_kotel_potuzhnist_'+p
            hass.rows[key]=h.State(key,watts/3000.,{'unit_of_measurement':'kW'},at=stamp)
        app.power_observation=dict(at=stamp,watts=watts,quality='measured',policy='kws',
            source_quality={'sensor.energy_meter_kotel_potuzhnist_'+p:
                dict(quality='measured',value_reported_at=stamp) for p in 'abc'})
        with patch.object(component.time,'time',return_value=stamp),patch.object(app,'outage_execution_schedule',
                return_value={'valid':True,'outages':[{'start':1100,'end':5000}]}),patch.object(app,'decision_event'):
            await asyncio.to_thread(app.apply_action,'off',False) # The advisory/old plan says OFF.

    def heating(self,hass):
        row=hass.rows['climate.boiler']
        return row.state=='heat' and row.attributes['temperature']>row.attributes['current_temperature']

    async def test_manual_selected_heats_even_with_no_validated_model_no_plan_and_short_off_dwell(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            self.assertTrue(any(call[2]=='HEAT' for call in app.command_ledger.calls if call[0]=='PREPARED'))

    async def test_upper_completion_latches_until_reselected_and_does_not_inherit_min_on(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            hass.rows['sensor.room'].state='22.2'
            await self.evaluate(component,hass,app,1167)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            hass.rows['sensor.room'].state='21.7'
            await self.evaluate(component,hass,app,1182)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            await self.mode(component,hass,app,1183,'Спостереження')
            await self.mode(component,hass,app,1184,'Ручний нагрів')
            await self.evaluate(component,hass,app,1185)
            self.assertTrue(self.heating(hass))

    async def test_unsafe_voltage_cannot_be_bypassed_by_selected_manual_mode(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152,inlet=265.23)
            self.assertFalse(self.heating(hass))

    async def test_grid_return_resumes_uncompleted_explicit_mode_only_after_ready(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            await self.evaluate(component,hass,app,1167,grid='Відсутня мережа',relay='off',status='off',kws=0.,inlet=0.)
            self.assertFalse(self.heating(hass))
            for t in (1200,1230,1260,1290,1320):
                await self.evaluate(component,hass,app,t)
                self.assertFalse(self.heating(hass))
            await self.evaluate(component,hass,app,1350)
            self.assertTrue(self.heating(hass))

    async def test_upper_stop_is_not_reported_complete_without_off_echo(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            echo=hass.services.async_call.side_effect
            async def lost_off(domain,service,data,**kwargs):
                if domain=='climate' and service=='set_hvac_mode' and data.get('hvac_mode')=='off':
                    return  # HA service returned; equipment did not echo and is still HEAT.
                await echo(domain,service,data,**kwargs)
            hass.services.async_call.side_effect=lost_off
            hass.rows['sensor.room'].state='22.2'
            await self.evaluate(component,hass,app,1167)
            self.assertTrue(self.heating(hass))
            self.assertNotEqual(hass.rows['sensor.heating_controller'].attributes.get('manual_upper_status'),'complete')

    async def test_exit_to_observation_withdraws_manual_demand(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            await self.mode(component,hass,app,1160,'Спостереження')
            self.sample(hass,1161)
            with patch.object(component.time,'time',return_value=1161),patch.object(app,'outage_execution_schedule',
                    return_value={'valid':False,'outages':[]}),patch.object(app,'decision_event'):
                await asyncio.to_thread(app.apply_action,'observe',False)
            self.assertFalse(self.heating(hass))
            count=len(self.commands(hass,'climate'))
            self.sample(hass,1175)
            with patch.object(component.time,'time',return_value=1175),patch.object(app,'outage_execution_schedule',
                    return_value={'valid':False,'outages':[]}),patch.object(app,'decision_event'):
                await asyncio.to_thread(app.apply_action,'observe',False)
            self.assertFalse(self.heating(hass))
            self.assertEqual(len(self.commands(hass,'climate')),count)

    async def test_explicit_thermostat_off_cancels_selected_manual_run(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            app._async_listen_kws_manual_intent()
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            listener=next(fn for name,fn in hass.listeners if name=='call_service')
            listener(SimpleNamespace(context=SimpleNamespace(id='operator'),data=dict(domain='climate',
                service='set_hvac_mode',service_data={'entity_id':'climate.boiler','hvac_mode':'off'})))
            hass.rows['climate.boiler'].replace('off',context='operator')
            count=len(self.commands(hass,'climate'))
            await self.evaluate(component,hass,app,1167)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            self.assertEqual(len(self.commands(hass,'climate')),count)

    async def test_duplicate_old_selection_does_not_rearm_completed_manual_run(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=await self.configured(component)
            old=hass.rows['input_select.mode'].as_dict()
            await self.mode(component,hass,app,1151,'Ручний нагрів')
            selected=hass.rows['input_select.mode'].as_dict()
            await self.evaluate(component,hass,app,1152)
            self.assertTrue(self.heating(hass))
            hass.rows['sensor.room'].state='22.2'
            await self.evaluate(component,hass,app,1167)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            hass.rows['sensor.room'].state='21.7'
            with patch.object(component.time,'time',return_value=1182):
                await asyncio.to_thread(app.manual_intent_changed,'input_select.mode','all',old,selected,{})
            await self.evaluate(component,hass,app,1183)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
