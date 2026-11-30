"""Regression tests for bounded input qualification and online archive backup."""
import asyncio
import gzip
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch, Mock
from datetime import datetime, timezone

from heating_recovery import DecisionJournal
from heating_learning_windows import row_reasons, solar_weather_evidence

ROOT=Path(__file__).resolve().parents[1]


def load_climate():
    # Match the legacy unit-test I/O boundary, without starting HA/AppDaemon.
    modules={n:types.ModuleType(n) for n in ('appdaemon','appdaemon.plugins',
             'appdaemon.plugins.hass','appdaemon.plugins.hass.hassapi')}
    modules['appdaemon.plugins.hass.hassapi'].Hass=type('Hass',(),{})
    with patch.dict(sys.modules, modules):
        from heating_climate import HeatingClimate
    return HeatingClimate


class ArchiveBackup(unittest.TestCase):
    def test_pause_preserves_enumerated_files_and_resumes_maintenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);stage=root/'cache';stage.mkdir();gate=threading.Event()
            journal=DecisionJournal(root, max_bytes=20000, backup_pause=gate, staging_directory=stage)
            journal.directory.mkdir();now=time.time()
            expired=journal.directory/'old.json.gz';expired.write_bytes(b'old');os.utime(expired,(now-20*86400,)*2)
            day=datetime.fromtimestamp(now-86400,timezone.utc).strftime('%Y-%m-%d')
            closed=journal.directory/(day+'.jsonl');raw=b'{"payload":"stable evidence"}\n'*500
            closed.write_bytes(raw);os.utime(closed,(now-86400,)*2)
            files=tuple(journal.directory.iterdir());gate.set()
            result=journal.append({'reason':'during backup'},snapshot={'a':1},stamp=now)
            self.assertFalse(result.get('storage_degraded',False));self.assertTrue(journal.health()['backup_paused'])
            self.assertTrue(all(p.exists() for p in files));self.assertEqual(closed.read_bytes(),raw)
            self.assertEqual(journal.read_snapshot(result['snapshot_id']),{'a':1})
            self.assertFalse(list(journal.directory.glob('*.tmp')))
            self.assertFalse(list(stage.iterdir()))
            gate.clear();journal.append({'reason':'after backup'},stamp=now+1)
            self.assertFalse(expired.exists());self.assertFalse(closed.exists())
            self.assertEqual(gzip.decompress(closed.with_suffix('.jsonl.gz').read_bytes()),raw)

    def test_snapshot_uses_excluded_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);stage=root/'cache';stage.mkdir();gate=threading.Event();gate.set()
            journal=DecisionJournal(root,backup_pause=gate,staging_directory=stage)
            writes=[];original=Path.write_bytes
            def capture(path,raw):
                writes.append(path);return original(path,raw)
            with patch.object(Path,'write_bytes',capture):
                digest=journal.snapshot({'hello':'world'},time.time())
            self.assertTrue(writes);self.assertTrue(all(path.parent==stage for path in writes))
            self.assertEqual(journal.read_snapshot(digest),{'hello':'world'})

    def test_stage_and_promotion_denied_while_paused(self):
        with tempfile.TemporaryDirectory() as directory:
            gate=threading.Event();journal=DecisionJournal(directory,backup_pause=gate);gate.set()
            with self.assertRaisesRegex(ValueError,'backup'):
                journal.stage_snapshot_pack([])
            with self.assertRaisesRegex(ValueError,'backup'):
                journal.promote_snapshot_pack('invalid',allow_remove=True)
            self.assertEqual(journal.compact_cold_snapshot_batch(time.time(),allow_remove=True)['status'],'backup_paused')

    def test_normal_retention_still_works(self):
        with tempfile.TemporaryDirectory() as directory:
            journal=DecisionJournal(directory,max_bytes=20000)
            journal.directory.mkdir();now=time.time();path=journal.directory/'old.json.gz';path.write_bytes(b'x');os.utime(path,(now-20*86400,)*2)
            journal.append({'event':'normal'},stamp=now);self.assertFalse(path.exists())


