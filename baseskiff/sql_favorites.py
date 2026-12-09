"""Persistent SQL templates with typed, driver-bound values."""
import json
import re
import time
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sqlglot import Dialect
from sqlglot.tokens import TokenType

from .sql_language import dialect
from .sql_scripts import script_statements

SQL_ENGINES = frozenset({'SQLite', 'PostgreSQL', 'MySQL', 'Oracle'})
PARAMETER_TYPES = ('text', 'integer', 'number', 'boolean', 'date', 'timestamp', 'null')
NAME = re.compile(r'[A-Za-z_][A-Za-z_0-9]*\Z')


def _bindings(sql, engine):
    lexed = Dialect.get_or_raise(dialect(engine)).tokenize(sql)
    bindings = []
    for colon, word in zip(lexed, lexed[1:]):
        if colon.token_type == TokenType.COLON and word.start == colon.end + 1:
            name = sql[word.start:word.end + 1]
            if NAME.fullmatch(name):
                bindings.append((colon.start, word.end + 1, name))
    return bindings


def _parameter_value(name, kind, raw):
    if raw is None or kind == 'null':
        return None
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > 1024 * 1024:
        raise ValueError(f'Provide {name} as text of at most 1 MiB or NULL.')
    try:
        if kind == 'text':
            return raw
        if kind == 'integer':
            return int(raw)
        if kind == 'number':
            number = Decimal(raw)
            if number.is_finite():
                return number
        if kind == 'boolean':
            value = raw.strip().lower()
            if value in {'true', 'false', '1', '0'}:
                return value in {'true', '1'}
        if kind == 'date':
            return date.fromisoformat(raw)
        if kind == 'timestamp':
            return datetime.fromisoformat(raw)
    except (ValueError, InvalidOperation):
        pass
    raise ValueError(f'Invalid {kind} value for {name}.')


def _prepare(sql, engine, definitions, arguments):
    bindings = _bindings(sql, engine)
    if {name for _, _, name in bindings} != definitions.keys():
        raise ValueError('Template placeholders and parameter definitions must match.')
    if not isinstance(arguments, dict) or arguments.keys() - definitions.keys():
        raise ValueError('Arguments must be a mapping containing only template parameters.')
    values = {}
    for name, spec in definitions.items():
        if name in arguments:
            raw = arguments[name]
        elif 'default' in spec or spec['type'] == 'null':
            raw = spec.get('default')
        else:
            raise ValueError(f'Missing argument: {name}.')
        values[name] = _parameter_value(name, spec['type'], raw)
    chunks, validation, previous = [], [], 0
    percent_driver = engine in {'PostgreSQL', 'MySQL'} and bool(bindings)
    for index, (start, end, _) in enumerate(bindings, 1):
        literal = sql[previous:start]
        validation.extend((literal, 'NULL'))
        chunks.extend((literal.replace('%', '%%') if percent_driver else literal,
                       '%s' if percent_driver else '?' if engine == 'SQLite' else f':{index}'))
        previous = end
    tail = sql[previous:]
    validation.append(tail)
    chunks.append(tail.replace('%', '%%') if percent_driver else tail)
    if len(script_statements(''.join(validation), engine)) != 1:
        raise ValueError('A favorite runs exactly one SQL statement.')
    return ''.join(chunks), [values[name] for _, _, name in bindings]


