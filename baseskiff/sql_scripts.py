"""Bounded script execution and immutable, lossless disk-backed result pages."""
import json
import os
import tempfile
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import RLock

from sqlglot import exp

from .adapters import SQLAdapter
from .cancellation import CancellationToken, QueryCancelled
from .models import QueryResult
from .native.wire import decode, encode
from .sql_editor import tokens
from .sql_language import _supported, parse_sql


def script_statements(script, engine):
    """AST-validate the whole script and preserve exact original statement text."""
    # Native DB-API %s binds are not PostgreSQL/MySQL grammar tokens. Replace
    # only lexer-confirmed placeholders in the validation copy, never literals.
    lexed = tokens(script)
    replacements = []
    for index, token in enumerate(lexed[:-1]):
        other = lexed[index + 1]
        if token.text == '%' and other.text == 's' and token.end == other.start:
            replacements.append((token.start, other.end))
    validation = script
    for start, end in reversed(replacements):
        validation = validation[:start] + 'NULL' + validation[end:]
    nodes = parse_sql(validation, engine)
    if not nodes or len(nodes) > 50:
        raise ValueError('A script must contain 1–50 statements.')
    allowed = (exp.Query, exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Alter, exp.Drop)
    for node in nodes:
        if not _supported(node) or not isinstance(node, allowed):
            raise ValueError('Script transaction/session controls and procedural statements are unsupported.')
        if isinstance(node, exp.Create) and str(node.args.get('kind', '')).upper() not in {'TABLE','VIEW','INDEX','SEQUENCE','SCHEMA'}:
            raise ValueError('Stored routines and trigger bodies require a dedicated, tested runner.')
        if any(isinstance(value, (exp.Command, exp.Transaction, exp.Commit, exp.Rollback)) for value in node.walk()):
            raise ValueError('Procedural and transaction statements are unsupported in scripts.')
    parts, start = [], 0
    for token in lexed:
        if token.kind == 'symbol' and token.text == ';':
            part = script[start:token.start].strip()
            if any(value.kind not in {'space','comment'} for value in tokens(part)):
                parts.append(part)
            start = token.end
    part = script[start:].strip()
    if any(value.kind not in {'space','comment'} for value in tokens(part)):
        parts.append(part)
    if len(parts) != len(nodes):
        raise ValueError('Script delimiters do not match parsed statement boundaries; procedural bodies are unsupported.')
    if any(token.kind == 'comment' and token.text.startswith(('/*!','/*M!','/*m!')) for token in lexed):
        raise ValueError('Executable SQL comments are unsupported.')
    if engine == 'MySQL' and ('\\' in script or any(
            token.kind == 'comment' and token.text.startswith('--') and len(token.text) > 2 and ord(token.text[2]) > 32 or
            token.kind == 'comment' and token.text.startswith('/*') and token.text.count('/*') > 1 or
            token.kind == 'identifier' and token.text.startswith('[') for token in lexed)):
        raise ValueError('Ambiguous MySQL quoting is unsupported in scripts.')
    return parts


