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

ROOT=Path(__file__).resolve().parents[1]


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
            await asyncio.wait_for(barrier_entered.wait(), timeout=1)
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

class BoundedArchiveBackup(unittest.TestCase):
    def test_disk_budget_stays_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);stage=root/'cache';stage.mkdir();gate=threading.Event();gate.set()
            journal=DecisionJournal(root,max_bytes=2000,backup_pause=gate,staging_directory=stage)
            journal.directory.mkdir()
            sentinel=journal.directory/'old.json.gz';sentinel.write_bytes(b'old');os.utime(sentinel,(time.time()-20*86400,)*2)
            for i in range(100):journal.append({'event':i},snapshot={'data':os.urandom(200).hex()},stamp=time.time())
            self.assertTrue(sentinel.exists())
            self.assertLessEqual(sum(p.stat().st_size for p in journal.directory.rglob('*') if p.is_file()),2000)
            self.assertFalse(list(stage.iterdir()))

if __name__ == "__main__":
    unittest.main()
