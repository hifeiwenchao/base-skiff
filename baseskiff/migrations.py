"""Explicit, checksummed SQL migration projects and durable target ledgers.

Files are never applied automatically. PostgreSQL/SQLite files are atomic;
MySQL/Oracle use per-statement commits because DDL may implicitly commit.
A durable project lock is deliberately not reclaimed after a crash.
"""
import hashlib
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .adapters import SQLAdapter, require_writable
from .cancellation import QueryCancelled
from .sql_editor import tokens

_ENGINES = {'SQLite', 'PostgreSQL', 'MySQL', 'Oracle'}
_MAX_SQL = 1024 * 1024
_MAX_FILES = 50
_MANIFEST = 'manifest.json'


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


def split_migration_sql(sql, engine):
    """Split only unambiguous top-level SQL; unsupported routine bodies fail closed."""
    if not isinstance(sql, str) or not sql.strip() or len(sql.encode('utf-8')) > _MAX_SQL or '\x00' in sql:
        raise ValueError('A migration must contain 1 byte to 1 MiB of SQL without NUL.')
    lexed = tokens(sql)
    if any(token.kind == 'comment' and re.match(r'^/\*(?:!|m!)', token.text, re.I) for token in lexed):
        raise ValueError('Executable SQL comments are not supported in migrations.')
    if engine == 'MySQL' and ('\\' in sql or any(
            token.kind == 'comment' and token.text.startswith('--') and len(token.text) > 2 and ord(token.text[2]) > 32 or
            token.kind == 'comment' and token.text.startswith('/*') and token.text.count('/*') > 1 or
            token.kind == 'string' and token.text.startswith('$') or
            token.kind == 'identifier' and token.text.startswith('[') for token in lexed)):
        raise ValueError('Ambiguous MySQL quoting is not supported in migration files.')
    significant = [token for token in lexed if token.kind not in {'space', 'comment', 'string', 'identifier'}]
    words = [token.text.upper() for token in significant if token.kind == 'word']
    # PL/SQL, procedural BEGIN/END, triggers and client DELIMITER syntax require
    # dialect parsers and must not accidentally turn into several migrations.
    if any(word in {'TRIGGER', 'FUNCTION', 'PROCEDURE', 'PACKAGE', 'DELIMITER', 'DO', 'DECLARE'} for word in words):
        raise ValueError('Stored routine and trigger bodies are not supported by this migration runner; use Console.')
    parts, start = [], 0
    for token in lexed:
        if token.kind == 'symbol' and token.text == ';':
            parts.append(sql[start:token.start].strip())
            start = token.end
    parts.append(sql[start:].strip())
    statements = []
    for part in parts:
        meaningful = [token for token in tokens(part) if token.kind not in {'space', 'comment'}]
        if not meaningful:
            continue
        first = meaningful[0].text.upper()
        if first not in {'CREATE', 'ALTER', 'DROP', 'INSERT', 'UPDATE', 'DELETE', 'SELECT', 'WITH', 'RENAME', 'TRUNCATE', 'COMMENT', 'GRANT', 'REVOKE'}:
            raise ValueError('Migration SQL contains an unsupported statement or transaction/session control.')
        statements.append(part)
    if not statements:
        raise ValueError('Migration SQL contains no executable statements.')
    return statements