class TemperatureLearning(unittest.TestCase):
    def test_physical_outside_90_min_but_not_weather_or_stale_sensor(self):
        cls=load_climate();ctrl=types.SimpleNamespace(cfg={'outside':'sensor.outside','weather':'weather.home'},
              temperature_quality={'primary_status':'normal'},fresh=Mock(return_value=True))
        self.assertEqual(cls.learning_input_reasons(ctrl,20.,'Вітальня',True,-2.,'outside',False),())
        ctrl.fresh.assert_called_once_with('sensor.outside',5400)
        ctrl.fresh.reset_mock()
        self.assertIn('outside_stale',cls.learning_input_reasons(ctrl,20.,'Вітальня',True,-2.,'weather',False))
        ctrl.fresh.assert_not_called();ctrl.fresh.return_value=False
        self.assertIn('outside_stale',cls.learning_input_reasons(ctrl,20.,'Вітальня',True,-2.,'outside',False))

    def test_never_relax_missing_or_stale_room_return(self):
        cls=load_climate();ctrl=types.SimpleNamespace(cfg={'outside':'sensor.outside'},
              temperature_quality={'primary_status':'warning'},fresh=Mock(return_value=True))
        reasons=cls.learning_input_reasons(ctrl,20.,'Вітальня',False,None,'outside',False)
        self.assertEqual(set(reasons),{'room_unqualified','return_unqualified','outside_unavailable'})
        self.assertIn('room_unqualified',cls.learning_input_reasons(ctrl,20.,'Термостат · резерв',True,0.,'outside',True))


class BackupHooks(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_pre_backup_releases_shared_gate(self):
        name = 'cancel_backup_fixture'
        package = types.ModuleType(name)
        package.__path__ = [str(ROOT / 'custom_components/heating_ai_legacy')]
        with patch.dict(sys.modules, {name: package}):
            module = __import__(name + '.backup', fromlist=['backup'])
            barrier_entered = asyncio.Event()

            async def pending_barrier(_fn):
                barrier_entered.set()
                await asyncio.Future()

            hass = types.SimpleNamespace(data={}, async_add_executor_job=pending_barrier)
            state = module.backup_state(hass)
            controller = type("Controller", (), {})()
            controller._archive_stop = threading.Event()
            controller.decision_journal = Mock()
            state.controllers[id(controller)] = controller
            preparing = asyncio.create_task(module.async_pre_backup(hass))
            await barrier_entered.wait()
            # A replacement config entry receives the same paused state.
            self.assertTrue(module.backup_state(hass).pause.is_set())
            preparing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await preparing
            self.assertFalse(state.pause.is_set())
            await module.async_post_backup(hass)

    async def test_hooks_share_pause_and_drain_journal_without_hardware_actions(self):
        # Load actual module from repository with only its const dependency.
        name='backup_fixture';package=types.ModuleType(name);package.__path__=[str(ROOT/'custom_components/heating_ai_legacy')]
        with patch.dict(sys.modules,{name:package}):
            from backup_fixture import backup
            hass=types.SimpleNamespace(data={})
            async def executor(fn,*args):return await asyncio.to_thread(fn,*args)
            hass.async_add_executor_job=executor
            state=backup.backup_state(hass);gate=state.pause
            controller=type("Controller",(),{})();controller._archive_stop=threading.Event();controller.decision_journal=Mock()
            # Identity map keeps runtime objects, including unhashable test stubs.
            state.controllers[id(controller)]=controller
            await backup.async_pre_backup(hass)
            self.assertTrue(gate.is_set());self.assertTrue(controller._archive_stop.is_set());controller.decision_journal.backup_barrier.assert_called_once_with()
            self.assertIs(backup.backup_state(hass).pause,gate)
            await backup.async_post_backup(hass);self.assertFalse(gate.is_set())


class LearnerGates(unittest.TestCase):
    def method(self,name):
        import ast
        from heating_model import number
        source=ROOT/'custom_components/heating_ai_legacy/production.py'
        tree=ast.parse(source.read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='NativeController')
        fn=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name==name)
        env={'number':number};exec(compile(ast.Module(body=[fn],type_ignores=[]),str(source),'exec'),env)
        return env[name]

    def test_thermal_tolerance_does_not_relax_electrical_requirements(self):
        fn=self.method('_learning_tick')
        ctrl=types.SimpleNamespace(_learning_thermal_inputs_ok=True,_learning_input_reasons=(),
            power_quality='measured',power_source='kws_phases',planning_grid_state='on',
            voltage_status={'voltage_qualified':True},equipment_status={'ready':True},memory={},
            _learning_zero_now=False,_learning_control_mode='Автоматичне керування',
            raw=lambda key:'Автоматичне керування',_learning_generation=0,_power_learning_generation=0,
            _learning_breaks=set(),_sample_return_qualified=True,last_sample=100)
        fn(ctrl,0.,0.,'Вітальня',False,100,False)
        self.assertTrue(ctrl._learning_current_ok);self.assertEqual(ctrl._learning_current_reasons,())
        ctrl.planning_grid_state='off';ctrl.voltage_status={};ctrl.power_quality='unknown'
        fn(ctrl,None,0.,'Вітальня',False,100,False)
        self.assertFalse(ctrl._learning_current_ok)
        self.assertTrue({'unqualified_outage','unknown_or_unqualified_voltage','unqualified_kws'}<=set(ctrl._learning_current_reasons))

    def test_outage_zero_requires_explicit_isolation_and_no_contradiction(self):
        fn=self.method('_learning_proven_zero_heat')
        ctrl=types.SimpleNamespace(cfg={'power_accounting_method':'kws'},args={'grid_presence_helper':'binary_sensor.grid'},
            planning_grid_state='off',get_state=lambda key:'off',voltage_status={},power_quality='unknown')
        self.assertFalse(fn(ctrl,None))
        ctrl.cfg['boiler_outage_isolation_relay']='switch.energy_meter_kotel'
        self.assertTrue(fn(ctrl,None));self.assertFalse(fn(ctrl,3.))
        ctrl.voltage_status={'phases_v':[0,230,0]};self.assertFalse(fn(ctrl,None))
        ctrl.voltage_status={};ctrl.power_quality='contradictory';self.assertFalse(fn(ctrl,None))

    def test_proven_outage_yields_thermal_window_not_strict_electrical_validation(self):
        from heating_learning_windows import build_observation_windows
        t=datetime(2026,11,30,2,tzinfo=timezone.utc).timestamp()
        rows=[]
        for i in range(13):
            at=t+i*300
            rows.append(dict(ts=at,room=20-i*.02,room_reported_at=at,report_verified=i in (0,12),
                room_valid=True,source='Вітальня',epoch='test',thermal_model_version=7,equipment_version=1,
                boiler_power_mode='auto',grid='off',power=None,power_quality='unknown',power_source='unavailable',
                voltage_qualified=False,manual_extra_active=False,execution='idle',fire=0.,fire_valid=True,
                outside=-2.,**{'return':22.},weather_issue_at=t,solar_factor=0.,thermal_inputs_ok=True,
                zero_heat_provenance='verified_mains_isolation',zero_heat_interval_verified=True))
        report=build_observation_windows(rows,timezone.utc)
        self.assertEqual(report['eligibility_counts']['outage_physics_windows'],1)
        self.assertEqual(report['eligibility_counts']['electrical_intervals'],0)
        self.assertIn('unqualified_outage',row_reasons(rows[0],strict=True))
        for row in rows:row.pop('zero_heat_provenance')
        self.assertEqual(build_observation_windows(rows,timezone.utc)['windows'],[])


