from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from baseskiff.models import Connection
from baseskiff.redis_topology import (
    RedisRoutingConfig,
    RoutingRedisAdapter,
    inspect_topology,
    scan_cluster_keys,
)


def test_cluster_uses_actual_cluster_driver_and_rejects_other_db(monkeypatch):
    import redis.cluster
    calls = []
    class Client:
        def __init__(self, **options):
            calls.append(options)
        def close(self):
            calls.append('closed')
    monkeypatch.setattr(redis.cluster, 'RedisCluster', Client)
    connection = Connection('Cluster', kind='Redis', database='0', password='data-secret')
    config = RedisRoutingConfig(mode='cluster', seed_nodes=(('node', 6379),))
    with RoutingRedisAdapter(connection, config).session():
        assert calls[0]['startup_nodes'][0].host == 'node'
        assert calls[0]['password'] == 'data-secret'
    assert calls[-1] == 'closed'
    connection.database = '1'
    with pytest.raises(ValueError, match='DB0'):
        with RoutingRedisAdapter(connection, config).session():
            pass


def test_sentinel_credentials_are_separate_and_not_repr(monkeypatch):
    import redis.sentinel
    calls = []
    class Client:
        def close(self):
            calls.append('closed')
    class Sentinel:
        def __init__(self, nodes, **options):
            calls.append(options)
            self.sentinels = []
        def master_for(self, name, **options):
            calls.append((name, options))
            return Client()
    monkeypatch.setattr(redis.sentinel, 'Sentinel', Sentinel)
    config = RedisRoutingConfig(mode='sentinel', seed_nodes=(('sentinel', 26379),),
                               sentinel_master='main', sentinel_username='sentinel-user',
                               sentinel_password='sentinel-secret')
    assert 'sentinel-secret' not in repr(config)
    connection = Connection('Sentinel', kind='Redis', username='data-user', password='data-secret')
    with RoutingRedisAdapter(connection, config).session():
        pass
    assert calls[0]['sentinel_kwargs']['password'] == 'sentinel-secret'
    assert calls[1][1]['password'] == 'data-secret'


def test_ssh_multi_node_requires_explicit_reachability():
    connection = Connection('SSH cluster', kind='Redis', ssh_enabled=True)
    with pytest.raises(ValueError, match='SSH'):
        with RoutingRedisAdapter(connection, RedisRoutingConfig(mode='cluster')).session():
            pass


def test_cluster_scan_visits_all_primaries_deduplicates_and_retains_overflow():
    nodes = [SimpleNamespace(name='a', host='a', port=6379), SimpleNamespace(name='b', host='b', port=6379)]
    class NodeClient:
        def __init__(self, name):
            self.name = name
        def scan(self, **options):
            assert options['match'] == b'a\\**'
            return (0, [b'a*1', b'a*2', b'a*3']) if self.name == 'a' else (0, [b'a*3', b'a*4'])
    class Cluster:
        def get_primaries(self):
            return nodes
        def get_redis_connection(self, node):
            return NodeClient(node.name)
        def type(self, key):
            return b'string'
    adapter = SimpleNamespace(config=RedisRoutingConfig(mode='cluster'), connection=Connection('Cluster', kind='Redis'))
    @contextmanager
    def session():
        yield Cluster()
    adapter.session = session
    first = scan_cluster_keys(adapter, prefix='a*', limit=2)
    second = scan_cluster_keys(adapter, prefix='a*', limit=2, continuation=first['continuation'])
    assert {item['key'] for item in first['items'] + second['items']} == {b'a*1', b'a*2', b'a*3', b'a*4'}
    assert second['complete'] and not second['completeness_unknown']
    nodes.pop()
    changed = scan_cluster_keys(adapter, prefix='a*', limit=2, continuation=first['continuation'])
    assert changed['completeness_unknown']


def test_routing_config_rejects_invalid_modes_and_ports():
    with pytest.raises(ValueError):
        RedisRoutingConfig(mode='unknown')
    with pytest.raises(ValueError):
        RedisRoutingConfig(mode='sentinel', seed_nodes=(('node', 0),), sentinel_master='main')


def test_cluster_constructor_failure_redacts_password(monkeypatch):
    import redis.cluster
    def fail(**options):
        raise RuntimeError('AUTH rejected data-secret')
    monkeypatch.setattr(redis.cluster, 'RedisCluster', fail)
    adapter = RoutingRedisAdapter(Connection('Cluster', kind='Redis', password='data-secret'), RedisRoutingConfig(mode='cluster'))
    with pytest.raises(RuntimeError) as captured:
        with adapter.session():
            pass
    assert 'data-secret' not in str(captured.value)


def test_standalone_topology_uses_ssh_operation_context(monkeypatch):
    import baseskiff.ssh
    from baseskiff.adapters import RedisAdapter, SSHAdapter
    endpoint = object()
    @contextmanager
    def ssh_endpoint(connection):
        yield endpoint
    @contextmanager
    def session(adapter):
        assert adapter.endpoint is endpoint
        yield SimpleNamespace(info=lambda section: {'role': 'master'})
    monkeypatch.setattr(baseskiff.ssh, 'ssh_endpoint', ssh_endpoint)
    monkeypatch.setattr(RedisAdapter, 'session', session)
    adapter = SSHAdapter(Connection('SSH', kind='Redis', ssh_enabled=True))
    assert inspect_topology(adapter)['replication']['role'] == 'master'


@pytest.mark.parametrize('failure', ['node-scan', 'type', 'topology-change'])
def test_sidebar_cluster_search_never_hides_scan_failure_or_unknown_completeness(monkeypatch, failure):
    adapter = RoutingRedisAdapter(Connection('Cluster', kind='Redis', password='data-secret'),
                                  RedisRoutingConfig(mode='cluster'))
    nodes = [SimpleNamespace(name='a')]
    reads = []
    class Cluster:
        def get_primaries(self):
            reads.append(1)
            return nodes if len(reads) == 1 or failure != 'topology-change' else [SimpleNamespace(name='replacement')]
        def get_redis_connection(self, node):
            return self
        def scan(self, **kwargs):
            if failure == 'node-scan':
                raise RuntimeError('NOPERM data-secret')
            return 0, [b'known']
        def type(self, key):
            if failure == 'type':
                raise RuntimeError('NOPERM TYPE data-secret')
            return b'string'
    @contextmanager
    def session():
        yield Cluster()
    monkeypatch.setattr(adapter, 'session', session)
    with pytest.raises(RuntimeError, match='incomplete|unknown') as captured:
        adapter.search_keys()
    assert 'data-secret' not in str(captured.value)
    assert 'Refresh' in str(captured.value)


def test_sidebar_cluster_continuation_rejects_prior_unknown_scan(monkeypatch):
    import baseskiff.redis_topology as topology
    adapter = RoutingRedisAdapter(Connection('Cluster', kind='Redis'), RedisRoutingConfig(mode='cluster'))
    monkeypatch.setattr(topology, 'scan_cluster_keys', lambda *args, **kwargs: {
        'items': [{'key': b'known', 'kind': 'string'}], 'complete': True,
        'continuation': None, 'completeness_unknown': True, 'errors': {}})
    with pytest.raises(RuntimeError, match='unknown'):
        adapter.search_keys(continuation={'completeness_unknown': True})