class MigrationManager:
    def __init__(self, service):
        self.service = service

    def create_project(self, directory, name, engine):
        if engine not in _ENGINES:
            raise ValueError('Migration projects require a SQL engine.')
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or '\x00' in name:
            raise ValueError('Enter a project name of 1–100 characters.')
        root = Path(directory).expanduser().absolute()
        if root.is_symlink() or root.exists() and any(root.iterdir()):
            raise FileExistsError('Choose a new or empty migration project directory.')
        root.mkdir(parents=True, exist_ok=True)
        manifest = {'format':1, 'project_id':uuid.uuid4().hex, 'name':name,
                    'engine':engine, 'created_at':_now(), 'migrations':[]}
        with (root / _MANIFEST).open('x', encoding='utf-8') as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
        return manifest

    @staticmethod
    def _project(directory):
        supplied = Path(directory).expanduser().absolute()
        if supplied.is_symlink():
            raise ValueError('Migration project directory cannot be a symlink.')
        root = supplied.resolve(strict=True)
        manifest_path = root / _MANIFEST
        if manifest_path.is_symlink() or manifest_path.stat().st_size > 2 * _MAX_SQL:
            raise ValueError('Invalid migration manifest.')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if (manifest.get('format') != 1 or manifest.get('engine') not in _ENGINES or
                not re.fullmatch(r'[a-f0-9]{32}', str(manifest.get('project_id', ''))) or
                not isinstance(manifest.get('migrations'), list) or len(manifest['migrations']) > _MAX_FILES):
            raise ValueError('Invalid migration manifest format or file limit.')
        versions = set()
        for index, entry in enumerate(manifest['migrations'], 1):
            if not isinstance(entry, dict):
                raise ValueError('Invalid migration manifest entry.')
            version = entry.get('version', '')
            filename = entry.get('file', '')
            if (version != f'{index:04d}' or version in versions or
                    not re.fullmatch(r'\d{4}_[A-Za-z0-9_-]{1,80}\.sql', filename) or
                    not filename.startswith(version + '_') or not re.fullmatch(r'[a-f0-9]{64}', entry.get('checksum', ''))):
                raise ValueError('Invalid migration version, path or checksum.')
            versions.add(version)
            path = root / filename
            if path.is_symlink() or path.parent.resolve() != root:
                raise ValueError('Migration files must remain inside the selected project.')
            if entry.get('snapshot_file'):
                expected = filename[:-4] + '.snapshot.json'
                if entry['snapshot_file'] != expected or (root / expected).is_symlink():
                    raise ValueError('Invalid snapshot file path.')
        return root, manifest

    @contextmanager
    def _file_lock(self, root):
        lock = root / '.baseskiff-write.lock'
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise RuntimeError('Migration project is locked for editing; inspect the existing lock before removing it.') from None
        try:
            os.close(descriptor)
            yield
        finally:
            lock.unlink(missing_ok=True)

    def write_migration(self, directory, name, sql, snapshot=None):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', name):
            raise ValueError('Migration names use 1–80 letters, numbers, underscores or hyphens.')
        root, manifest = self._project(directory)
        with self._file_lock(root):
            root, manifest = self._project(directory)
            if len(manifest['migrations']) >= _MAX_FILES:
                raise ValueError('Migration project is limited to 50 files.')
            split_migration_sql(sql, manifest['engine'])
            version = f'{len(manifest["migrations"]) + 1:04d}'
            filename = f'{version}_{name}.sql'
            payload = sql.encode('utf-8')
            entry = {'version':version, 'name':name, 'file':filename, 'checksum':_digest(payload)}
            snapshot_payload = None
            if snapshot is not None:
                if not isinstance(snapshot, dict) or snapshot.get('engine') != manifest['engine'] or 'objects' not in snapshot:
                    raise ValueError('Snapshot must be a schema snapshot for the project engine.')
                allowed = {'version', 'engine', 'objects', 'complete', 'truncated'}
                if set(snapshot) - allowed:
                    raise ValueError('Snapshot contains unexpected metadata; connection credentials must not be included.')
                snapshot_payload = json.dumps(snapshot, ensure_ascii=False, indent=2, default=str).encode('utf-8')
                if len(snapshot_payload) > 20 * _MAX_SQL:
                    raise ValueError('Schema snapshot exceeds 20 MiB.')
                entry.update(snapshot_file=filename[:-4] + '.snapshot.json', snapshot_checksum=_digest(snapshot_payload))
            created = []
            try:
                with (root / filename).open('xb') as stream:
                    stream.write(payload)
                created.append(root / filename)
                if snapshot_payload is not None:
                    with (root / entry['snapshot_file']).open('xb') as stream:
                        stream.write(snapshot_payload)
                    created.append(root / entry['snapshot_file'])
                manifest['migrations'].append(entry)
                temporary = root / ('.manifest-' + uuid.uuid4().hex + '.tmp')
                try:
                    with temporary.open('x', encoding='utf-8') as stream:
                        json.dump(manifest, stream, ensure_ascii=False, indent=2)
                    os.replace(temporary, root / _MANIFEST)
                finally:
                    temporary.unlink(missing_ok=True)
            except BaseException:
                for path in created:
                    path.unlink(missing_ok=True)
                raise
            return entry

    def list_migrations(self, directory):
        root, manifest = self._project(directory)
        result = []
        for entry in manifest['migrations']:
            path = root / entry['file']
            valid = path.is_file() and path.stat().st_size <= _MAX_SQL and _digest(path.read_bytes()) == entry['checksum']
            snapshot_valid = True
            if entry.get('snapshot_file'):
                snapshot_path = root / entry['snapshot_file']
                snapshot_valid = (snapshot_path.is_file() and snapshot_path.stat().st_size <= 20 * _MAX_SQL and
                    _digest(snapshot_path.read_bytes()) == entry.get('snapshot_checksum'))
            result.append(dict(entry, checksum_valid=valid, snapshot_checksum_valid=snapshot_valid,
                               status='ready' if valid and snapshot_valid else 'checksum_mismatch'))
        return result

    @contextmanager
    def _adapter(self, connection):
        if connection.ssh_enabled:
            if connection.kind == 'SQLite':
                raise ValueError('SQLite does not support SSH tunnels.')
            from .ssh import ssh_endpoint
            with ssh_endpoint(connection) as endpoint:
                yield SQLAdapter(connection, endpoint=endpoint)
        else:
            yield SQLAdapter(connection)

    @staticmethod
    def _query(adapter, db, sql, parameters=(), cancel_token=None):
        if adapter.kind == 'SQLite':
            deadline = time.monotonic() + adapter._timeout()
            db.set_progress_handler(lambda: int(time.monotonic() > deadline or cancel_token is not None and cancel_token.cancelled), 5000)
        try:
            return adapter._query(db, sql, parameters)
        finally:
            if adapter.kind == 'SQLite':
                db.set_progress_handler(None, 0)

    def _create_ledger(self, adapter, db):
        text = 'VARCHAR2' if adapter.kind == 'Oracle' else 'VARCHAR'
        definitions = [
            ('baseskiff_schema_migrations', f'project_id {text}(32) NOT NULL, version {text}(4) NOT NULL, checksum {text}(64) NOT NULL, applied_at {text}(40), state {text}(20) NOT NULL, completed INTEGER NOT NULL, total INTEGER NOT NULL, error {text}(2000), target {text}(64) NOT NULL, PRIMARY KEY(project_id,version)'),
            ('baseskiff_migration_locks', f'project_id {text}(32) PRIMARY KEY, acquired_at {text}(40) NOT NULL')]
        for name, columns in definitions:
            try:
                self._query(adapter, db, f'CREATE TABLE {"" if adapter.kind == "Oracle" else "IF NOT EXISTS "}{name} ({columns})')
                db.commit()
            except Exception as error:
                if adapter.kind != 'Oracle' or 'ORA-00955' not in str(error):
                    raise
                db.rollback()

    def _record(self, adapter, db, project_id, version, checksum, state, completed, total, error, target, *, insert=False):
        values = (checksum, _now(), state, completed, total, error[:1900], target, project_id, version)
        binds = adapter.binds(len(values))
        if insert:
            sql = 'INSERT INTO baseskiff_schema_migrations (checksum,applied_at,state,completed,total,error,target,project_id,version) VALUES (' + ','.join(binds) + ')'
        else:
            fields = ('checksum', 'applied_at', 'state', 'completed', 'total', 'error', 'target')
            sql = 'UPDATE baseskiff_schema_migrations SET ' + ','.join(f'{field}={bind}' for field,bind in zip(fields, binds)) + f' WHERE project_id={binds[7]} AND version={binds[8]}'
        self._query(adapter, db, sql, values)

    @staticmethod
    def _error(error, connection):
        text = str(error)
        for secret in (connection.password, connection.ssh_password, connection.ssh_passphrase):
            if secret:
                text = text.replace(secret, '[redacted]')
        return text

    def apply(self, connection_id, directory, cancel_token=None):
        root, manifest = self._project(directory)
        entries = self.list_migrations(root)
        if any(not entry['checksum_valid'] or not entry['snapshot_checksum_valid'] for entry in entries):
            raise ValueError('Migration checksum mismatch; files will not be applied.')
        # Read and parse every file before connecting or creating the target ledger.
        scripts = []
        for entry in entries:
            payload = (root / entry['file']).read_bytes()
            if _digest(payload) != entry['checksum']:
                raise ValueError('Migration checksum changed while opening project.')
            scripts.append((entry, split_migration_sql(payload.decode('utf-8'), manifest['engine'])))
        connection = replace(self.service._connection(connection_id))
        require_writable(connection)
        if connection.kind != manifest['engine']:
            raise ValueError('Migration project engine does not match the target connection.')
        # Hash only non-secret routing identity; credentials never enter the manifest/ledger.
        target = _digest(json.dumps({key:getattr(connection,key) for key in ('kind','host','port','database','path','ssh_enabled','ssh_host','ssh_port')}, sort_keys=True).encode())
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        with self._adapter(connection) as adapter:
            db = adapter._open(cancel_token) if cancel_token is not None else adapter._open()
            with adapter._active_db_lock:
                adapter._active_db = db
            locked = False
            result = {'project_id':manifest['project_id'], 'engine':connection.kind, 'target':target,
                      'state':'applied', 'files':[], 'atomic_files':connection.kind in {'SQLite','PostgreSQL'}}
            project_id = manifest['project_id']
            try:
                self._create_ledger(adapter, db)
                binds = adapter.binds(2)
                try:
                    self._query(adapter, db, f'INSERT INTO baseskiff_migration_locks(project_id,acquired_at) VALUES({binds[0]},{binds[1]})', (project_id, _now()))
                    db.commit()
                    locked = True
                except Exception as error:
                    db.rollback()
                    raise RuntimeError('Migration project is locked on this target. Inspect baseskiff_migration_locks; a crashed run requires verified manual lock removal.') from error
                ledger_result = self._query(adapter, db,
                    'SELECT version,checksum,state,target FROM baseskiff_schema_migrations WHERE project_id=' + adapter.binds(1)[0], (project_id,))
                if ledger_result.truncated:
                    raise RuntimeError('Target migration ledger exceeds the supported limit.')
                ledger = {str(row['version']):row for raw in ledger_result.rows for row in [{key.lower():value for key,value in raw.items()}]}
                db.commit()
                local = {entry['version']:entry for entry in entries}
                for version, row in ledger.items():
                    if version not in local or row['checksum'] != local[version]['checksum']:
                        raise ValueError('Target migration checksum/history drift; applied versions are immutable.')
                    if row['state'] != 'applied':
                        raise RuntimeError(f'Migration {version} is {row["state"]}; inspect and repair target state before continuing.')
                for entry, statements in scripts:
                    version = entry['version']
                    if version in ledger:
                        result['files'].append({'version':version, 'state':'skipped', 'completed':len(statements), 'total':len(statements)})
                        continue
                    if cancel_token is not None and cancel_token.cancelled:
                        result['state'] = 'cancelled'
                        break
                    file_result = self._apply_file(adapter, db, connection, project_id, target, entry, statements, cancel_token)
                    result['files'].append(file_result)
                    if file_result['state'] != 'applied':
                        result['state'] = file_result['state']
                        break
                return result
            finally:
                try:
                    db.rollback()
                    if locked:
                        self._query(adapter, db, 'DELETE FROM baseskiff_migration_locks WHERE project_id=' + adapter.binds(1)[0], (project_id,))
                        db.commit()
                except Exception as cleanup_error:
                    # A broken connection can leave the durable lock behind.
                    result['cleanup_error'] = self._error(cleanup_error, connection)
                finally:
                    with adapter._active_db_lock:
                        adapter._active_db = None
                    db.close()

    def _apply_file(self, adapter, db, connection, project_id, target, entry, statements, token):
        atomic = adapter.kind in {'SQLite', 'PostgreSQL'}
        total, completed, attempted = len(statements), 0, 0
        state, error, committing = 'applied', '', False
        records = []
        self._record(adapter, db, project_id, entry['version'], entry['checksum'], 'applying', 0, total, '', target, insert=True)
        db.commit()
        try:
            if atomic:
                self._query(adapter, db, 'BEGIN')
            for number, statement in enumerate(statements, 1):
                if token is not None:
                    token.raise_if_cancelled()
                attempted = number
                callback = adapter.cancel
                if token is not None:
                    token.bind(callback)
                try:
                    if token is not None:
                        token.raise_if_cancelled()
                    self._query(adapter, db, statement, cancel_token=token)
                finally:
                    if token is not None:
                        token.unbind(callback)
                if not atomic:
                    if token is not None:
                        token.raise_if_cancelled()
                    committing = True
                    db.commit()
                    committing = False
                    completed = number
                    self._record(adapter, db, project_id, entry['version'], entry['checksum'], 'applying', completed, total, '', target)
                    committing = True
                    db.commit()
                    committing = False
                records.append({'number':number, 'state':'executed' if atomic else 'committed'})
            if token is not None:
                token.raise_if_cancelled()
            self._record(adapter, db, project_id, entry['version'], entry['checksum'], 'applied', total, total, '', target)
            committing = True
            db.commit()
            committing = False
            completed = total
            for record in records:
                record['state'] = 'committed'
        except Exception as exception:
            state = 'unknown' if committing else 'cancelled' if isinstance(exception, QueryCancelled) or token is not None and token.cancelled else 'failed'
            error = self._error(exception, connection)
            if attempted > len(records):
                records.append({'number':attempted, 'state':'unknown' if not atomic or committing else 'failed', 'error':error})
            try:
                db.rollback()
                if atomic and state != 'unknown':
                    completed = 0
                    for record in records:
                        if record['state'] == 'executed':
                            record['state'] = 'rolled_back'
                self._record(adapter, db, project_id, entry['version'], entry['checksum'], state, completed, total, error, target)
                db.commit()
            except Exception as ledger_error:
                error += '\nLedger update failed: ' + self._error(ledger_error, connection)
        return {'version':entry['version'], 'file':entry['file'], 'state':state, 'completed':completed,
                'total':total, 'attempted':attempted, 'statements':records, 'error':error,
                'partial':not atomic and (completed > 0 or attempted > completed), 'atomic':atomic,
                'outcome_unknown':state == 'unknown' or not atomic and state != 'applied' and attempted > completed}
