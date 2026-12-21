"""Headless Redis operations, using real redis-py WATCH semantics in fakeredis."""
import base64
import json
import os
from contextlib import contextmanager

import fakeredis
import pytest

from baseskiff import redis_operations as ops
from baseskiff.adapters import RedisAdapter
from baseskiff.cancellation import CancellationToken
from baseskiff.models import Connection


@pytest.fixture
def backend(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=False)
    adapter = RedisAdapter(Connection('Operations', kind='Redis'))
    @contextmanager
    def session():
        yield client
    monkeypatch.setattr(adapter, 'session', session)
    yield adapter, client, ops.PlanRegistry()
    client.close()


def test_analysis_literal_prefix_and_permission_gaps(backend):
    adapter, client, _ = backend
    client.set(b'a*:one', b'123')
    client.set(b'ax:two', b'other')
    result = ops.analyze(adapter, prefix='a*', limit=10)
    assert [item['key'] for item in result['items']] == [b'a*:one']
    assert result['items'][0]['length'] == 3
    assert result['items'][0]['memory_bytes'] is None  # fakeredis lacks MEMORY USAGE
    assert result['errors']
    assert result['sampled'] and result['complete']


def test_frozen_plan_rejects_changed_source_and_rename_conflict(backend):
    adapter, client, plans = backend
    client.mset({b'one': b'1', b'two': b'2'})
    preview = ops.preview(adapter, plans, ['one'], 'rename', {'targets': ['two']}, scope='db0')
    assert preview['items'][0]['conflict']
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert result['failed_count'] == 1 and client.get('two') == b'2'
    preview = ops.preview(adapter, plans, ['one'], 'ttl', {'seconds': 30}, scope='db0')
    client.set('one', 'changed')
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert result['failed_count'] == 1 and client.ttl('one') == -1


def test_ttl_compensation_and_concurrent_write_guard(backend):
    adapter, client, plans = backend
    client.set('one', '1', px=60000)
    preview = ops.preview(adapter, plans, ['one'], 'ttl', {'seconds': None}, scope='db0')
    applied = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert applied['success_count'] == 1 and client.ttl('one') == -1
    undone = ops.compensate(adapter, plans, applied['operation_id'], scope='db0')
    assert undone['success_count'] == 1 and 0 < client.pttl('one') <= 60000
    preview = ops.preview(adapter, plans, ['one'], 'rename', {'targets': ['renamed']}, scope='db0')
    applied = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    client.set('renamed', 'external')
    undone = ops.compensate(adapter, plans, applied['operation_id'], scope='db0')
    assert undone['failed_count'] == 1 and not client.exists('one')


def test_cancel_and_scope_prevent_writes(backend):
    adapter, client, plans = backend
    client.set('one', '1')
    preview = ops.preview(adapter, plans, ['one'], 'delete', {}, scope='db0')
    with pytest.raises(ValueError, match='scope'):
        ops.apply(adapter, plans, preview['plan_id'], scope='db1')
    token = CancellationToken()
    token.cancel()
    applied = ops.apply(adapter, plans, preview['plan_id'], scope='db0', cancel_token=token)
    assert applied['cancelled'] and applied['unexecuted_count'] == 1 and client.exists('one')


def test_delete_backup_and_binary_export(backend, tmp_path):
    adapter, client, plans = backend
    client.set(b'key:\xff', b'\x00\xff', px=60000)
    destination = tmp_path / 'keys.ndjson'
    exported = ops.export_keys(adapter, [b'key:\xff'], destination, scope='db0')
    assert exported['exported_count'] == 1
    lines = [json.loads(line) for line in destination.read_text().splitlines()]
    assert base64.b64decode(lines[1]['key_base64']) == b'key:\xff'
    if os.name != 'nt':
        assert destination.stat().st_mode & 0o777 == 0o600
    preview = ops.preview(adapter, plans, [b'key:\xff'], 'delete', {'backup': True}, scope='db0')
    applied = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert applied['undo_available'] and not client.exists(b'key:\xff')
    restored = ops.compensate(adapter, plans, applied['operation_id'], scope='db0')
    assert restored['success_count'] == 1 and client.get(b'key:\xff') == b'\x00\xff'


