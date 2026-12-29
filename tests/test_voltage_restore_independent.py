"""Independent native thermostat voltage-restoration safety cases."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import test_native_v1_production as h


class IndependentVoltageRestoreTests(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(h.ProductionTests.setUpClass.__func__)
    tearDownClass = classmethod(h.ProductionTests.tearDownClass.__func__)
    config = h.ProductionTests.config
    controller = h.ProductionTests.controller
    fixture = h.ProductionTests.voltage_restore_fixture

    def sample(self, hass, stamp, *, phase=230, fault='off', grid='Наявна мережа'):
        vals = {'sensor.grid':grid, 'sensor.l1':230, 'sensor.l2':phase, 'sensor.l3':230,
                'switch.energy_meter_kotel':'on', 'sensor.energy_meter_kotel_status':'on',
                'binary_sensor.energy_meter_kotel_problema':fault}
        vals.update({'sensor.energy_meter_kotel_napruga_'+p:230 for p in 'abc'})
        for k,v in vals.items():
            hass.rows[k] = h.State(k,v,at=stamp)
        for k in ('sensor.room','sensor.return','climate.boiler'):
            hass.rows[k].last_reported = datetime.fromtimestamp(stamp,timezone.utc)

    async def stop(self, component, hass, app, voltage=255):
        self.sample(hass,1000,phase=voltage)
        with patch.object(component.time,'time',return_value=1000):
            await asyncio.to_thread(app.apply_voltage_stop)
        self.assertEqual(hass.rows['climate.boiler'].state,'off')

    async def recovery(self, component, hass, app):
        for t in (1001,1031,1061,1091,1121,1150,1151,1181):
            self.sample(hass,t)
            with patch.object(component.time,'time',return_value=t):
                report=app.async_kws_status()
                await asyncio.to_thread(app._try_voltage_restore)
            if t<1151:
                self.assertFalse(report['ready'])
                self.assertEqual(hass.rows['climate.boiler'].state,'off')
        self.assertTrue(report['ready'])

    def commands(self,hass):
        return [c.args[2]['hvac_mode'] for c in hass.services.async_call.call_args_list
                if c.args[:2]==('climate','set_hvac_mode')]

    async def test_real_kws_delay_high_trip_exact_auto_restore(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component,previous='auto')
            await self.stop(component,hass,app)
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off','auto'])
            self.assertEqual(hass.rows['climate.boiler'].attributes['temperature'],24)
            self.assertFalse(app.memory.get('owned'))

    async def test_kws_hard_fault_even_when_optional_early_disabled(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            app.cfg['voltage_thermostat_protection']='disabled'
            self.sample(hass,1000,phase=196,fault='on')
            with patch.object(component.time,'time',return_value=1000),patch.object(app,'_track_comfort_lock'):
                self.assertTrue(app.async_kws_status()['hard_stop'])
                await asyncio.to_thread(app.apply_action,'observe',False)
            self.assertEqual(self.commands(hass),['off'])

    async def test_failed_stop_cannot_restore_later_manual_echo(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            self.sample(hass,1000,phase=196)
            hass.services.async_call.side_effect=RuntimeError('service rejected')
            with patch.object(component.time,'time',return_value=1000),self.assertRaises(RuntimeError):
                await asyncio.to_thread(app.apply_voltage_stop)
            hass.services.async_call.side_effect=hass.service
            hass.rows['climate.boiler'].replace('off',context='manual-user')
            app.command_echo_changed()
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])
            self.assertTrue(app.command_ledger_status['fenced'])

    async def test_no_restore_if_manual_setpoint_changed(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            await self.stop(component,hass,app,196)
            hass.rows['climate.boiler'].attributes['temperature']=25
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_not_opted_in_when_stopped_no_retroactive_restore(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component,enabled=False)
            await self.stop(component,hass,app,196)
            app.cfg['voltage_thermostat_restore']='enabled'
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_restart_does_not_replay_old_stop(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            await self.stop(component,hass,app,196)
            new_hass,new_app=self.fixture(component)
            new_app.memory=deepcopy(app.memory)
            new_hass.rows['climate.boiler'].state='off'
            await self.recovery(component,new_hass,new_app)
            self.assertEqual(self.commands(new_hass),[])

    async def test_active_planner_does_not_replay_old_heat(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            hass.rows['input_boolean.armed'].state='on'
            hass.rows['input_select.mode'].state='Автоматичне керування'
            await self.stop(component,hass,app,196)
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_hot_return_blocks_restore(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            await self.stop(component,hass,app,196)
            hass.rows['sensor.return'].state='55'
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_pending_stop_echo_after_kws_manual_action_never_restores(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            app._async_listen_kws_manual_intent()
            listener=next(fn for name,fn in hass.listeners if name=='call_service')
            async def delayed(domain,service,data,**kwargs):
                listener(SimpleNamespace(context=SimpleNamespace(id='operator'),data=dict(domain='switch',service='turn_off',service_data={'entity_id':'switch.energy_meter_kotel'})))
                await hass.service(domain,service,data,**kwargs)
            hass.services.async_call.side_effect=delayed
            await self.stop(component,hass,app,196)
            hass.services.async_call.side_effect=hass.service
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_unknown_controller_mode_cannot_authorize_restoration(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            hass.rows['input_select.mode'].state='unavailable'
            await self.stop(component,hass,app,196)
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_unrelated_kws_fault_during_voltage_hold_cancels_resume(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            await self.stop(component,hass,app,196)
            self.sample(hass,1001,phase=196,fault='on')
            hass.rows['binary_sensor.energy_meter_kotel_problema'].attributes['fault_code']=3
            with patch.object(component.time,'time',return_value=1001):
                self.assertTrue(app.async_kws_status()['hard_stop'])
                await asyncio.to_thread(app._try_voltage_restore)
            await self.recovery(component,hass,app)
            self.assertEqual(self.commands(hass),['off'])
