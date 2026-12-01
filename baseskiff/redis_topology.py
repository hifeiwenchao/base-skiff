"""Real Redis Cluster/Sentinel routing plus bounded per-primary discovery.

Multi-node SSH is rejected until every advertised node has an explicit reachable
mapping. A single local forward is never represented as full-topology routing.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field

from .adapters import RedisAdapter, _redis_decode, _redis_kind
from .models import RedisDatabaseInfo, RedisDatabaseList, RedisKeyPage, TableInfo
from .redis_operations import _bytes, _error
from .redis_operations import session as redis_session


def _routing_error(error, adapter):
    message = _error(error, adapter)
    secret = getattr(getattr(adapter, 'config', None), 'sentinel_password', '')
    return message.replace(secret, '[redacted]') if secret else message


@dataclass(frozen=True)
class RedisRoutingConfig:
    mode: str = 'standalone'
    seed_nodes: tuple = ()
    sentinel_master: str = ''
    sentinel_username: str = ''
    sentinel_password: str = field(default='', repr=False)
    sentinel_ssl: bool = False

    def __post_init__(self):
        if self.mode not in {'standalone', 'cluster', 'sentinel'}:
            raise ValueError('Redis mode must be standalone, cluster or sentinel.')
        if len(self.seed_nodes) > 64:
            raise ValueError('At most 64 seed nodes are supported.')
        for host, port in self.seed_nodes:
            if not isinstance(host, str) or not host or isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError('Every seed requires a host and a valid port.')
        if self.mode == 'sentinel' and (not self.sentinel_master or not self.seed_nodes):
            raise ValueError('Sentinel requires seed addresses and a master service name.')


class RoutingRedisAdapter(RedisAdapter):
    def __init__(self, connection, config=None):
        super().__init__(connection)
        self.config = config or RedisRoutingConfig()

    @contextmanager
    def session(self, *, database=None):
        c = self.connection
        index = int((c.database or 0) if database is None else database)
        if self.config.mode == 'standalone':
            with super().session(database=index) as client:
                yield client
            return
        if c.ssh_enabled:
            raise ValueError('SSH multi-node routing requires explicit reachability for all advertised nodes; a single tunnel is insufficient.')
        if self.config.mode == 'cluster' and index != 0:
            raise ValueError('Redis Cluster supports DB0 only.')
        from redis.backoff import NoBackoff
        from redis.retry import Retry
        options = dict(username=c.username or None, password=c.password or None,
                       ssl=c.ssl, protocol=2, decode_responses=False,
                       socket_connect_timeout=8, socket_timeout=float(c.query_timeout),
                       retry=Retry(NoBackoff(), 0))
        manager = client = None
        try:
            if self.config.mode == 'cluster':
                from redis.cluster import ClusterNode, RedisCluster
                seeds = self.config.seed_nodes or ((c.host, c.port or 6379),)
                client = RedisCluster(startup_nodes=[ClusterNode(host, port) for host, port in seeds],
                                      **options)
            else:
                from redis.sentinel import Sentinel
                manager = Sentinel(self.config.seed_nodes,
                                   sentinel_kwargs=dict(username=self.config.sentinel_username or None,
                                                        password=self.config.sentinel_password or None,
                                                        ssl=self.config.sentinel_ssl,
                                                        socket_connect_timeout=8, socket_timeout=float(c.query_timeout),
                                                        decode_responses=False, protocol=2),
                                   socket_connect_timeout=8, socket_timeout=float(c.query_timeout))
                client = manager.master_for(self.config.sentinel_master, db=index, **options)
            yield client
        except Exception as error:
            error.args = (_routing_error(error, self),)
            raise
        finally:
            if client is not None:
                client.close()
            if manager is not None:
                for sentinel in manager.sentinels:
                    sentinel.close()

    def list_databases(self):
        if self.config.mode == 'cluster':
            return RedisDatabaseList([RedisDatabaseInfo(0, None)], complete=True)
        return super().list_databases()

    def search_keys(self, text='', mode='prefix', limit=500, *, continuation=None):
        if self.config.mode != 'cluster':
            return super().search_keys(text, mode, limit, continuation=continuation)
        if mode == 'exact':
            with self.session() as client:
                return RedisKeyPage([TableInfo(_redis_decode(text), kind=_redis_kind(client.type(text)))] if client.exists(text) else [])
        if mode != 'prefix':
            raise ValueError('Supported search modes are prefix and exact.')
        result = scan_cluster_keys(self, prefix=text, continuation=continuation, limit=limit)
        # The sidebar page contract cannot carry per-primary errors or weak
        # completeness. Never turn an uncertain pass into a complete key list.
        if result.get('completeness_unknown') or result.get('errors'):
            details = '; '.join(f'{node}: {message}' for node, message in result.get('errors', {}).items())
            reason = 'Cluster key discovery is incomplete or completeness is unknown. Refresh to restart the scan.'
            raise RuntimeError(_routing_error(reason + (' ' + details if details else ''), self))
        return RedisKeyPage([TableInfo(_redis_decode(item['key']), kind=item['kind']) for item in result['items']],
                            truncated=not result['complete'], continuation=result['continuation'])


def inspect_topology(adapter):
    mode = getattr(adapter, 'config', RedisRoutingConfig()).mode
    result = {'mode': mode, 'nodes': [], 'slots': [], 'replication': {}, 'errors': {},
              'coverage': 'Current server-reported topology; reachability is established by the selected driver.'}
    with redis_session(adapter) as client:
        try:
            result['replication'] = client.info('replication')
        except Exception as error:
            result['errors']['replication'] = _routing_error(error, adapter)
        if mode == 'cluster':
            for operation, method in [('cluster_info', 'cluster_info'), ('nodes', 'cluster_nodes')]:
                try:
                    result[operation] = getattr(client, method)()
                except Exception as error:
                    result['errors'][operation] = _routing_error(error, adapter)
            try:
                slots = client.cluster_slots()
                result['slots'] = [{'start': start, 'end': end, **value} for (start, end), value in slots.items()]
            except Exception as error:
                result['errors']['slots'] = _routing_error(error, adapter)
        elif mode == 'sentinel':
            try:
                pool = client.connection_pool
                manager = pool.sentinel_manager
                result['master'] = manager.discover_master(adapter.config.sentinel_master)
                result['replicas'] = manager.discover_slaves(adapter.config.sentinel_master)
                result['nodes'] = [{'host': item.connection_pool.connection_kwargs.get('host'),
                                    'port': item.connection_pool.connection_kwargs.get('port'),
                                    'role': 'sentinel'} for item in manager.sentinels]
            except Exception as error:
                result['errors']['sentinel'] = _routing_error(error, adapter)
    return result


def scan_cluster_keys(adapter, *, prefix='', continuation=None, limit=500, scan_budget=8,
                      cancel_token=None):
    if getattr(adapter, 'config', None) is None or adapter.config.mode != 'cluster':
        raise ValueError('Per-primary discovery requires Cluster routing.')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError('Cluster batch limit must be between 1 and 500.')
    if not isinstance(scan_budget, int) or not 1 <= scan_budget <= 8:
        raise ValueError('SCAN budget must be between 1 and 8.')
    prefix = _bytes(prefix)
    pattern = prefix
    for char in (b'\\', b'*', b'?', b'[', b']'):
        pattern = pattern.replace(char, b'\\' + char)
    state = dict(continuation or {})
    identity = {'connection_id': adapter.connection.id, 'database': 0, 'prefix': prefix}
    if state and state.get('scope') != identity:
        raise ValueError('Cluster continuation scope does not match its connection or search.')
    seen = set(state.get('seen', []))
    pending = list(state.get('pending', []))
    cursors = dict(state.get('cursors', {}))
    completed = set(state.get('completed', []))
    selected, pending = pending[:limit], pending[limit:]
    errors, cancelled = {}, False
    with adapter.session() as client:
        nodes = sorted(client.get_primaries(), key=lambda node: node.name)
        topology = [node.name for node in nodes]
        unknown = bool(state.get('completeness_unknown')) or bool(state and state.get('topology') != topology)
        calls = 0
        for node in nodes:
            while node.name not in completed and len(selected) < limit and calls < scan_budget:
                if cancel_token is not None and cancel_token.cancelled:
                    cancelled = True
                    break
                try:
                    cursor, keys = client.get_redis_connection(node).scan(cursor=cursors.get(node.name, 0),
                                                                        match=pattern+b'*', count=min(limit, 100))
                    if len(keys) > 5000:
                        raise ValueError('Node SCAN response exceeds the 5000-key safety limit.')
                    calls += 1
                    cursors[node.name] = int(cursor)
                    if int(cursor) == 0:
                        completed.add(node.name)
                    for key in keys:
                        key = _bytes(key)
                        if key in seen:
                            continue
                        seen.add(key)
                        selected.append(key) if len(selected) < limit else pending.append(key)
                except Exception as error:
                    errors[node.name] = _routing_error(error, adapter)
                    unknown = True
                    break
            if cancelled:
                break
        items = []
        for key in selected:
            try:
                items.append({'key': key, 'kind': _redis_kind(client.type(key))})
            except Exception as error:
                items.append({'key': key, 'kind': 'unknown'})
                errors['type'] = _routing_error(error, adapter)
        after_topology = sorted(node.name for node in client.get_primaries())
        unknown = unknown or after_topology != topology
    complete = bool(topology) and all(name in completed for name in topology) and not pending and not cancelled
    next_state = None if complete else dict(scope=identity, seen=list(seen), pending=pending, cursors=cursors,
                                           completed=list(completed), topology=topology,
                                           completeness_unknown=unknown)
    return {'items': items, 'continuation': next_state, 'complete': complete,
            'completeness_unknown': unknown, 'errors': errors, 'cancelled': cancelled,
            'scanned': len(seen), 'topology': topology}