class BackupTarReader(unittest.TestCase):
    def test_tar_reads_pre_enumerated_originals_during_maintenance(self):
        import tarfile
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);gate=threading.Event();stage=root/'cache';stage.mkdir()
            journal=DecisionJournal(root,max_bytes=20000,backup_pause=gate,staging_directory=stage)
            journal.directory.mkdir();now=time.time()
            expired=journal.directory/'old.json.gz';expired.write_bytes(b'archive evidence');os.utime(expired,(now-20*86400,)*2)
            gate.set();journal.backup_barrier()
            enumerated=list(journal.directory.iterdir())
            journal.append({'event':'during backup'},snapshot={'new':True},stamp=now)
            with tarfile.open(root/'backup.tar','w') as archive:
                for path in enumerated:archive.add(path,arcname=path.name)
            with tarfile.open(root/'backup.tar') as archive:
                self.assertEqual(archive.extractfile(expired.name).read(),b'archive evidence')
            gate.clear();journal.append({'event':'after backup'},stamp=now+1)
            self.assertFalse(expired.exists())

class RoomSourceDisplay(unittest.TestCase):
    def test_derived_room_description_uses_entity_name_only_for_primary(self):
        cls = load_climate()
        controller = types.SimpleNamespace(
            cfg={'room': 'sensor.average', 'original_room': 'sensor.old'},
            raw=lambda role, attribute=None: 'Середня температура будинку',
        )
        self.assertEqual(cls.temperature_source_label(controller, 'Вітальня'), 'Середня температура будинку')
        self.assertEqual(cls.temperature_source_label(controller, 'Термостат · резерв'), 'Термостат · резерв')


if __name__ == "__main__":
    unittest.main()