def test_readonly_and_bounds(backend):
    adapter, client, plans = backend
    adapter.connection.read_only = True
    client.set('one', '1')
    preview = ops.preview(adapter, plans, ['one'], 'delete', {}, scope='db0')
    assert not preview['writable']
    with pytest.raises(ValueError, match='read.only'):
        ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    with pytest.raises(ValueError):
        ops.preview(adapter, plans, ['one'], 'ttl', {'seconds': 0}, scope='db0')
    with pytest.raises(ValueError):
        ops.analyze(adapter, limit=501)
    with pytest.raises(ValueError):
        ops.analyze(adapter, sample_size=0)  # SAMPLES 0 is an unbounded traversal.


def test_scan_overshoot_is_retained_for_next_batch(backend, monkeypatch):
    adapter, client, _ = backend
    client.mset({f'k{i}': 'v' for i in range(8)})
    monkeypatch.setattr(client, 'scan', lambda **kwargs: (0, [f'k{i}'.encode() for i in range(8)]))
    first = ops.analyze(adapter, limit=5)
    assert len(first['items']) == 5 and not first['complete']
    second = ops.analyze(adapter, limit=5, cursor=first['cursor'])
    assert second['complete'] and len(second['items']) == 3
    assert len({item['key'] for item in first['items'] + second['items']}) == 8


def test_overview_acl_errors_are_independent_and_redacted(backend, monkeypatch):
    adapter, client, _ = backend
    adapter.connection.password = 'secret-test-value'
    def info(section):
        if section == 'memory':
            raise RuntimeError('NOPERM secret-test-value')
        return {'section': section}
    monkeypatch.setattr(client, 'info', info)
    result = ops.overview(adapter)
    assert result['sections']['replication']['section'] == 'replication'
    assert result['errors']['memory'] == 'NOPERM [redacted]'
    assert 'slowlog' in result['errors']


def test_analysis_type_permission_error_keeps_scan_identity(backend, monkeypatch):
    import redis
    adapter, client, _ = backend
    client.set('one', '1')
    original = client.execute_command
    def execute(*args, **kwargs):
        if args[0] == 'TYPE':
            raise redis.ResponseError('NOPERM TYPE')
        return original(*args, **kwargs)
    monkeypatch.setattr(client, 'execute_command', execute)
    result = ops.analyze(adapter)
    assert result['items'][0]['key'] == b'one'
    assert result['items'][0]['kind'] == 'unknown'
    assert result['errors']['type'] == 'NOPERM TYPE'


def test_export_cancellation_preserves_existing_file(backend, tmp_path):
    adapter, client, _ = backend
    client.set('one', '1')
    destination = tmp_path / 'existing.ndjson'
    destination.write_text('previous backup')
    token = CancellationToken()
    token.cancel()
    with pytest.raises(RuntimeError, match='cancelled'):
        ops.export_keys(adapter, ['one'], destination, scope='db0', cancel_token=token)
    assert destination.read_text() == 'previous backup'
    assert list(tmp_path.iterdir()) == [destination]


def test_rename_explicit_pairs_and_replay_rejected(backend):
    adapter, client, plans = backend
    client.set('one', '1')
    preview = ops.preview(adapter, plans, ['one'], 'rename', {'targets': [['one', 'two']]}, scope='db0')
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert result['success_count'] == 1 and client.get('two') == b'1'
    with pytest.raises(ValueError, match='already'):
        ops.apply(adapter, plans, preview['plan_id'], scope='db0')


