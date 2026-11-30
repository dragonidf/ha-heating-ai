"""Coordinate diagnostic retention with Home Assistant's native backup hooks.

Only archive maintenance is quiesced. The thermostat writer, electrical safety,
energy accounting, state commits and acquisition continue normally.
"""
import asyncio
from threading import Event
from weakref import WeakValueDictionary

from .const import DOMAIN
from .backup_generations import BackupFiles

JOURNAL_DRAIN_TIMEOUT = 5


class BackupState:
    def __init__(self):
        self.pause = Event()
        self.controllers = WeakValueDictionary()
        self.files = {}

    def files_for(self, root, staging):
        if staging is None:
            return None
        if root not in self.files:
            self.files[root] = BackupFiles(self.pause, staging)
        return self.files[root]


def backup_state(hass):
    # One gate survives config-entry reloads; never put a lock in worker args.
    key = f"{DOMAIN}_backup"
    if key not in hass.data:
        hass.data[key] = BackupState()
    return hass.data[key]


async def async_pre_backup(hass):
    state = backup_state(hass)
    state.pause.set()
    try:
        if any(getattr(controller,'_backup_files',None) is None
               for controller in tuple(state.controllers.values())):
            raise OSError('Heating AI backup staging unavailable')
        journals = list(state.files.values())
        for controller in tuple(state.controllers.values()):
            controller._archive_stop.set()
            journal = getattr(controller, "decision_journal", None)
            if journal is not None:
                journals.append(journal)
        # Drain only an already-entered publication/rotation section. A long
        # pack encoding outside the lock cannot publish once the gate is set.
        # Never hold the journal lock for the duration of the backup.
        async with asyncio.timeout(JOURNAL_DRAIN_TIMEOUT):
            await asyncio.gather(*(hass.async_add_executor_job(journal.backup_barrier)
                                   for journal in journals))
    except BaseException:
        state.pause.clear()
        raise


async def async_post_backup(hass):
    # The HA backup manager invokes post hooks also after a failed backup.
    # Normal cadence will resume maintenance; do not start a second worker.
    state=backup_state(hass)
    state.pause.clear()
    # Lazy promotion on the next normal read/write/transaction remains the
    # recovery path if the bounded post-hook cannot complete.
    async with asyncio.timeout(JOURNAL_DRAIN_TIMEOUT):
        await asyncio.gather(*(hass.async_add_executor_job(storage.finish_backup)
                               for storage in tuple(state.files.values())))
