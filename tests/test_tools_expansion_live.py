"""Opt-in, headless live acceptance for dedicated database tools.

Set BASESKIFF_EXPANSION_LIVE_CONFIG to a private JSON file outside the repository.
Only randomly prefixed keys/objects are modified; no desktop application starts.
"""
import base64
import json
import os
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from baseskiff.adapters import SQLAdapter, adapter_for
from baseskiff.models import Connection
from baseskiff.service import DatabaseService

pytestmark = pytest.mark.integration


class _PrivateConfig(dict):
    def __repr__(self):
        return '<private live-service configuration>'


class _PrivateConnection(Connection):
    def __repr__(self):
        return f'Connection(kind={self.kind!r}, credentials=<private>)'


@pytest.fixture(scope='module')
def expansion_config():
    path = os.environ.get('BASESKIFF_EXPANSION_LIVE_CONFIG')
    if not path:
        pytest.skip('Set BASESKIFF_EXPANSION_LIVE_CONFIG to a private disposable-services config')
    return _PrivateConfig(json.loads(Path(path).read_text()))


@pytest.fixture
def tools_service(tmp_path):
    service = DatabaseService(tmp_path / 'metadata')
    yield service
    if hasattr(service, '_redis_sessions'):
        service._redis_sessions.close()
    if hasattr(service, '_sql_sessions'):
        service._sql_sessions.close_all()


@pytest.fixture
def redis_tools(tools_service, expansion_config):
    config = expansion_config.get('redis')
    if not config:
        pytest.skip('Redis is not configured')
    connection = _PrivateConnection('Expansion live Redis', kind='Redis', host=expansion_config.get('host', '127.0.0.1'), **config)
    saved = tools_service.save_connection(connection)
    prefix = ('baseskiff_tools_' + uuid.uuid4().hex + ':').encode()
    with adapter_for(connection).session() as client:
        client.ping()
        yield tools_service, saved, client, prefix
        keys = list(client.scan_iter(match=prefix+b'*', count=100))
        if keys:
            client.delete(*keys)


def test_live_redis_overview_memory_binary_and_continuation(redis_tools):
    service, saved, client, prefix = redis_tools
    client.mset({prefix+str(index).encode(): b'123' for index in range(505)})
    binary = prefix+b'binary:\xff'
    client.set(binary, b'\x00\xff')
    overview = service.redis_overview(saved.id, database=0)
    assert overview['sections']['server']['redis_version']
    assert 'role' in overview['sections']['replication']
    keys, cursor, complete = set(), 0, False
    for _ in range(100):
        result = service.analyze_redis_keys(saved.id, database=0, prefix=prefix, cursor=cursor)
        assert len(result['items']) <= 500
        assert all(item['memory_bytes'] is not None and item['memory_bytes'] > 0 for item in result['items'])
        keys.update(item['key'] for item in result['items'])
        cursor, complete = result['cursor'], result['complete']
        if complete:
            break
    assert complete and len(keys) == 506 and binary in keys