def test_service_scope_worker_registry_and_per_key_history(tmp_path, monkeypatch):
    from baseskiff.native.worker import SERVICE_METHODS
    from baseskiff.service import DatabaseService
    server = fakeredis.FakeServer()
    @contextmanager
    def session(adapter):
        with fakeredis.FakeRedis(server=server, db=int(adapter.connection.database or 0)) as client:
            yield client
    monkeypatch.setattr(RedisAdapter, 'session', session)
    service = DatabaseService(tmp_path)
    saved = service.save_connection(Connection('Ops', kind='Redis'))
    with fakeredis.FakeRedis(server=server) as client:
        client.mset({'one': '1', 'two': '2'})
    preview = service.preview_redis_batch(saved.id, ['one', 'two'], 'ttl', {'seconds': 60}, database=0)
    with pytest.raises(ValueError, match='scope'):
        service.apply_redis_batch(saved.id, preview['plan_id'], database=1)
    result = service.apply_redis_batch(saved.id, preview['plan_id'], database=0)
    assert result['success_count'] == 2
    history = service.list_history()
    assert sum(entry.query.startswith('REDIS BATCH TTL') and entry.success for entry in history) == 2
    assert all(name in SERVICE_METHODS for name in ('redis_overview', 'analyze_redis_keys',
               'preview_redis_batch', 'apply_redis_batch', 'compensate_redis_batch', 'export_redis_keys'))


def test_ssh_endpoint_lifetime_wraps_full_operation(monkeypatch):
    import baseskiff.ssh
    from baseskiff.adapters import SSHAdapter
    active = []
    endpoint = object()
    @contextmanager
    def ssh_endpoint(connection):
        active.append(endpoint)
        try:
            yield endpoint
        finally:
            active.pop()
    @contextmanager
    def session(adapter):
        assert adapter.endpoint is endpoint and active == [endpoint]
        with fakeredis.FakeRedis() as client:
            yield client
        assert active == [endpoint]
    monkeypatch.setattr(baseskiff.ssh, 'ssh_endpoint', ssh_endpoint)
    monkeypatch.setattr(RedisAdapter, 'session', session)
    result = ops.analyze(SSHAdapter(Connection('SSH', kind='Redis', ssh_enabled=True)))
    assert result['complete'] and not active


def test_unlink_legacy_fallback_and_no_delete_recovery_without_backup(backend, monkeypatch):
    import redis
    adapter, client, plans = backend
    client.set('one', '1')
    preview = ops.preview(adapter, plans, ['one'], 'delete', scope='db0')
    original = client.execute_command
    def execute(*args, **kwargs):
        if args == ('UNLINK',):
            raise redis.ResponseError("unknown command 'UNLINK'")
        return original(*args, **kwargs)
    monkeypatch.setattr(client, 'execute_command', execute)
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert result['success_count'] == 1 and not result['undo_available']
    assert result['items'][0]['delete_mode'].startswith('DEL')
    restored = ops.compensate(adapter, plans, preview['plan_id'], scope='db0')
    assert restored['failed_count'] == 1 and not client.exists('one')