class ScriptRunner:
    def __init__(self, service, *, max_runs=16, max_bytes=64 * 1024 * 1024):
        if max_runs < 1 or max_bytes < 1:
            raise ValueError('Script cache bounds must be positive.')
        self.service = service
        self.max_runs, self.max_bytes = max_runs, max_bytes
        self._temporary = tempfile.TemporaryDirectory(prefix='baseskiff-results-')
        self._root = Path(self._temporary.name)
        os.chmod(self._root, 0o700)
        self._runs = OrderedDict()
        self._lock = RLock()
        self._closed = False

    def run(self, connection_id, script, parameters=None, session_id=None, cancel_token=None):
        if self._closed:
            raise RuntimeError('Script runner is closed.')
        connection = self.service._connection(connection_id)
        statements = script_statements(script, connection.kind)
        if parameters is not None and (not isinstance(parameters, (list, tuple)) or len(parameters) != len(statements)
                or any(not isinstance(values, (list, tuple)) for values in parameters)):
            raise ValueError('Provide one ordered parameter array for each statement.')
        if session_id is not None:
            state = self.service.sql_session_describe(session_id)
            if state['connection_id'] != connection_id or state['state'] != 'active':
                raise ValueError('Script session must be active and belong to this connection.')
        results, payloads, rows, byte_count = [], [], 0, 0
        executed = 0
        failed, state = None, 'completed'
        for index, statement in enumerate(statements):
            statement_token = CancellationToken() if cancel_token is not None else None
            cancel_statement = statement_token.cancel if statement_token is not None else None
            if cancel_token is not None:
                cancel_token.bind(cancel_statement)
            try:
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                values = parameters[index] if parameters is not None else ()
                if session_id is not None:
                    result = self.service.sql_session_execute(session_id, statement, values, cancel_token=statement_token)
                elif values:
                    # Each automatic statement retains the ordinary Console's
                    # individual transaction. A caller-owned session is untouched.
                    temporary = self.service.sql_session_open(connection_id)['session_id']
                    try:
                        self.service.sql_session_begin(temporary)
                        result = self.service.sql_session_execute(temporary, statement, values, cancel_token=statement_token)
                        if cancel_token is not None:
                            cancel_token.raise_if_cancelled()
                        self.service.sql_session_commit(temporary, cancel_token=statement_token)
                    finally:
                        self.service.sql_session_close(temporary)
                else:
                    result = self.service.execute(connection_id, statement, cancel_token=statement_token)
                executed += 1
                # Existing adapter caps apply before this aggregate bound. Never
                # rerun SQL to fetch a cached result page.
                remaining = max(0, 10000 - rows)
                if len(result.rows) > remaining:
                    result = replace(result, rows=result.rows[:remaining], truncated=True)
                rows += len(result.rows)
                payload = json.dumps(encode(result), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                if byte_count + len(payload) > self.max_bytes:
                    # The SQL already completed. Preserve that fact and stop;
                    # retain a metadata-only result for the oversized statement.
                    result = replace(result, rows=[], truncated=True)
                    payload = json.dumps(encode(result), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    if byte_count + len(payload) > self.max_bytes:
                        raise RuntimeError('Result metadata exceeds the script cache limit; statement has already executed.')
                    state = 'limited'
                byte_count += len(payload)
                payloads.append(payload)
                results.append(result)
                if rows >= 10000 or state == 'limited':
                    state = 'limited' if index + 1 < len(statements) or result.truncated else state
                    break
            except Exception as error:
                state = 'cancelled' if isinstance(error, QueryCancelled) else 'failed'
                message = str(error)
                for secret in (connection.password, connection.ssh_password, connection.ssh_passphrase):
                    if secret:
                        message = message.replace(secret, '[redacted]')
                first_words = [token.text.upper() for token in tokens(statement) if token.kind == 'word']
                failed = {'index':index, 'error':message,
                          'outcome_unknown':bool(first_words and first_words[0] != 'SELECT' and session_id is None)}
                break
            finally:
                if cancel_token is not None:
                    cancel_token.unbind(cancel_statement)
        script_id = uuid.uuid4().hex
        with self._lock:
            if self._closed:
                raise RuntimeError('Script runner closed before results could be retained.')
            while self._runs and (len(self._runs) >= self.max_runs or sum(entry['bytes'] for entry in self._runs.values()) + byte_count > self.max_bytes):
                self._release(next(iter(self._runs)))
            paths = []
            try:
                for index, payload in enumerate(payloads):
                    path = self._root / f'{script_id}-{index}.json'
                    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(descriptor, 'wb') as stream:
                        stream.write(payload)
                    paths.append(path)
            except BaseException:
                for path in paths:
                    path.unlink(missing_ok=True)
                raise
            self._runs[script_id] = {'paths':paths, 'bytes':byte_count, 'connection_id':connection_id}
        return {'script_id':script_id, 'connection_id':connection_id, 'results':results,
                'statements':statements, 'completed':executed, 'cached_results':len(results), 'failed':failed, 'state':state,
                'session_id':session_id, 'auto_commit':session_id is None,
                'pagination':'cached_adapter_results', 'row_limit':10000}

    def result_page(self, script_id, index, offset=0, limit=100):
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (index, offset, limit)) or index < 0 or offset < 0 or not 1 <= limit <= 1000:
            raise ValueError('Use nonnegative result index/offset and page size 1–1000.')
        with self._lock:
            entry = self._runs[script_id]
            if index >= len(entry['paths']):
                raise IndexError('Result index is outside this script.')
            value = decode(json.loads(entry['paths'][index].read_text(encoding='utf-8')))
        result = QueryResult(**value)
        total = len(result.rows)
        return replace(result, rows=result.rows[offset:offset+limit], total=total,
                       has_more=offset+limit < total, next_cursor=offset+limit if offset+limit < total else None)

    def export_result(self, script_id, index, destination):
        """Export a cached typed result atomically; never reruns its SQL."""
        import os
        destination = Path(destination).expanduser().absolute()
        if destination.exists():
            raise FileExistsError('Refusing to overwrite an existing result export.')
        with self._lock:
            entry = self._runs[script_id]
            if index < 0 or index >= len(entry['paths']):
                raise IndexError('Result index is outside this script.')
            payload = entry['paths'][index].read_bytes()
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name('.' + destination.name + '.' + uuid.uuid4().hex + '.tmp')
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, destination)
            temporary.unlink()
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        value = decode(json.loads(payload))
        return {'path':str(destination), 'rows':len(value.get('rows',[])), 'scope':'cached_result'}

    def _release(self, script_id):
        entry = self._runs.pop(script_id)
        for path in entry['paths']:
            path.unlink(missing_ok=True)

    def release(self, script_id):
        with self._lock:
            self._release(script_id)

    def close_all(self):
        with self._lock:
            if not self._closed:
                for script_id in list(self._runs):
                    self._release(script_id)
                self._temporary.cleanup()
                self._closed = True

    @contextmanager
    def _analysis_adapter(self, connection):
        # Actual analysis executes the SELECT. Server-side read-only transactions
        # protect against SELECT functions with write side effects.
        connection = replace(connection, read_only=True)
        if connection.ssh_enabled:
            from .ssh import ssh_endpoint
            with ssh_endpoint(connection) as endpoint:
                yield SQLAdapter(connection, endpoint=endpoint)
        else:
            yield SQLAdapter(connection)

    def actual_analyze(self, connection_id, query, cancel_token=None):
        connection = self.service._connection(connection_id)
        if connection.kind not in {'PostgreSQL', 'MySQL'}:
            return {'available':False, 'reason':'Actual execution analysis is supported for PostgreSQL and MySQL 8+ SELECT statements only.'}
        nodes = parse_sql(query, connection.kind)
        if len(nodes) != 1 or not isinstance(nodes[0], exp.Select) or any(isinstance(value, exp.Into) for value in nodes[0].walk()):
            raise ValueError('Actual analysis requires a single SELECT without INTO.')
        with self._analysis_adapter(connection) as adapter:
            query = adapter._select_statement(query)
            prefix = 'EXPLAIN (ANALYZE, FORMAT JSON) ' if connection.kind == 'PostgreSQL' else 'EXPLAIN ANALYZE '
            callback = adapter.cancel
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
                cancel_token.bind(callback)
            try:
                started = time.monotonic()
                with adapter.session(cancel_token) as db:
                    result = adapter._query(db, prefix + query)
                result.elapsed_ms = (time.monotonic() - started) * 1000
                return result
            finally:
                if cancel_token is not None:
                    cancel_token.unbind(callback)