def test_live_redis_batch_snapshots_conflicts_and_readonly(redis_tools, tmp_path):
    service, saved, client, prefix = redis_tools
    source, target = prefix+b'source:\xff', prefix+b'target:\xfe'
    client.set(source, b'original', px=60000)
    plan = service.preview_redis_batch(saved.id, [source], 'ttl', {'seconds': None}, database=0)
    applied = service.apply_redis_batch(saved.id, plan['plan_id'], database=0)
    assert applied['success_count'] == 1 and client.pttl(source) == -1
    assert service.compensate_redis_batch(saved.id, applied['operation_id'], database=0)['success_count'] == 1
    assert 0 < client.pttl(source) <= 60000
    client.set(target, b'occupied')
    plan = service.preview_redis_batch(saved.id, [source], 'rename', {'targets': [[source, target]]}, database=0)
    result = service.apply_redis_batch(saved.id, plan['plan_id'], database=0)
    assert result['failed_count'] == 1 and client.get(target) == b'occupied'
    client.delete(target)
    plan = service.preview_redis_batch(saved.id, [source], 'rename', {'targets': [[source, target]]}, database=0)
    applied = service.apply_redis_batch(saved.id, plan['plan_id'], database=0)
    assert applied['success_count'] == 1 and not client.exists(source)
    assert service.compensate_redis_batch(saved.id, applied['operation_id'], database=0)['success_count'] == 1
    export = tmp_path / 'keys.ndjson'
    service.export_redis_keys(saved.id, [source], export, database=0)
    row = json.loads(export.read_text().splitlines()[1])
    assert base64.b64decode(row['key_base64']) == source and row['expires_at_ms'] is not None
    plan = service.preview_redis_batch(saved.id, [source], 'delete', {'backup': True}, database=0)
    applied = service.apply_redis_batch(saved.id, plan['plan_id'], database=0)
    assert applied['success_count'] == 1 and not client.exists(source)
    assert service.compensate_redis_batch(saved.id, applied['operation_id'], database=0)['success_count'] == 1
    assert client.get(source) == b'original'
    readonly = service.save_connection(replace(saved, id=uuid.uuid4().hex, read_only=True, password=client.connection_pool.connection_kwargs.get('password') or ''))
    plan = service.preview_redis_batch(readonly.id, [source], 'delete', database=0)
    assert not plan['writable']
    with pytest.raises(ValueError, match='read-only'):
        service.apply_redis_batch(readonly.id, plan['plan_id'], database=0)


def test_live_pubsub_export_retains_polled_binary_messages(redis_tools, tmp_path):
    service, saved, _client, prefix = redis_tools
    channel = prefix+b'channel:\xff'
    session = service.redis_subscribe(saved.id, [channel], database=0)['session_id']
    try:
        assert service.redis_publish(saved.id, channel, b'value:\x00\xff', database=0)['receivers'] >= 1
        messages = []
        deadline = time.monotonic()+3
        while not messages and time.monotonic() < deadline:
            messages.extend(service.redis_poll(session, timeout=.25)['messages'])
        assert messages[0]['channel'] == channel and messages[0]['data'] == b'value:\x00\xff'
        destination = tmp_path / 'messages.ndjson'
        result = service.redis_export_messages(session, destination)
        assert result['exported_count'] >= 1
        row = json.loads(destination.read_text().splitlines()[1])
        assert base64.b64decode(row['data_base64']) == b'value:\x00\xff'
    finally:
        assert service.redis_stop(session)['state'] == 'stopped'


def test_live_stream_pending_changes_only_on_explicit_ack(redis_tools):
    service, saved, client, prefix = redis_tools
    key = prefix+b'stream:\xff'
    identifier = service.redis_stream(saved.id, key, 'add', {'fields': {b'f:\xff': b'value:\x00'}}, database=0)['result']
    service.redis_stream(saved.id, key, 'groupcreate', {'group': 'group', 'id': '0'}, database=0)
    client.xreadgroup('group', 'consumer', {key: '>'})
    rows = service.redis_stream(saved.id, key, 'range', {}, database=0)['result']
    assert rows[0] == (identifier, {b'f:\xff': b'value:\x00'})
    assert service.redis_stream(saved.id, key, 'pending', {'group': 'group'}, database=0)['result']['pending'] == 1
    groups = service.redis_stream(saved.id, key, 'groups', {}, database=0)['result']
    assert groups[0]['name'] == b'group'
    assert service.redis_stream(saved.id, key, 'ack', {'group': 'group', 'ids': [identifier]}, database=0)['result'] == 1
    assert service.redis_stream(saved.id, key, 'pending', {'group': 'group'}, database=0)['result']['pending'] == 0


