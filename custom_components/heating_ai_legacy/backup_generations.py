"""Experimental immutable file generations for a concurrent TAR walk.

Experimental local runtime integration; NOT approved for production. Caller serializes transactions, owns backup
lifecycle and must not call finish until the reader is gone. A staging file is
never the sole durable copy of a successfully returned publication.
"""
import os
import hashlib
import stat
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import NamedTemporaryFile


class GenerationFile:
    def __init__(self, path, staging_directory):
        self.path=Path(path)
        self.stage=Path(staging_directory)
        if not self.path.parent.is_dir() or not self.stage.is_dir():
            raise ValueError('Existing directories required')
        if self.path.parent.stat().st_dev!=self.stage.stat().st_dev:
            raise ValueError('Staging must be on the same filesystem')
        self.active=False
        self.pattern=re.compile(re.escape(self.path.name)+r'\.generation-([0-9]{20})-([0-9a-f]{64})$')

    def generations(self):
        prefix=self.path.name+'.generation-'
        paths=[]
        for path in self.path.parent.iterdir():
            if not path.name.startswith(prefix):
                continue
            if not self.pattern.fullmatch(path.name):
                raise ValueError('Invalid durable generation name')
            paths.append(path)
        return sorted(paths)

    def read_path(self):
        generations=self.generations()
        if not generations:
            return self.path
        newest=generations[-1]
        self._validate(newest)
        return newest

    def begin(self):
        self.active=True

    @staticmethod
    def digest(path):
        with Path(path).open('rb') as stream:
            return hashlib.file_digest(stream,'sha256').hexdigest()

    def _validate(self, path):
        info=path.lstat()
        match=self.pattern.fullmatch(path.name)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or match is None
                or self.digest(path) != match.group(2)):
            raise ValueError('Durable generation checksum or file type mismatch')

    def _next(self, digest):
        if not self.active: raise RuntimeError('Backup generation period not active')
        generations=self.generations()
        n=int(self.pattern.fullmatch(generations[-1].name).group(1))+1 if generations else 1
        return self.path.with_name(f'{self.path.name}.generation-{n:020d}-{digest}')

    @staticmethod
    def _sync_directory(directory):
        fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)

    def _publish(self, callback, destination):
        temporary=None
        try:
            with NamedTemporaryFile(dir=self.stage,prefix='generation-',delete=False) as stream:
                temporary=Path(stream.name)
                callback(stream)
                stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary,destination)
            self._sync_directory(destination.parent)
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)

    def _install(self, source, destination):
        def copy(stream):
            with source.open('rb') as reader: shutil.copyfileobj(reader,stream)
        self._publish(copy,destination)

    def publish_bytes(self, raw):
        self._publish(lambda stream:stream.write(raw),self._next(hashlib.sha256(raw).hexdigest()))

    def copy_sqlite_to(self, destination):
        """Called only after original ledger transaction has closed."""
        original=self.read_path()
        if any(Path(str(original)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
            raise ValueError('Source must be a clean standalone snapshot')
        # immutable avoids creating a new WAL/SHM beside an archived file.
        source=sqlite3.connect(original.as_uri()+'?mode=ro&immutable=1',uri=True)
        target=sqlite3.connect(destination)
        try:
            source.backup(target)
            if target.execute('PRAGMA integrity_check').fetchone()!=('ok',):
                raise OSError('SQLite snapshot integrity failure')
        finally:
            target.close(); source.close()

    def publish_sqlite(self, source):
        """Snapshot an already committed ledger; no live WAL bytes in generation."""
        source=Path(source)
        if any(Path(str(source)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
            raise ValueError('Ledger transaction must close before publication')
        self._install(source,self._next(self.digest(source)))

    def finish(self, on_install=None):
        """Reader must be gone. Install newest before unlinking any generation."""
        generations=self.generations()
        if generations:
            self._validate(generations[-1])
            self._install(generations[-1],self.path)
            if on_install is not None: on_install()
            for path in generations: path.unlink()
            self._sync_directory(self.path.parent)
        self.active=False


class BackupFiles:
    """Serialize publication/recovery, not the TAR reader or calculations.

    One instance per installation, retained across config-entry reloads.
    Experimental: storage budget and cross-file restore policy still need gates.
    """
    def __init__(self, pause, staging_directory):
        from threading import RLock
        self.pause = pause
        self.stage = Path(staging_directory)
        self.lock = RLock()
        self.stores = {}
        self.pending = set()
        self.ledger = None

    def _store(self, path):
        path = Path(path)
        if path not in self.stores:
            self.stores[path] = GenerationFile(path, self.stage)
            if self.stores[path].generations():
                self.pending.add(path)
        return self.stores[path]

    def read_bytes(self, path, limit=None):
        path = Path(path)
        with self.lock:
            store = self._store(path)
            if not self.pause.is_set() and path in self.pending:
                store.finish()
                self.pending.discard(path)
            source = store.read_path() if path in self.pending else path
            with source.open('rb') as stream:
                return stream.read() if limit is None else stream.read(limit)

    def publish_staged(self, path, temporary, *, durable=True):
        """Call with a complete fsynced file in excluded staging."""
        path, temporary = Path(path), Path(temporary)
        with self.lock:
            store = self._store(path)
            if self.pause.is_set():
                # A normal save can finish staging just as pre-backup sets
                # the pause; fsync before publishing a durable generation.
                if not durable:
                    with temporary.open('rb') as stream:
                        os.fsync(stream.fileno())
                store.begin()
                os.replace(temporary, store._next(store.digest(temporary)))
                self.pending.add(path)
                store._sync_directory(path.parent)
            else:
                if path in self.pending:
                    store.finish()
                    self.pending.discard(path)
                os.replace(temporary, path)
                if durable:
                    store._sync_directory(path.parent)

    def write_bytes(self, path, data, *, durable=True):
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.stage, prefix='json-', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                if durable:
                    os.fsync(stream.fileno())
            self.publish_staged(path, temporary, durable=durable)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def replace_telemetry(self, path, temporary):
        # The caller has already staged a complete compacted file. The gate
        # must be rechecked immediately at replacement, not before copying.
        with self.lock:
            if self.pause.is_set():
                raise OSError('Telemetry retention deferred during HA backup')
            os.replace(temporary,path)

    def attach_ledger(self, factory):
        with self.lock:
            ledger, status = factory()
            self.ledger = ledger
            return ledger, status

    def backup_barrier(self):
        with self.lock:
            if self.ledger is not None:
                self.ledger.backup_barrier()

    def finish_backup(self):
        with self.lock:
            if self.pause.is_set():
                return
            for path in tuple(self.pending):
                self.stores[path].finish()
                self.pending.discard(path)
            if self.ledger is not None:
                self.ledger.finish_backup()