def test_concurrent_write_between_watch_and_exec_is_not_overwritten(backend, monkeypatch):
    adapter, client, plans = backend
    client.set('one', '1')
    preview = ops.preview(adapter, plans, ['one'], 'ttl', {'seconds': 60}, scope='db0')
    original_pipeline = client.pipeline
    def pipeline(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        execute = pipe.execute
        def changed_execute(*args, **kwargs):
            client.set('one', 'external')
            return execute(*args, **kwargs)
        monkeypatch.setattr(pipe, 'execute', changed_execute)
        return pipe
    monkeypatch.setattr(client, 'pipeline', pipeline)
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert result['failed_count'] == 1
    assert client.get('one') == b'external' and client.pttl('one') == -1


def fail_one_exec(client, monkeypatch, error, *, commit_first=False, skip=0):
    original_pipeline = client.pipeline
    attempts = []
    def pipeline(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        execute = pipe.execute
        def interrupted_execute(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == skip + 1:
                if commit_first:
                    execute(*args, **kwargs)
                raise error
            return execute(*args, **kwargs)
        monkeypatch.setattr(pipe, 'execute', interrupted_execute)
        return pipe
    monkeypatch.setattr(client, 'pipeline', pipeline)
    return attempts


@pytest.mark.parametrize('exception', ['connection', 'timeout', 'os'])
def test_lost_exec_ack_is_unknown_and_stops_remaining_keys(backend, monkeypatch, exception):
    import redis
    adapter, client, plans = backend
    client.mset({'one': '1', 'two': '2', 'three': '3'})
    preview = ops.preview(adapter, plans, ['one', 'two', 'three'], 'ttl', {'seconds': 60}, scope='db0')
    error = {'connection': redis.ConnectionError, 'timeout': redis.TimeoutError, 'os': OSError}[exception]('reply lost')
    attempts = fail_one_exec(client, monkeypatch, error, commit_first=True)
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert [item['status'] for item in result['items']] == ['unknown', 'unexecuted', 'unexecuted']
    assert result['unknown_count'] == 1 and result['failed_count'] == 0
    assert result['unexecuted_count'] == 2 and not result['undo_available']
    assert len(attempts) == 1  # Never retry the ambiguous mutation.
    assert client.ttl('one') > 0 and client.ttl('two') == -1 and client.ttl('three') == -1
    with pytest.raises(ValueError, match='already'):
        ops.apply(adapter, plans, preview['plan_id'], scope='db0')


def test_known_exec_rejection_is_failed_and_other_keys_can_continue(backend, monkeypatch):
    import redis
    adapter, client, plans = backend
    client.mset({'one': '1', 'two': '2'})
    preview = ops.preview(adapter, plans, ['one', 'two'], 'ttl', {'seconds': 60}, scope='db0')
    attempts = fail_one_exec(client, monkeypatch, redis.ResponseError('NOPERM'))
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert [item['status'] for item in result['items']] == ['failed', 'success']
    assert result['unknown_count'] == 0 and len(attempts) == 2
    assert client.ttl('one') == -1 and client.ttl('two') > 0


def test_only_confirmed_successes_are_compensated_after_unknown_exec(backend, monkeypatch):
    import redis
    adapter, client, plans = backend
    client.mset({'one': '1', 'two': '2', 'three': '3'})
    preview = ops.preview(adapter, plans, ['one', 'two', 'three'], 'ttl', {'seconds': 60}, scope='db0')
    fail_one_exec(client, monkeypatch, redis.ConnectionError('reply lost'), commit_first=True, skip=1)
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert [item['status'] for item in result['items']] == ['success', 'unknown', 'unexecuted']
    assert result['undo_available']
    restored = ops.compensate(adapter, plans, result['operation_id'], scope='db0')
    assert [item['key'] for item in restored['items']] == [b'one']
    assert client.ttl('one') == -1 and client.ttl('two') > 0 and client.ttl('three') == -1


def test_compensation_lost_ack_stops_and_cannot_be_replayed(backend, monkeypatch):
    import redis
    adapter, client, plans = backend
    client.mset({'one': '1', 'two': '2', 'three': '3'})
    preview = ops.preview(adapter, plans, ['one', 'two', 'three'], 'ttl', {'seconds': 60}, scope='db0')
    applied = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    attempts = fail_one_exec(client, monkeypatch, redis.ConnectionError('reply lost'), commit_first=True)
    result = ops.compensate(adapter, plans, applied['operation_id'], scope='db0')
    assert [item['status'] for item in result['items']] == ['unknown', 'unexecuted', 'unexecuted']
    assert result['unknown_count'] == 1 and not result['undo_available']
    assert len(attempts) == 1
    assert client.ttl('one') == -1 and client.ttl('two') > 0
    with pytest.raises(ValueError, match='eligible'):
        ops.compensate(adapter, plans, applied['operation_id'], scope='db0')


def test_preview_registry_caps_total_snapshots_and_reclaims_expired_bytes(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ops.time, 'time', lambda: now[0])
    monkeypatch.setattr(ops.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(ops, 'MAX_REGISTRY_BYTES', 5)
    registry = ops.PlanRegistry(ttl=10)
    def plan(data):
        return {'scope': 'db0', 'items': [{'before': {'dump': data}}]}
    identifier = registry.add(plan(b'123'))
    with pytest.raises(ValueError, match='snapshot'):
        registry.add(plan(b'456'))
    assert list(registry.handles) == [identifier]
    registry.add(plan(b'45'))
    now[0] += 11
    registry.add(plan(b'12345'))
    assert len(registry.handles) == 1


def test_redis_py_watch_error_wrapping_transport_loss_is_unknown(backend, monkeypatch):
    import redis
    adapter, client, plans = backend
    client.mset({'one': '1', 'two': '2'})
    preview = ops.preview(adapter, plans, ['one', 'two'], 'ttl', {'seconds': 60}, scope='db0')
    try:
        try:
            raise redis.ConnectionError('lost EXEC reply')
        except redis.ConnectionError:
            raise redis.WatchError('A ConnectionError occurred while watching one or more keys')
    except redis.WatchError as error:
        wrapped = error
    attempts = fail_one_exec(client, monkeypatch, wrapped, commit_first=True)
    result = ops.apply(adapter, plans, preview['plan_id'], scope='db0')
    assert [item['status'] for item in result['items']] == ['unknown', 'unexecuted']
    assert len(attempts) == 1 and client.ttl('one') > 0 and client.ttl('two') == -1


def test_preview_deadline_uses_monotonic_clock_not_wall_time(monkeypatch):
    wall = [1000.0]
    elapsed = [10.0]
    monkeypatch.setattr(ops.time, 'time', lambda: wall[0])
    monkeypatch.setattr(ops.time, 'monotonic', lambda: elapsed[0])
    registry = ops.PlanRegistry(ttl=15)
    identifier = registry.add({'scope': 'db0', 'items': []})
    wall[0] = 1_000_000
    assert registry.get(identifier, 'db0')['expires_at'] == 1015
    wall[0] = -1000
    elapsed[0] += 16
    with pytest.raises(ValueError, match='expired'):
        registry.get(identifier, 'db0')


def test_global_snapshot_budget_keeps_expired_but_running_plans(monkeypatch):
    elapsed = [10.0]
    monkeypatch.setattr(ops.time, 'monotonic', lambda: elapsed[0])
    monkeypatch.setattr(ops, 'MAX_REGISTRY_BYTES', 5)
    registry = ops.PlanRegistry(ttl=1)
    identifier = registry.add({'scope': 'db0', 'state': 'executing', 'items': [{'before': {'dump': b'12345'}}]})
    elapsed[0] += 2
    with pytest.raises(ValueError, match='snapshot'):
        registry.add({'scope': 'db0', 'items': [{'before': {'dump': b'1'}}]})
    registry.handles[identifier]['state'] = 'finished'
    registry.add({'scope': 'db0', 'items': [{'before': {'dump': b'1'}}]})
    assert identifier not in registry.handles


def test_analysis_cluster_uses_per_primary_scan_and_continuation():
    from contextlib import contextmanager
    from types import SimpleNamespace

    from baseskiff.models import Connection
    from baseskiff.redis_topology import RedisRoutingConfig
    nodes = [SimpleNamespace(name='first'),SimpleNamespace(name='second')]
    calls = []
    class Node:
        def __init__(self,name):
            self.name = name
        def scan(self,**kwargs):
            calls.append(self.name)
            return 0, [b'a',b'b',b'c'] if self.name == 'first' else [b'c',b'd']
    class Client:
        def scan(self,*args,**kwargs):
            pytest.fail('RedisCluster.scan does not provide the standalone cursor contract')
        def get_primaries(self):
            return nodes
        def get_redis_connection(self,node):
            return Node(node.name)
        def type(self,key):
            return b'string'
        def pttl(self,key):
            return -1
        def memory_usage(self,key,samples=5):
            return 12
        def strlen(self,key):
            return 1
    @contextmanager
    def session():
        yield Client()
    adapter = SimpleNamespace(connection=Connection('cluster',kind='Redis'),config=RedisRoutingConfig(mode='cluster'),session=session)
    first = ops.analyze(adapter,limit=2)
    second = ops.analyze(adapter,limit=2,cursor=first['cursor'])
    assert {row['key'] for row in first['items']+second['items']} == {b'a',b'b',b'c',b'd'}
    assert second['complete']
    assert calls == ['first','second']
    assert all(row['memory_bytes'] == 12 for row in first['items']+second['items'])