@pytest.mark.parametrize('mode', ['cluster', 'sentinel'])
def test_live_multi_node_routing_and_discovery(tools_service, expansion_config, mode):
    config = expansion_config.get('redis_'+mode)
    if not config:
        pytest.skip('Configure redis_'+mode+' with an actual isolated topology')
    connection = _PrivateConnection('Expansion '+mode, kind='Redis', redis_mode=mode,
                                    host=expansion_config.get('host', '127.0.0.1'), **config)
    saved = tools_service.save_connection(connection)
    prefix = ('baseskiff_topology_'+uuid.uuid4().hex+':').encode()
    adapter = adapter_for(connection)
    keys = []
    with adapter.session() as client:
        try:
            if mode == 'cluster':
                assert len(client.get_primaries()) >= 3
                owners = set()
                for index in range(1000):
                    key = prefix+str(index).encode()
                    owner = client.get_node_from_key(key).name
                    if owner not in owners:
                        keys.append(key)
                        owners.add(owner)
                    if len(owners) == 3:
                        break
                assert len(owners) == 3
            else:
                keys = [prefix+b'primary']
            for key in keys:
                client.set(key, b'routed value')
                value = tools_service.read_redis_key(saved.id, key, database=0)
                assert value.value in ('routed value', b'routed value')
            topology = tools_service.redis_topology(saved.id, database=0)
            assert topology['mode'] == mode and not topology['errors']
            if mode == 'cluster':
                page = tools_service.search_redis_keys(saved.id, prefix.decode(), database=0)
                found = {item.name.encode() if isinstance(item.name, str) else item.name for item in page.keys}
                for _ in range(100):
                    if page.continuation is None:
                        break
                    page = tools_service.search_redis_keys(saved.id, prefix.decode(), database=0, continuation=page.continuation)
                    found.update(item.name.encode() if isinstance(item.name, str) else item.name for item in page.keys)
                assert found == set(keys)
                assert tools_service.list_redis_databases(saved.id).databases[0].index == 0
                with pytest.raises(ValueError, match='DB0'):
                    tools_service.read_redis_key(saved.id, keys[0], database=1)
            else:
                assert topology['master']
        finally:
            for key in keys:
                client.delete(key)


@pytest.fixture(params=['SQLite', 'PostgreSQL', 'MySQL', 'Oracle'])
def sql_tools(request, tools_service, expansion_config, tmp_path):
    kind = request.param
    if kind == 'SQLite':
        connection = _PrivateConnection('Expansion SQLite', path=str(tmp_path/'tools.sqlite'))
        import sqlite3
        sqlite3.connect(connection.path).close()
    else:
        config = expansion_config.get(kind.lower())
        if not config:
            pytest.skip(kind+' is not configured')
        connection = _PrivateConnection('Expansion '+kind, kind=kind, host=expansion_config.get('host', '127.0.0.1'), **config)
    saved = tools_service.save_connection(connection)
    name = 'bst_' + uuid.uuid4().hex[:16]
    def quote(identifier):
        return ('`'+identifier+'`') if kind == 'MySQL' else ('"'+identifier+'"')
    table = quote(name)
    adapter = SQLAdapter(connection)
    adapter.execute(f'CREATE TABLE {table} (id INT PRIMARY KEY, name VARCHAR(120))')
    try:
        yield tools_service, saved, connection, name, table, quote
    finally:
        tools_service.sql_sessions.close_all()
        adapter.execute(f'DROP TABLE {table}')


def test_live_sql_manual_transaction_isolation_savepoint_and_readonly(sql_tools):
    service, saved, connection, name, table, quote = sql_tools
    identifier = service.sql_session_open(saved.id)['session_id']
    bind = ':1, :2' if connection.kind == 'Oracle' else '%s, %s' if connection.kind in {'PostgreSQL', 'MySQL'} else '?, ?'
    statement = f'INSERT INTO {table} (id,name) VALUES ({bind})'
    def count():
        return next(iter(service.execute(saved.id, f'SELECT COUNT(*) AS total FROM {table}').rows[0].values()))
    assert service.sql_session_begin(identifier)['state'] == 'active'
    service.sql_session_execute(identifier, statement, [1, 'bound value'])
    assert count() == 0
    service.sql_session_savepoint(identifier, 'tools_savepoint')
    service.sql_session_execute(identifier, statement, [2, 'rolled back to savepoint'])
    service.sql_session_rollback_to(identifier, 'tools_savepoint')
    assert service.sql_session_commit(identifier)['state'] == 'idle'
    assert count() == 1
    service.sql_session_begin(identifier)
    service.sql_session_execute(identifier, statement, [3, 'rolled back'])
    service.sql_session_rollback(identifier)
    assert count() == 1
    service.sql_session_close(identifier)
    readonly = service.save_connection(replace(connection, id=uuid.uuid4().hex, read_only=True))
    identifier = service.sql_session_open(readonly.id)['session_id']
    service.sql_session_begin(identifier)
    with pytest.raises(Exception):
        service.sql_session_execute(identifier, statement, [4, 'blocked'])
    service.sql_session_rollback(identifier)
    service.sql_session_close(identifier)
    assert count() == 1


