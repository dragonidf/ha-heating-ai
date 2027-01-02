"""Independent fake-native integration cases against the production service gateway."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import test_native_v1_production as h


class RecoveryAcceptance(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(h.ProductionTests.setUpClass.__func__)
    tearDownClass = classmethod(h.ProductionTests.tearDownClass.__func__)
    config = h.ProductionTests.config
    controller = h.ProductionTests.controller
    fixture = h.ProductionTests.voltage_restore_fixture

    def sample(self, hass, stamp, *, grid='Наявна мережа', relay='on',
               status='on', fault='off', code=0, inlet=230., kws=230., delay=120):
        vals = {'sensor.grid':grid, 'sensor.l1':230., 'sensor.l2':230., 'sensor.l3':inlet,
                'switch.energy_meter_kotel':relay, 'sensor.energy_meter_kotel_status':status,
                'binary_sensor.energy_meter_kotel_problema':fault,
                'number.energy_meter_kotel_reset_delay':delay}
        vals.update({'sensor.energy_meter_kotel_napruga_'+p: (kws if p=='c' else 230.)
                     for p in 'abc'})
        for key,value in vals.items():
            old=hass.rows.get(key)
            row=h.State(key,value,at=stamp)
            row.last_changed=(getattr(old,'last_changed',old.last_updated)
                              if old is not None and old.state==str(value) else row.last_updated)
            hass.rows[key]=row
        hass.rows['binary_sensor.energy_meter_kotel_problema'].attributes['fault_code']=code
        for key in ('sensor.room','sensor.return','climate.boiler'):
            hass.rows[key].last_reported=datetime.fromtimestamp(stamp,timezone.utc)

    def relay_intent(self, hass, action):
        listener=next(fn for name,fn in hass.listeners if name=='call_service')
        listener(SimpleNamespace(context=SimpleNamespace(id='operator'),data=dict(domain='switch',
            service=action, service_data={'entity_id':'switch.energy_meter_kotel'})))

    async def observe(self, component, hass, app, stamp, **sample):
        self.sample(hass,stamp,**sample)
        with patch.object(component.time,'time',return_value=stamp):
            return app.async_kws_status()

    async def stop(self, component, hass, app, stamp=1000):
        self.sample(hass,stamp,inlet=255.71)
        with patch.object(component.time,'time',return_value=stamp):
            await asyncio.to_thread(app.apply_voltage_stop)
        self.assertEqual(hass.rows['climate.boiler'].state,'off')

    def commands(self,hass,domain):
        return [(c.args[1],c.args[2]) for c in hass.services.async_call.call_args_list if c.args[0]==domain]

    async def test_manual_relay_on_does_not_revoke_thermostat_recovery(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component,previous='heat')
            app._async_listen_kws_manual_intent()
            await self.stop(component,hass,app)
            for t in (1001,1031,1061):
                await self.observe(component,hass,app,t,relay='off',status='standby')
                with patch.object(component.time,'time',return_value=t):
                    await asyncio.to_thread(app._try_voltage_restore)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            self.relay_intent(hass,'turn_on')
            for t in (1091,1121,1151,1181,1211,1241,1271):
                report=await self.observe(component,hass,app,t)
                with patch.object(component.time,'time',return_value=t):
                    await asyncio.to_thread(app._try_voltage_restore)
            self.assertTrue(report['ready'])
            self.assertEqual(hass.rows['climate.boiler'].state,'heat')
            self.assertEqual(hass.rows['climate.boiler'].attributes['temperature'],24)
            self.assertEqual([d['hvac_mode'] for _,d in self.commands(hass,'climate')],['off','heat'])

    async def test_manual_relay_off_is_still_a_veto(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component,previous='auto')
            app._async_listen_kws_manual_intent()
            await self.stop(component,hass,app)
            self.relay_intent(hass,'turn_off')
            for t in (1001,1031,1061,1091,1121,1151,1181):
                report=await self.observe(component,hass,app,t)
                with patch.object(component.time,'time',return_value=t):
                    await asyncio.to_thread(app._try_voltage_restore)
            self.assertTrue(report['ready'])
            self.assertEqual([d['hvac_mode'] for _,d in self.commands(hass,'climate')],['off'])

    async def witnessed_undervoltage(self, component, hass, app):
        app.cfg['kws_auto_restore']='enabled'
        for t in (1000,1030,1060,1090,1120,1150):
            report=await self.observe(component,hass,app,t)
        self.assertTrue(report['ready'])
        report=await self.observe(component,hass,app,1180,grid='Відсутня мережа',
                     relay='off',status='off',fault='on',code=2,inlet=0.,kws=0.)
        self.assertFalse(report['ready'])
        hass.rows['climate.boiler'].state='off'
        for t in (1240,1270,1300,1330,1360,1390):
            report=await self.observe(component,hass,app,t,relay='off',status='standby')
        return report

    async def test_opted_in_observer_recovers_confirmed_kws_trip_despite_schedule(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            report=await self.witnessed_undervoltage(component,hass,app)
            self.assertEqual(hass.rows['input_boolean.armed'].state,'off')
            self.assertEqual(hass.rows['input_select.mode'].state,'Спостереження')
            self.assertEqual(report['kws_relay_state'],'off')
            self.assertTrue(report['voltage_qualified'])
            self.assertTrue(app.kws_restore.eligible(1390,report,app.voltage_status,120))
            schedule={'valid':True,'outages':[{'start':1300,'end':1600}]}
            with patch.object(component.time,'time',return_value=1390),patch.object(app,'outage_execution_schedule',return_value=schedule):
                await asyncio.to_thread(app._try_kws_restore)
                await asyncio.to_thread(app._try_kws_restore)
            self.assertEqual(self.commands(hass,'switch'),[('turn_on',{'entity_id':'switch.energy_meter_kotel'})])
            self.assertEqual(self.commands(hass,'climate'),[])

    async def test_ordinary_blackout_no_alarm_recovers_once_after_late_stability(self):
        # Distinguish a confirmed mains contact with unsafe voltage from an
        # unknown phase and actual unknown contact. Known contact survives
        # delayed phase recovery; real contact ambiguity expires normally.
        with h.package(self.root/'package') as (component,_):
            for bad_voltage, contact, grid_state, expected in (
                    (186.6,'Наявна мережа','on',1),
                    (0.,'Наявна мережа','unknown',1),
                    (0.,'unknown','unknown',0)):
                with self.subTest(bad_voltage=bad_voltage, contact=contact):
                    hass,app=self.fixture(component)
                    app.cfg['kws_auto_restore']='enabled'
                    for t in (1000,1030,1060,1090,1120,1150):
                        report=await self.observe(component,hass,app,t)
                    self.assertTrue(report['ready'])
                    await self.observe(component,hass,app,1180,grid='Відсутня мережа',
                        relay='unavailable',status='unavailable',fault='unavailable',
                        code='unknown',inlet=0.,kws='unavailable',delay='unavailable')
                    self.assertTrue(app.kws_restore.witnessed_blackout)
                    hass.rows['climate.boiler'].state='off'
                    for t in (1240,1270,1300,1600,1900,2200):
                        report=await self.observe(component,hass,app,t,grid=contact,relay='off',status='standby',
                            inlet=bad_voltage,kws=bad_voltage,delay=120)
                        self.assertEqual(report['grid_state'],grid_state)
                        self.assertEqual(report['grid_contact_on'],contact != 'unknown')
                        self.assertFalse(report['voltage_qualified'])
                        with patch.object(component.time,'time',return_value=t):
                            await asyncio.to_thread(app._try_kws_restore)
                    self.assertEqual(self.commands(hass,'switch'),[])
                    self.assertEqual(app.kws_restore.witnessed_blackout,bool(expected))
                    self.assertIsNone(app._voltage_restore_ticket)
                    for t in (2230,2260,2290,2320,2350,2380,2410):
                        await self.observe(component,hass,app,t,relay='off',status='standby',delay=120)
                        with patch.object(component.time,'time',return_value=t):
                            await asyncio.to_thread(app._try_kws_restore)
                            await asyncio.to_thread(app._try_kws_restore)
                        if t<2350:
                            self.assertEqual(self.commands(hass,'switch'),[])
                    self.assertEqual(self.commands(hass,'switch'),
                        [('turn_on',{'entity_id':'switch.energy_meter_kotel'})]*expected)
                    self.assertEqual(self.commands(hass,'climate'),[])

    async def test_unknown_hardware_fault_must_not_be_cleared_by_restore(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            await self.witnessed_undervoltage(component,hass,app)
            for t in (1420,1450):
                await self.observe(component,hass,app,t,relay='off',status='standby',fault='unknown',code='unknown')
                with patch.object(component.time,'time',return_value=t),patch.object(app,'outage_execution_schedule',return_value={'valid':False}):
                    await asyncio.to_thread(app._try_kws_restore)
            self.assertEqual(self.commands(hass,'switch'),[])
            self.assertEqual(self.commands(hass,'climate'),[])

    async def test_manual_blackout_pre_stop_reclose_then_restore_exact_mode(self):
        for previous in ("heat", "auto"):
            with self.subTest(previous=previous):
                with h.package(self.root/'package') as (component,_):
                    hass,app=self.fixture(component,previous=previous)
                    app.cfg['kws_auto_restore']='enabled'
                    for t in (1000,1030,1060,1090,1120,1150):
                        report=await self.observe(component,hass,app,t)
                    self.assertTrue(report['ready'])
                    await self.observe(component,hass,app,1180,grid='Відсутня мережа',
                        relay='unavailable',status='unavailable',fault='unavailable',code='unknown',
                        inlet=0.,kws='unavailable',delay='unavailable')
                    self.assertIsNone(app._voltage_restore_ticket)
                    for t in (2180,2210,2240,2270,2300,2330):
                        await self.observe(component,hass,app,t,relay='off',status='standby',delay='unavailable')
                        with patch.object(component.time,'time',return_value=t):
                            await asyncio.to_thread(app._try_kws_restore)
                        self.assertEqual(self.commands(hass,'switch'),[])
                    self.assertEqual(hass.rows['climate.boiler'].state,'off')
                    self.assertEqual([d['hvac_mode'] for _,d in self.commands(hass,'climate')],['off'])
                    self.assertIsNotNone(app._voltage_restore_ticket)
                    await self.observe(component,hass,app,2345,relay='off',status='standby',delay='unavailable')
                    with patch.object(component.time,'time',return_value=2345):
                        await asyncio.to_thread(app._try_kws_restore)
                    self.assertEqual(self.commands(hass,'switch'),[('turn_on',{'entity_id':'switch.energy_meter_kotel'})])
                    for t in (2360,2390,2420,2450,2480):
                        report=await self.observe(component,hass,app,t,delay='unavailable')
                        with patch.object(component.time,'time',return_value=t):
                            await asyncio.to_thread(app._try_voltage_restore)
                        if t<2480:self.assertEqual(hass.rows['climate.boiler'].state,'off')
                    self.assertTrue(report['ready'])
                    self.assertEqual(hass.rows['climate.boiler'].state,previous)
                    self.assertEqual(hass.rows['climate.boiler'].attributes['temperature'],24)
                    self.assertEqual([d['hvac_mode'] for _,d in self.commands(hass,'climate')],['off',previous])
                    self.assertIsNone(app._voltage_restore_ticket)

    async def manual_blackout_waiting(self, component, hass, app):
        app.cfg['kws_auto_restore']='enabled'
        for t in (1000,1030,1060,1090,1120,1150):
            report=await self.observe(component,hass,app,t)
        self.assertTrue(report['ready'])
        await self.observe(component,hass,app,1180,grid='Відсутня мережа',
            relay='unavailable',status='unavailable',fault='unavailable',code='unknown',
            inlet=0.,kws='unavailable',delay='unavailable')
        for t in (2180,2210,2240,2270,2300,2330):
            await self.observe(component,hass,app,t,relay='off',status='standby',delay='unavailable')

    async def test_blackout_pre_stop_requires_live_opt_in_and_manual_intent(self):
        for case in ('disabled','protection_disabled','stale','other_fault','unknown_fault',
                     'manual_relay_off','manual_thermostat_off_pending','already_off'):
            with self.subTest(case=case):
                with h.package(self.root/'package') as (component,_):
                    hass,app=self.fixture(component)
                    await self.manual_blackout_waiting(component,hass,app)
                    app._async_listen_kws_manual_intent()
                    listener=next(fn for name,fn in hass.listeners if name=='call_service')
                    with patch.object(component.time,'time',return_value=2330):
                        if case=='disabled':
                            app.cfg['voltage_thermostat_restore']='disabled'
                        elif case=='protection_disabled':
                            app.cfg['voltage_thermostat_protection']='disabled'
                        elif case=='stale':
                            hass.rows['climate.boiler'].last_reported=datetime.fromtimestamp(2100,timezone.utc)
                        elif case in ('other_fault','unknown_fault'):
                            state=hass.rows['binary_sensor.energy_meter_kotel_problema']
                            state.state='on' if case=='other_fault' else 'unknown'
                            state.attributes['fault_code']=3 if case=='other_fault' else 'unknown'
                        elif case=='manual_relay_off':
                            self.relay_intent(hass,'turn_off')
                        elif case in ('manual_thermostat_off_pending','already_off'):
                            listener(SimpleNamespace(context=SimpleNamespace(id='operator'),data=dict(
                                domain='climate',service='set_hvac_mode',service_data={
                                    'entity_id':'climate.boiler','hvac_mode':'off'})))
                            if case=='already_off':
                                hass.rows['climate.boiler'].state='off'
                        await asyncio.to_thread(app._try_kws_restore)
                    self.assertEqual(self.commands(hass,'climate'),[])
                    self.assertEqual(self.commands(hass,'switch'),
                        [('turn_on',{'entity_id':'switch.energy_meter_kotel'})] if case=='already_off' else [])
                    self.assertIsNone(app._voltage_restore_ticket)

    async def test_blackout_wrong_stop_echo_or_settings_change_never_replays_mode(self):
        for case in ('wrong_echo','settings_changed'):
            with self.subTest(case=case):
                with h.package(self.root/'package') as (component,_):
                    hass,app=self.fixture(component)
                    await self.manual_blackout_waiting(component,hass,app)
                    if case=='wrong_echo':
                        async def wrong_echo(domain,service,data,**kwargs):
                            await hass.service(domain,service,data,**kwargs)
                            if domain=='climate':
                                hass.rows['climate.boiler'].context=SimpleNamespace(id='other')
                        hass.services.async_call.side_effect=wrong_echo
                    with patch.object(component.time,'time',return_value=2330):
                        await asyncio.to_thread(app._try_kws_restore)
                    self.assertEqual([d['hvac_mode'] for _,d in self.commands(hass,'climate')],['off'])
                    self.assertEqual(app._voltage_restore_ticket is not None,case=='settings_changed')
                    hass.services.async_call.side_effect=hass.service
                    if case=='settings_changed':
                        app.memory['system_settings_revision']=app.memory.get('system_settings_revision',0)+1
                    await self.observe(component,hass,app,2345,relay='off',status='standby',delay='unavailable')
                    with patch.object(component.time,'time',return_value=2345):
                        await asyncio.to_thread(app._try_kws_restore)
                    for t in (2360,2390,2420,2450,2480):
                        await self.observe(component,hass,app,t,delay='unavailable')
                        with patch.object(component.time,'time',return_value=t):
                            await asyncio.to_thread(app._try_voltage_restore)
                    self.assertEqual(hass.rows['climate.boiler'].state,'off')
                    self.assertEqual([d['hvac_mode'] for _,d in self.commands(hass,'climate')],['off'])
                    self.assertIsNone(app._voltage_restore_ticket)

    async def test_incident_replay_blackout_no_alarm_code_high_voltage_and_cached_delay(self):
        """Independent scaled timeline of the 30 December fault, no hardware code invention."""
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component,previous='heat')
            app.cfg['kws_auto_restore']='enabled'
            for t in (1000,1030,1060,1090,1120,1150):
                report=await self.observe(component,hass,app,t)
            self.assertTrue(report['ready'])
            await self.observe(component,hass,app,1180,grid='Відсутня мережа',relay='unavailable',
                  status='unavailable',fault='unavailable',code='unknown',inlet=0.,kws='unavailable',delay='unavailable')
            await self.observe(component,hass,app,2180,relay='unavailable',status='unavailable',
                  fault='unavailable',code='unknown',inlet=254.16,kws='unavailable',delay='unavailable')
            self.sample(hass,2181,relay='unavailable',status='unavailable',fault='unavailable',
                  code='unknown',inlet=255.71,kws='unavailable',delay='unavailable')
            with patch.object(component.time,'time',return_value=2181):
                await asyncio.to_thread(app.apply_voltage_stop)
            self.assertEqual(hass.rows['climate.boiler'].state,'off')
            await self.observe(component,hass,app,2194,relay='unavailable',status='unavailable',
                  fault='unavailable',code='unknown',inlet=265.23,kws='unavailable',delay='unavailable')
            await self.observe(component,hass,app,2199,relay='off',status='standby',
                  fault='off',code=0,inlet=263.3,kws=0.,delay='unavailable')
            # No positive relay command while phase C absent/high and before delay expires.
            for t in (2229,2259,2289,2319,2349,2379):
                await self.observe(component,hass,app,t,relay='off',status='standby',inlet=254.,kws=0.,delay='unavailable')
                with patch.object(component.time,'time',return_value=t),patch.object(app,'outage_execution_schedule',return_value={'valid':False}):
                    await asyncio.to_thread(app._try_kws_restore)
            self.assertEqual(self.commands(hass,'switch'),[])
            for t in (2400,2430,2460,2490,2520,2550):
                report=await self.observe(component,hass,app,t,relay='off',status='standby',delay='unavailable')
                with patch.object(component.time,'time',return_value=t),patch.object(app,'outage_execution_schedule',return_value={'valid':True,'outages':[{'start':2300,'end':2800}]}):
                    await asyncio.to_thread(app._try_kws_restore)
                if t<2550:self.assertEqual(self.commands(hass,'switch'),[])
            self.assertEqual(self.commands(hass,'switch'),[('turn_on',{'entity_id':'switch.energy_meter_kotel'})])
            # Physical relay confirmation precedes thermostat recovery and its hardware reset.
            for t in (2565,2595,2625,2655,2685):
                report=await self.observe(component,hass,app,t,delay='unavailable')
                with patch.object(component.time,'time',return_value=t):
                    await asyncio.to_thread(app._try_voltage_restore)
                if t<2685:self.assertEqual(hass.rows['climate.boiler'].state,'off')
            self.assertTrue(report['ready'])
            self.assertEqual(hass.rows['climate.boiler'].state,'heat')