class SQLFavoritesMixin:
    @staticmethod
    def _ensure_favorite_tables(db):
        db.execute("""CREATE TABLE IF NOT EXISTS sql_favorites (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sql_favorite_runs (
            id TEXT PRIMARY KEY, favorite_id TEXT NOT NULL, connection_id TEXT NOT NULL,
            connection_name TEXT NOT NULL, timestamp TEXT NOT NULL, elapsed_ms REAL NOT NULL,
            affected INTEGER NOT NULL, success INTEGER NOT NULL, error TEXT NOT NULL)""")
        db.execute("""CREATE INDEX IF NOT EXISTS idx_favorite_runs ON sql_favorite_runs
            (favorite_id, timestamp DESC)""")

    def sql_favorites_list(self):
        with self._metadata() as db:
            self._ensure_favorite_tables(db)
            rows = db.execute('SELECT payload FROM sql_favorites ORDER BY updated_at DESC, id')
            return [json.loads(row['payload']) for row in rows]

    def sql_favorites_save(self, name, sql, tags=(), parameters=(), favorite_id=None):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError('Give the favorite a name of 1–120 characters.')
        if not isinstance(sql, str) or not sql.strip() or '\x00' in sql or len(sql.encode('utf-8')) > 1024 * 1024:
            raise ValueError('Enter SQL of at most 1 MiB without NUL.')
        if not isinstance(tags, (tuple, list)) or len(tags) > 25 or any(
                not isinstance(tag, str) or len(tag.strip()) > 50 for tag in tags):
            raise ValueError('Provide at most 25 tags of up to 50 characters.')
        if not isinstance(parameters, (tuple, list)) or len(parameters) > 100:
            raise ValueError('Provide an array of at most 100 parameter definitions.')
        definitions = {}
        for parameter in parameters:
            if not isinstance(parameter, dict):
                raise ValueError('Parameters require a name and a supported type.')
            key, kind = parameter.get('name'), parameter.get('type')
            if not isinstance(key, str) or not NAME.fullmatch(key) or key in definitions or kind not in PARAMETER_TYPES:
                raise ValueError('Parameter names must be unique identifiers with supported types.')
            definitions[key] = {'name': key, 'type': kind}
            if 'default' in parameter:
                _parameter_value(key, kind, parameter['default'])
                definitions[key]['default'] = parameter['default']
        record = {'id': favorite_id or uuid.uuid4().hex, 'name': name.strip(), 'sql': sql.strip(),
                  'tags': list(dict.fromkeys(tag.strip() for tag in tags if tag.strip())),
                  'parameters': list(definitions.values())}
        with self._metadata() as db:
            self._ensure_favorite_tables(db)
            if favorite_id is None:
                db.execute('INSERT INTO sql_favorites VALUES (?, ?, ?)',
                           (record['id'], json.dumps(record, ensure_ascii=False), self._now()))
            elif not db.execute('UPDATE sql_favorites SET payload=?, updated_at=? WHERE id=?',
                                (json.dumps(record, ensure_ascii=False), self._now(), favorite_id)).rowcount:
                raise LookupError('SQL favorite no longer exists.')
        return record

    def sql_favorites_delete(self, favorite_id):
        with self._metadata() as db:
            self._ensure_favorite_tables(db)
            db.execute('DELETE FROM sql_favorites WHERE id=?', (favorite_id,))
            db.execute('DELETE FROM sql_favorite_runs WHERE favorite_id=?', (favorite_id,))

    def sql_favorites_history(self, favorite_id):
        with self._metadata() as db:
            self._ensure_favorite_tables(db)
            rows = db.execute('SELECT * FROM sql_favorite_runs WHERE favorite_id=? ORDER BY timestamp DESC, rowid DESC LIMIT 100',
                              (favorite_id,))
            return [dict(row) | {'success': bool(row['success'])} for row in rows]

    def sql_favorites_run(self, connection_id, favorite_id, arguments=None, cancel_token=None):
        with self._metadata() as db:
            self._ensure_favorite_tables(db)
            row = db.execute('SELECT payload FROM sql_favorites WHERE id=?', (favorite_id,)).fetchone()
        if row is None:
            raise LookupError('SQL favorite no longer exists.')
        connection = self._operation_connection(connection_id)
        if connection.kind not in SQL_ENGINES:
            raise ValueError('SQL favorites require a SQL database connection.')
        template = json.loads(row['payload'])
        definitions = {parameter['name']: parameter for parameter in template['parameters']}
        sql, parameters = _prepare(template['sql'], connection.kind, definitions, {} if arguments is None else arguments)
        start, result, error = time.perf_counter(), None, ''
        session = None
        try:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            session = self.sql_session_open(connection_id)['session_id']
            self.sql_session_begin(session)
            result = self.sql_sessions.execute(session, sql, parameters, cancel_token=cancel_token)
            if cancel_token is not None:
                cancel_token.begin_commit()
            self.sql_session_commit(session)
            result.elapsed_ms = (time.perf_counter() - start) * 1000
            return result
        except Exception as failure:
            # Driver diagnostics can include bound values. Keep the favorite
            # history limited to the error class and execution metadata.
            error = type(failure).__name__
            raise
        finally:
            if session is not None:
                self.sql_session_close(session)
            with self._metadata() as db:
                if db.execute('SELECT 1 FROM sql_favorites WHERE id=?', (favorite_id,)).fetchone():
                    db.execute('INSERT INTO sql_favorite_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                               (uuid.uuid4().hex, favorite_id, connection_id, connection.name, self._now(),
                                (time.perf_counter() - start) * 1000, result.affected if result else 0,
                                int(not error), error))
                    db.execute("""DELETE FROM sql_favorite_runs WHERE favorite_id=? AND rowid NOT IN (
                        SELECT rowid FROM sql_favorite_runs WHERE favorite_id=?
                        ORDER BY timestamp DESC, rowid DESC LIMIT 100)""", (favorite_id, favorite_id))