def test_live_grid_conflict_and_csv_batches_are_atomic(sql_tools, tmp_path):
    from baseskiff.data_transfer import import_csv

    service, saved, connection, name, _, _quote = sql_tools
    fields = SQLAdapter(connection).get_schema(name)
    row_id, row_name = (column.name for column in fields)
    original = {row_id: 1, row_name: 'Original'}
    service.insert_row(saved.id, name, original)
    service.update_row(saved.id, name, {row_id: 1}, {row_name: 'Other client'})
    with pytest.raises(ValueError, match='changed or was deleted'):
        service.apply_grid_changes(
            saved.id, name, updates=[({row_id: 1}, {row_name: 'Local draft'})], originals=[original],
        )
    assert service.fetch_rows(saved.id, name).rows == [{row_id: 1, row_name: 'Other client'}]

    source = tmp_path / 'records.csv'
    source.write_text('id,name\n2,Bob\n3,Alice\n1,Duplicate\n', encoding='utf-8')
    adapter = SQLAdapter(connection)
    with pytest.raises(ValueError, match='CSV line 4'):
        import_csv(adapter, source, table=name, mapping={0: row_id, 1: row_name}, batch_size=2)
    assert service.fetch_rows(saved.id, name).rows == [{row_id: 1, row_name: 'Other client'}]
    source.write_text('id,name\n2,Bob\n3,Alice\n4,Cara\n', encoding='utf-8')
    assert import_csv(adapter, source, table=name, mapping={0: row_id, 1: row_name}, batch_size=2).affected == 3
    assert len(service.fetch_rows(saved.id, name).rows) == 4


def test_live_sql_catalog_view_and_trigger_definition(sql_tools):
    service, saved, connection, name, table, quote = sql_tools
    adapter = SQLAdapter(connection)
    view, trigger, function = name+'_v', name+'_t', name+'_f'
    objects = []
    try:
        adapter.execute(f'CREATE VIEW {quote(view)} AS SELECT id,name FROM {table}')
        objects.append(('VIEW', view))
        if connection.kind == 'PostgreSQL':
            adapter.execute(f'CREATE FUNCTION {quote(function)}() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RETURN NEW; END$$')
            objects.append(('FUNCTION', function))
            adapter.execute(f'CREATE TRIGGER {quote(trigger)} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {quote(function)}()')
        elif connection.kind == 'MySQL':
            adapter.execute(f'CREATE TRIGGER {quote(trigger)} BEFORE INSERT ON {table} FOR EACH ROW SET NEW.name=NEW.name')
        elif connection.kind == 'Oracle':
            adapter.execute(f'CREATE TRIGGER {quote(trigger)} BEFORE INSERT ON {table} FOR EACH ROW BEGIN :NEW.name := :NEW.name; END;')
        else:
            adapter.execute(f'CREATE TRIGGER {quote(trigger)} AFTER INSERT ON {table} BEGIN UPDATE {table} SET name=name WHERE id=NEW.id; END')
        objects.append(('TRIGGER', trigger))
        rows = service.catalog_objects(saved.id, ['table', 'view', 'trigger'])['rows']
        assert any(row['name'] == view and row['kind'] == 'view' for row in rows)
        assert any(row['name'] == trigger and row['kind'] == 'trigger' for row in rows)
        definition = service.catalog_definition(saved.id, 'view', view)
        assert definition['available'] and name in str(definition['sql'])
        definition = service.catalog_definition(saved.id, 'trigger', trigger)
        assert definition['available'] and name in str(definition['sql'])
    finally:
        for kind, object_name in reversed(objects):
            suffix = ' ON '+table if kind == 'TRIGGER' and connection.kind == 'PostgreSQL' else '()' if kind == 'FUNCTION' else ''
            adapter.execute(f'DROP {kind} {quote(object_name)}{suffix}')
