"""Voltage/KWS recovery remains independent of planner permission."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import test_voltage_restore_independent as fixtures
import test_native_v1_production as h
import test_resilience_kws_link as policy_fixtures


class Recovery0626Tests(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(fixtures.IndependentVoltageRestoreTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.IndependentVoltageRestoreTests.tearDownClass.__func__)
    config = fixtures.IndependentVoltageRestoreTests.config
    controller = fixtures.IndependentVoltageRestoreTests.controller
    fixture = fixtures.IndependentVoltageRestoreTests.fixture
    sample = fixtures.IndependentVoltageRestoreTests.sample
    stop = fixtures.IndependentVoltageRestoreTests.stop
    recovery = fixtures.IndependentVoltageRestoreTests.recovery
    commands = fixtures.IndependentVoltageRestoreTests.commands

    async def test_manual_relay_on_preserves_confirmed_thermostat_restore(self):
        with h.package(self.root/'package') as (component,_):
            hass, app = self.fixture(component, previous='auto')
            app._async_listen_kws_manual_intent()
            await self.stop(component, hass, app, 255.71)
            self.assertIsNotNone(app._voltage_restore_ticket)
            listener = next(fn for name,fn in hass.listeners if name=='call_service')
            listener(SimpleNamespace(context=SimpleNamespace(id='operator'),
                data=dict(domain='switch',service='turn_on',service_data={'entity_id':'switch.energy_meter_kotel'})))
            self.assertIsNotNone(app._voltage_restore_ticket)
            await self.recovery(component, hass, app)
            self.assertEqual(self.commands(hass),['off','auto'])
            self.assertFalse(app.memory.get('owned'))

    async def test_manual_relay_off_cancels_confirmed_thermostat_restore(self):
        with h.package(self.root/'package') as (component,_):
            hass, app = self.fixture(component)
            app._async_listen_kws_manual_intent()
            await self.stop(component, hass, app, 255.71)
            listener = next(fn for name,fn in hass.listeners if name=='call_service')
            listener(SimpleNamespace(context=SimpleNamespace(id='operator'),
                data=dict(domain='switch',service='turn_off',service_data={'entity_id':'switch.energy_meter_kotel'})))
            await self.recovery(component, hass, app)
            self.assertEqual(self.commands(hass),['off'])

    async def test_observation_relay_recovery_ignores_schedule_but_requires_cleared_voltage_trip(self):
        with h.package(self.root/'package') as (component,_):
            hass, app = self.fixture(component)
            app.cfg['kws_auto_restore'] = 'enabled'
            p = app.kws_restore
            p.observe(1000,dict(grid_state='on',ready=True,kws_relay_state='on'),True)
            p.observe(1015,dict(grid_state='off',ready=False,kws_relay_state='off',
                kws_fault_state='on',kws_fault=2,kws_fault_at=1015),True)
            report = policy_fixtures.KWSRestorePolicyTests.restored()
            app.voltage_status = dict(policy_fixtures.KWSRestorePolicyTests.voltage,voltage_source='input')
            hass.rows['climate.boiler'].state = 'off'
            hass.rows['climate.boiler'].last_reported = datetime.fromtimestamp(1150,timezone.utc)
            hass.rows['number.energy_meter_kotel_reset_delay'] = h.State('number.energy_meter_kotel_reset_delay',120,at=1150)
            with patch.object(component.time,'time',return_value=1150), \
                 patch.object(app,'async_kws_status',return_value=report), \
                 patch.object(app,'outage_execution_schedule',return_value=dict(valid=True,outages=[dict(start=1140,end=1200)])):
                self.assertTrue(app._async_kws_restore_gate(report))
                await asyncio.to_thread(app._try_kws_restore)
                self.assertEqual(hass.services.async_call.call_args.args[:3],
                    ('switch','turn_on',{'entity_id':'switch.energy_meter_kotel'}))
                self.assertFalse(app._async_kws_restore_gate(report))

    async def test_kws_voltage_stop_creates_ticket_only_for_known_voltage_fault(self):
        with h.package(self.root/'package') as (component,_):
            for code in (1,2,3):
                with self.subTest(code=code):
                    hass, app = self.fixture(component)
                    self.sample(hass,1000,fault='on')
                    hass.rows['binary_sensor.energy_meter_kotel_problema'].attributes['fault_code']=code
                    with patch.object(component.time,'time',return_value=1000),patch.object(app,'_track_comfort_lock'):
                        await asyncio.to_thread(app.apply_action,'observe',False)
                    self.assertEqual(self.commands(hass),['off'])
                    self.assertEqual(app._voltage_restore_ticket is not None,code in (1,2))

    def test_witnessed_overvoltage_after_grid_returns_can_reclose_but_unknown_code_cannot(self):
        for code in (1,3):
            with self.subTest(code=code):
                p = policy_fixtures.KWSRestorePolicy()
                p.observe(1000,dict(grid_state='on',ready=True,kws_relay_state='on'),True)
                p.observe(1015,dict(grid_state='off',ready=False,kws_relay_state='off',
                    kws_fault_state='off',kws_fault=0),True)
                p.observe(1030,policy_fixtures.KWSRestorePolicyTests.restored(
                    kws_fault_state='on',kws_fault=code,kws_fault_at=1030),True)
                healthy=policy_fixtures.KWSRestorePolicyTests.restored()
                self.assertEqual(p.eligible(1150,healthy,policy_fixtures.KWSRestorePolicyTests.voltage,120),code==1)

    def test_verified_high_trip_while_grid_present_can_reclose_after_full_reset(self):
        p = policy_fixtures.KWSRestorePolicy()
        p.observe(1000,dict(grid_state='on',ready=True,kws_relay_state='on'),True)
        p.observe(1015,dict(grid_state='on',ready=False,kws_relay_state='off',
            kws_fault_state='on',kws_fault=1,kws_fault_at=1015),True)
        healthy=policy_fixtures.KWSRestorePolicyTests.restored(grid_since=900,stable_since=1030,
            kws_relay_at=1150,kws_status_at=1150,kws_fault_at=1150)
        self.assertFalse(p.eligible(1149,healthy,policy_fixtures.KWSRestorePolicyTests.voltage,120))
        self.assertTrue(p.eligible(1150,healthy,policy_fixtures.KWSRestorePolicyTests.voltage,120))

    async def test_hardware_delay_unavailable_uses_only_current_witnessed_epoch(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            app.cfg.update(kws_auto_restore='enabled',kws_reset_delay=180)
            delay_entity='number.energy_meter_kotel_reset_delay'
            hass.rows[delay_entity]=h.State(delay_entity,120,at=900)
            good=dict(grid_state='on',ready=True,kws_relay_state='on',kws_status='on',
                kws_fault_state='off',kws_fault=0)
            loss=dict(grid_state='off',ready=False,kws_relay_state='off',kws_fault_state='on',
                kws_fault=2,kws_fault_at=1015)
            self.sample(hass,1000)
            with patch.object(app.kws_readiness,'evaluate',return_value=good),patch.object(component.time,'time',return_value=1000):
                app.async_kws_status()
            hass.rows[delay_entity]=h.State(delay_entity,'unavailable',at=1015)
            self.sample(hass,1015,grid='Немає мережі')
            with patch.object(app.kws_readiness,'evaluate',return_value=loss),patch.object(component.time,'time',return_value=1015):
                app.async_kws_status()
            report=policy_fixtures.KWSRestorePolicyTests.restored(kws_relay_at=1210,kws_status_at=1210,kws_fault_at=1210)
            app.voltage_status=dict(policy_fixtures.KWSRestorePolicyTests.voltage,voltage_source='input')
            hass.rows['climate.boiler'].state='off'
            hass.rows['climate.boiler'].last_reported=datetime.fromtimestamp(1210,timezone.utc)
            with patch.object(component.time,'time',return_value=1210):
                self.assertTrue(app._async_kws_restore_gate(report))
            app._async_listen_kws_manual_intent()
            listener=next(fn for name,fn in hass.listeners if name=='call_service')
            listener(SimpleNamespace(context=SimpleNamespace(id='operator'),
                data=dict(domain='number',service='set_value',service_data={'entity_id':delay_entity,'value':300})))
            with patch.object(component.time,'time',return_value=1210):
                self.assertFalse(app._async_kws_restore_gate(report))

    def test_stale_voltage_alarm_after_last_ready_does_not_authorize_reclosure(self):
        p=policy_fixtures.KWSRestorePolicy()
        p.observe(1000,dict(grid_state='on',ready=True,kws_relay_state='on'),True)
        p.observe(1015,dict(grid_state='on',ready=False,kws_relay_state='off',
            kws_fault_state='on',kws_fault=1,kws_fault_at=950),True)
        self.assertFalse(p.claim())

    async def test_known_invalid_hardware_delay_never_uses_cache(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            app.kws_restore.outage_at=1015
            app._kws_delay_epoch=(1015,120,app._kws_delay_identity())
            entity='number.energy_meter_kotel_reset_delay'
            hass.rows[entity]=h.State(entity,501,at=1030)
            self.assertIsNone(app._async_kws_hardware_delay(1030))
            hass.rows[entity]=h.State(entity,'unavailable',at=1031)
            self.assertIsNone(app._async_kws_hardware_delay(1031))

    async def test_exact_witnessed_outage_and_independent_high_voltage_without_alarm_code(self):
        with h.package(self.root/'package') as (component,_):
            for evidence in ('all','early_only','old_relay_off','no_ticket','other_alarm','manual_off','no_prior_ready'):
                with self.subTest(evidence=evidence):
                    hass,app=self.fixture(component,previous='auto')
                    app.cfg.update(kws_auto_restore='enabled',kws_reset_delay=120)
                    delay_entity='number.energy_meter_kotel_reset_delay'
                    hass.rows[delay_entity]=h.State(delay_entity,120,at=900)
                    good=dict(grid_state='on',ready=True,kws_relay_state='on',kws_status='on',
                        kws_fault_state='off',kws_fault=0)
                    self.sample(hass,1000)
                    if evidence!='no_prior_ready':
                        with patch.object(app.kws_readiness,'evaluate',return_value=good),patch.object(component.time,'time',return_value=1000):
                            app.async_kws_status()
                    loss=dict(grid_state='off',ready=False,kws_relay_state='off',kws_fault_state='off',kws_fault=0)
                    hass.rows[delay_entity]=h.State(delay_entity,'unavailable',at=1015)
                    with patch.object(app.kws_readiness,'evaluate',return_value=loss),patch.object(component.time,'time',return_value=1015):
                        self.sample(hass,1015,grid='Відсутня мережа')
                        app.async_kws_status()
                    # Independent contact restored, then the ordinary software
                    # 255V stop precedes an actual hardware-limit excursion.
                    self.sample(hass,1033,phase=255.71)
                    hass.rows['sensor.grid'].last_changed=datetime.fromtimestamp(1030,timezone.utc)
                    with patch.object(component.time,'time',return_value=1033):
                        await asyncio.to_thread(app.apply_voltage_stop)
                    self.assertEqual(hass.rows['climate.boiler'].state,'off')
                    if evidence=='no_ticket':
                        app._revoke_voltage_restore()
                    self.sample(hass,1038,phase=255.9 if evidence=='early_only' else 264.7)
                    hass.rows['sensor.grid'].last_changed=datetime.fromtimestamp(1030,timezone.utc)
                    with patch.object(component.time,'time',return_value=1038):
                        app.async_voltage_status()
                    app._async_listen_kws_manual_intent()
                    if evidence=='manual_off':
                        listener=next(fn for name,fn in hass.listeners if name=='call_service')
                        listener(SimpleNamespace(context=SimpleNamespace(id='operator'),
                            data=dict(domain='switch',service='turn_off',service_data={'entity_id':'switch.energy_meter_kotel'})))
                    # A real relay OFF transition follows the high excursion.
                    self.sample(hass,1042,phase=264.7)
                    hass.rows["sensor.grid"].last_changed=datetime.fromtimestamp(1030,timezone.utc)
                    hass.rows['switch.energy_meter_kotel']=h.State('switch.energy_meter_kotel','off',at=1042)
                    hass.rows['switch.energy_meter_kotel'].last_changed=datetime.fromtimestamp(
                        1015 if evidence=='old_relay_off' else 1042,timezone.utc)
                    bad=policy_fixtures.KWSRestorePolicyTests.restored(grid_since=1030,stable_since=None,
                        voltage_qualified=False,kws_relay_at=1042,kws_status_at=1042,kws_fault_at=1042,
                        kws_fault_state='on' if evidence=='other_alarm' else 'off',
                        kws_fault=3 if evidence=='other_alarm' else 0)
                    with patch.object(app.kws_readiness,'evaluate',return_value=bad),patch.object(component.time,'time',return_value=1042):
                        app.async_kws_status()
                    healthy=policy_fixtures.KWSRestorePolicyTests.restored(grid_since=1030,stable_since=1080,
                        kws_relay_at=1200,kws_status_at=1200,kws_fault_at=1200)
                    hass.rows['climate.boiler'].last_reported=datetime.fromtimestamp(1200,timezone.utc)
                    app.voltage_status=dict(policy_fixtures.KWSRestorePolicyTests.voltage,voltage_source='input')
                    with patch.object(component.time,'time',return_value=1200):
                        self.assertEqual(app._async_kws_restore_gate(healthy), evidence in ('all','early_only','old_relay_off','no_ticket'))
                        if evidence=='all':
                            for altered in (dict(kws_fault='unknown'),dict(kws_link_fresh=False),
                                            dict(stable_since=1081),dict(kws_phases_v=[230,0,230])):
                                self.assertFalse(app._async_kws_restore_gate({**healthy,**altered}))
                            with patch.object(app,'async_kws_status',return_value=healthy):
                                await asyncio.to_thread(app._try_kws_restore)
                                self.assertEqual(hass.services.async_call.call_args.args[:3],
                                    ('switch','turn_on',{'entity_id':'switch.energy_meter_kotel'}))
                                self.assertFalse(app._async_kws_restore_gate(healthy))

    async def test_hardware_cache_uses_report_timestamp_not_repeated_observation_time(self):
        with h.package(self.root/'package') as (component,_):
            for report_age in (2040,3601):
                with self.subTest(report_age=report_age):
                    hass,app=self.fixture(component)
                    app.cfg['kws_auto_restore']='enabled'
                    entity='number.energy_meter_kotel_reset_delay'
                    hass.rows[entity]=h.State(entity,120,at=5000-report_age)
                    ready=dict(grid_state='on',ready=True,kws_relay_state='on',kws_status='on',
                        kws_fault_state='off',kws_fault=0)
                    self.sample(hass,5000)
                    with patch.object(app.kws_readiness,'evaluate',return_value=ready),patch.object(component.time,'time',return_value=5000):
                        app.async_kws_status()
                    hass.rows[entity]=h.State(entity,'unavailable',at=5015)
                    loss=dict(grid_state='off',ready=False,kws_relay_state='off',kws_fault_state='on',
                        kws_fault=2,kws_fault_at=5015)
                    with patch.object(app.kws_readiness,'evaluate',return_value=loss),patch.object(component.time,'time',return_value=5015):
                        app.async_kws_status()
                    self.assertEqual(app._async_kws_hardware_delay(5200),120 if report_age==2040 else None)

    def test_conflicting_non_voltage_code_cancels_even_if_binary_fault_off(self):
        p=policy_fixtures.KWSRestorePolicyTests().outage()
        p.observe(1050,policy_fixtures.KWSRestorePolicyTests.restored(kws_fault_state='off',kws_fault=3),True)
        self.assertFalse(p.eligible(1150,policy_fixtures.KWSRestorePolicyTests.restored(),
                                    policy_fixtures.KWSRestorePolicyTests.voltage,120))

    def test_verified_voltage_trip_can_follow_early_software_stop_before_relay_off(self):
        p=policy_fixtures.KWSRestorePolicy()
        p.observe(1000,dict(grid_state='on',ready=True,kws_relay_state='on'),True)
        p.observe(1005,dict(grid_state='on',ready=False,kws_relay_state='on',
            kws_fault_state='off',kws_fault=0),True)
        p.observe(1015,dict(grid_state='on',ready=False,kws_relay_state='off',
            kws_fault_state='on',kws_fault=1,kws_fault_at=1015),True)
        self.assertTrue(p.claim())

    async def test_pending_delay_write_cannot_recapture_pre_write_setting(self):
        with h.package(self.root/'package') as (component,_):
            hass,app=self.fixture(component)
            app.cfg['kws_auto_restore']='enabled'
            entity='number.energy_meter_kotel_reset_delay'
            hass.rows[entity]=h.State(entity,120,at=1000)
            app._async_listen_kws_manual_intent()
            listener=next(fn for name,fn in hass.listeners if name=='call_service')
            with patch.object(component.time,'time',return_value=1005):
                listener(SimpleNamespace(context=SimpleNamespace(id='operator'),
                    data=dict(domain='number',service='set_value',service_data={'entity_id':entity,'value':500})))
            self.assertIsNone(app._async_kws_hardware_delay(1006))
            hass.rows[entity]=h.State(entity,120,at=1007)
            self.assertIsNone(app._async_kws_hardware_delay(1007))
            hass.rows[entity]=h.State(entity,500,at=1008)
            self.assertEqual(app._async_kws_hardware_delay(1008),500)