def compare_plans(before, after, *, max_nodes=5000):
    """Compare normalized optimizer outputs without executing SQL."""
    from .query_plan import normalize_query_plan
    left, right = normalize_query_plan(before, max_nodes=max_nodes), normalize_query_plan(after, max_nodes=max_nodes)
    changes = []
    for index in range(max(len(left), len(right))):
        old, new = (left[index] if index < len(left) else None), (right[index] if index < len(right) else None)
        if old is None or new is None:
            changes.append({'kind':'node_added' if old is None else 'node_removed','index':index,
                            'before':old.label if old else None,'after':new.label if new else None})
            continue
        if old.label != new.label:
            changes.append({'kind':'operator_changed','index':index,'before':old.label,'after':new.label,
                            'metrics':_metric_delta(old.estimates,new.estimates)})
        else:
            metrics = _metric_delta(old.estimates,new.estimates)
            if metrics:
                changes.append({'kind':'metrics_changed','index':index,'object':old.label,'metrics':metrics})
    return {'changes':changes,'before_nodes':len(left),'after_nodes':len(right),'executed':False,
            'bounded':len(left) >= max_nodes or len(right) >= max_nodes}


def _metric_delta(before, after):
    result = {}
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if isinstance(old,(int,float)) and isinstance(new,(int,float)) and not isinstance(old,bool) and not isinstance(new,bool):
            if old != new:
                result[key] = {'before':old,'after':new,'delta':new-old}
        elif old != new:
            result[key] = {'before':old,'after':new}
    return result
