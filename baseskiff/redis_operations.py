"""Bounded, explicit Redis administration without sharing driver handles.

Plans are short-lived process-local capabilities. They bind exact key bytes and
DB scope; WATCH protects each mutation and compensation independently. A batch
is deliberately not advertised as an atomic transaction or general undo.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from .adapters import RedisAdapter, SSHAdapter

MAX_KEYS = 5000
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_PLAN_BYTES = 64 * 1024 * 1024
MAX_REGISTRY_BYTES = 128 * 1024 * 1024


@contextmanager
def session(adapter):
    """Keep the SSH endpoint alive for the complete administrative operation."""
    if isinstance(adapter, SSHAdapter):
        from .ssh import ssh_endpoint
        with ssh_endpoint(adapter.connection) as endpoint:
            with RedisAdapter(adapter.connection, endpoint=endpoint).session() as client:
                yield client
    else:
        with adapter.session() as client:
            yield client


def _bytes(value):
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode('utf-8')
    raise ValueError('Keys must be strings or bytes.')


def _keys(keys):
    if not isinstance(keys, (list, tuple)) or not 1 <= len(keys) <= MAX_KEYS:
        raise ValueError('Select between 1 and 5000 explicit keys.')
    result = list(dict.fromkeys(_bytes(key) for key in keys))
    if sum(map(len, result)) > 1024 * 1024:
        raise ValueError('Selected key names exceed 1 MiB.')
    return result


def _error(error, adapter):
    message = str(error)
    for field in ('password', 'ssh_password', 'ssh_passphrase'):
        secret = getattr(adapter.connection, field, '')
        if secret:
            message = message.replace(secret, '[redacted]')
    return message


def overview(adapter, slowlog_limit=100):
    if not isinstance(slowlog_limit, int) or not 0 <= slowlog_limit <= 1000:
        raise ValueError('Slowlog limit must be between 0 and 1000.')
    result = {'sections': {}, 'slowlog': [], 'errors': {}}
    with session(adapter) as client:
        for section in ('server', 'memory', 'stats', 'replication', 'clients', 'keyspace'):
            try:
                result['sections'][section] = client.info(section)
            except Exception as error:
                result['errors'][section] = _error(error, adapter)
        if slowlog_limit:
            try:
                result['slowlog'] = client.slowlog_get(slowlog_limit)
            except Exception as error:
                result['errors']['slowlog'] = _error(error, adapter)
    return result


def analyze(adapter, *, prefix='', cursor=0, limit=500, scan_budget=8, sample_size=5,
            cancel_token=None):
    if not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError('Analysis batch limit must be between 1 and 500.')
    if not isinstance(scan_budget, int) or not 1 <= scan_budget <= 8:
        raise ValueError('SCAN budget must be between 1 and 8.')
    if not isinstance(sample_size, int) or not 1 <= sample_size <= 100:
        raise ValueError('Sample size must be between 1 and 100.')
    if getattr(getattr(adapter, 'config', None), 'mode', None) == 'cluster':
        return _analyze_cluster(adapter, prefix=prefix, cursor=cursor, limit=limit,
                                scan_budget=scan_budget, sample_size=sample_size,
                                cancel_token=cancel_token)
    pending = []
    if isinstance(cursor, dict):
        pending = _keys(cursor['pending']) if cursor.get('pending') else []
        cursor = cursor.get('scan_cursor')
    if not isinstance(cursor, int) or cursor < 0:
        raise ValueError('Invalid SCAN cursor.')
    pattern = _bytes(prefix)
    for char in (b'\\', b'*', b'?', b'[', b']'):
        pattern = pattern.replace(char, b'\\' + char)
    result = {'items': [], 'cursor': cursor, 'complete': False, 'scanned': 0,
              'errors': {}, 'sampled': True, 'cancelled': False,
              'coverage': 'Bounded SCAN sample; memory bytes are server-reported only.'}
    seen = set()
    with session(adapter) as client:
        for _ in range(scan_budget):
            if cancel_token is not None and cancel_token.cancelled:
                result['cancelled'] = True
                break
            # COUNT is a hint; never discard over-returned keys, which would
            # make continuation silently lose keys. Reject oversized batches.
            if pending:
                next_cursor, keys, pending = cursor, pending, []
            else:
                next_cursor, keys = client.scan(cursor=cursor, match=pattern + b'*', count=min(limit, 100))
            if len(keys) > 5000:
                raise ValueError('Server SCAN batch exceeds analysis safety limit.')
            cursor = int(next_cursor)
            remaining = limit - len(result['items'])
            keys, pending = keys[:remaining], keys[remaining:]
            for key in keys:
                key = _bytes(key)
                if key in seen:
                    continue
                seen.add(key)
                kind = 'unknown'
                ttl = None
                try:
                    kind = client.type(key)
                    kind = kind.decode() if isinstance(kind, bytes) else kind
                except Exception as error:
                    result['errors']['type'] = _error(error, adapter)
                try:
                    ttl = client.pttl(key)
                except Exception as error:
                    result['errors']['ttl'] = _error(error, adapter)
                item = {'key': key, 'kind': kind, 'ttl_ms': ttl,
                        'memory_bytes': None, 'length': None}
                try:
                    item['memory_bytes'] = client.memory_usage(key, samples=sample_size)
                except Exception as error:
                    result['errors']['memory'] = _error(error, adapter)
                length_command = {'string': 'strlen', 'hash': 'hlen', 'list': 'llen',
                                  'set': 'scard', 'zset': 'zcard', 'stream': 'xlen'}.get(kind)
                if length_command:
                    try:
                        item['length'] = getattr(client, length_command)(key)
                    except Exception as error:
                        result['errors']['length'] = _error(error, adapter)
                result['items'].append(item)
            if cursor == 0 or pending or len(result['items']) >= limit:
                break
            time.sleep(0.01)
    result.update(cursor={'scan_cursor': cursor, 'pending': pending} if pending else cursor,
                  complete=cursor == 0 and not pending and not result['cancelled'], scanned=len(seen))
    return result


def _analyze_cluster(adapter, *, prefix, cursor, limit, scan_budget, sample_size, cancel_token):
    from .redis_topology import scan_cluster_keys
    if cursor not in (0, None) and not isinstance(cursor, dict):
        raise ValueError('Cluster analysis requires its per-primary continuation.')
    discovery = scan_cluster_keys(adapter, prefix=prefix, continuation=cursor or None,
                                  limit=limit, scan_budget=scan_budget, cancel_token=cancel_token)
    result = {'items':[], 'cursor':discovery['continuation'],
              'complete':discovery['complete'] and not discovery['completeness_unknown'],
              'scan_complete':discovery['complete'],
              'scanned':discovery['scanned'], 'errors':dict(discovery['errors']),
              'sampled':True, 'cancelled':discovery['cancelled'],
              'topology':discovery['topology'],
              'completeness_unknown':discovery['completeness_unknown'],
              'coverage':'Bounded per-primary Cluster SCAN sample; topology changes or node failures make completeness unknown.'}
    with session(adapter) as client:
        for item_index, discovered in enumerate(discovery['items']):
            if cancel_token is not None and cancel_token.cancelled:
                result.update(cancelled=True,complete=False)
                continuation = dict(discovery['continuation'] or {
                    'scope':{'connection_id':adapter.connection.id,'database':0,'prefix':_bytes(prefix)},
                    'seen':[item['key'] for item in discovery['items']], 'pending':[], 'cursors':{},
                    'completed':discovery['topology'], 'topology':discovery['topology'],
                    'completeness_unknown':discovery['completeness_unknown']})
                continuation['pending'] = [item['key'] for item in discovery['items'][item_index:]] + list(continuation.get('pending',[]))
                result['cursor'] = continuation
                break
            key, kind = discovered['key'], discovered['kind']
            item = {'key':key, 'kind':kind, 'ttl_ms':None, 'memory_bytes':None, 'length':None}
            for field, method, options in [('ttl_ms','pttl',{}),('memory_bytes','memory_usage',{'samples':sample_size})]:
                try:
                    item[field] = getattr(client,method)(key,**options)
                except Exception as error:
                    result['errors'][field] = _error(error,adapter)
            method = {'string':'strlen','hash':'hlen','list':'llen','set':'scard','zset':'zcard','stream':'xlen'}.get(kind)
            if method:
                try:
                    item['length'] = getattr(client,method)(key)
                except Exception as error:
                    result['errors']['length'] = _error(error,adapter)
            result['items'].append(item)
    return result


class PlanRegistry:
    def __init__(self, *, max_handles=32, ttl=900):
        self.lock = RLock()
        self.handles = {}
        self.max_handles = max_handles
        self.ttl = ttl

    def add(self, value):
        with self.lock:
            now = time.monotonic()
            self.handles = {key: item for key, item in self.handles.items()
                            if item['_deadline'] > now or item.get('state') in {'executing', 'compensating'}}
            if len(self.handles) >= self.max_handles:
                raise ValueError('Too many batch previews; wait for previous plans to expire.')
            retained = sum(item['_snapshot_bytes'] for item in self.handles.values())
            snapshot_bytes = sum(len(item.get('before', {}).get('dump') or b'') for item in value['items'])
            if retained + snapshot_bytes > MAX_REGISTRY_BYTES:
                raise ValueError('Retained batch snapshots exceed the global 128 MiB limit; wait for plans to expire.')
            identifier = uuid.uuid4().hex
            value['expires_at'] = time.time() + self.ttl
            value['_deadline'] = now + self.ttl
            value['_snapshot_bytes'] = snapshot_bytes
            self.handles[identifier] = value
            return identifier

    def get(self, identifier, scope):
        with self.lock:
            value = self.handles.get(identifier)
            if value is None or value['_deadline'] <= time.monotonic():
                raise ValueError('Batch plan expired or is unavailable.')
            if value['scope'] != scope:
                raise ValueError('Batch scope does not match its original connection and DB.')
            return value


def _snapshot(client, key, *, retain=False):
    # Driver WATCH covers the complete snapshot acquisition when writing.
    server_time = client.time()
    ttl = client.pttl(key)
    dump = client.dump(key)
    if dump is not None and len(dump) > MAX_SNAPSHOT_BYTES:
        raise ValueError('Key snapshot exceeds 16 MiB; exclude this key.')
    kind = client.type(key)
    kind = kind.decode() if isinstance(kind, bytes) else kind
    expiry = server_time[0]*1000 + server_time[1]//1000 + ttl if ttl >= 0 else None
    return {'exists': dump is not None, 'kind': kind, 'ttl_ms': ttl,
            'expires_at_ms': expiry,
            'digest': hashlib.sha256(dump).hexdigest() if dump is not None else None,
            'dump': dump if retain else None}


def _same(before, after):
    if before['digest'] != after['digest'] or before['exists'] != after['exists']:
        return False
    left, right = before['expires_at_ms'], after['expires_at_ms']
    return left == right if left is None or right is None else abs(left - right) <= 100


def preview(adapter, registry, keys, action, options=None, *, scope):
    keys = _keys(keys)
    options = dict(options or {})
    if action not in {'ttl', 'rename', 'delete'}:
        raise ValueError('Supported batch actions: ttl, rename, delete.')
    if action == 'ttl':
        seconds = options.get('seconds')
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                                    or not math.isfinite(seconds) or not 0 < seconds <= 2147483647):
            raise ValueError('TTL seconds must be positive or null for persistence.')
    raw_targets = options.get('targets', []) if action == 'rename' else []
    if raw_targets and isinstance(raw_targets[0], (list, tuple)):
        mapping = {_bytes(pair[0]): _bytes(pair[1]) for pair in raw_targets if len(pair) == 2}
        if len(mapping) != len(keys) or set(mapping) != set(keys):
            raise ValueError('Rename mappings must match every frozen source exactly once.')
        targets = [mapping[key] for key in keys]
    else:
        targets = [_bytes(key) for key in raw_targets]
    if action == 'rename' and (len(targets) != len(keys) or len(set(targets)) != len(targets)
                               or any(target in keys for target in targets)):
        raise ValueError('Rename requires one distinct new target per key, outside the source list.')
    items, total_bytes = [], 0
    with session(adapter) as client:
        for index, key in enumerate(keys):
            with client.pipeline(transaction=True) as pipe:
                pipe.watch(key, *([targets[index]] if targets else []))
                before = _snapshot(pipe, key, retain=action == 'delete' and bool(options.get('backup')))
                conflict = bool(pipe.exists(targets[index])) if targets else False
                pipe.multi()
                pipe.ping()
                pipe.execute()
            total_bytes += len(before['dump'] or b'')
            if total_bytes > MAX_PLAN_BYTES:
                raise ValueError('Batch snapshots exceed 64 MiB; select fewer keys.')
            target = targets[index] if targets else None
            items.append({'key': key, 'target': target, 'before': before,
                          'conflict': conflict})
    plan = {'action': action, 'scope': scope, 'options': options, 'items': items, 'state': 'preview'}
    identifier = registry.add(plan)
    return {'plan_id': identifier, 'action': action, 'scope': scope, 'expires_at': plan['expires_at'],
            'writable': not adapter.connection.read_only,
            'items': [dict(key=item['key'], target=item['target'], conflict=item['conflict'],
                           **{field: item['before'][field] for field in ('exists', 'kind', 'ttl_ms')})
                      for item in items]}


def _writeable(adapter):
    if adapter.connection.read_only:
        raise ValueError('This connection is read-only.')


def _result(identifier, action, items, cancelled=False):
    return {'operation_id': identifier, 'action': action, 'items': items,
            'success_count': sum(item['status'] == 'success' for item in items),
            'failed_count': sum(item['status'] == 'failed' for item in items),
            'unknown_count': sum(item['status'] == 'unknown' for item in items),
            'unexecuted_count': sum(item['status'] == 'unexecuted' for item in items),
            'cancelled': cancelled, 'undo_available': False}


class _UnknownExecution(RuntimeError):
    """EXEC was dispatched but no authoritative server reply was received."""


def _execute_mutation(pipe):
    from redis.exceptions import ConnectionError, ResponseError, TimeoutError, WatchError
    try:
        return pipe.execute()
    except Exception as error:
        # redis-py wraps a transport failure during WATCH in WatchError. A real
        # WATCH conflict proves EXEC aborted; a wrapped lost reply does not.
        underlying = error
        transport_failure = False
        visited = set()
        while underlying is not None and id(underlying) not in visited:
            visited.add(id(underlying))
            transport_failure |= isinstance(underlying, (ConnectionError, TimeoutError, OSError))
            underlying = underlying.__cause__ or underlying.__context__
        if not transport_failure and isinstance(error, (ResponseError, WatchError)):
            raise
        raise _UnknownExecution('Execution outcome unknown; do not retry this item: ' + str(error)) from error


def apply(adapter, registry, identifier, *, scope, cancel_token=None):
    _writeable(adapter)
    plan = registry.get(identifier, scope)
    with registry.lock:
        if plan['state'] != 'preview':
            raise ValueError('Batch preview has already been used.')
        plan['state'] = 'executing'
    results, cancelled, stopped = [], False, False
    try:
        with session(adapter) as client:
            # UNLINK support is probed before the transaction, never by retrying
            # an ambiguous failed write. Unknown command is the only fallback.
            unlink = True
            if plan['action'] == 'delete':
                try:
                    client.execute_command('UNLINK')
                except Exception as error:
                    if 'unknown command' in str(error).lower():
                        unlink = False
                    elif 'wrong number' not in str(error).lower():
                        raise
            for item in plan['items']:
                row = {'key': item['key'], 'target': item['target'], 'status': 'unexecuted', 'error': ''}
                results.append(row)
                if stopped:
                    row['error'] = 'Not executed after an unknown execution outcome.'
                    continue
                if cancel_token is not None and cancel_token.cancelled:
                    cancelled = True
                    continue
                try:
                    with client.pipeline(transaction=True) as pipe:
                        pipe.watch(item['key'], *([item['target']] if item['target'] is not None else []))
                        if not item['before']['exists'] or not _same(item['before'], _snapshot(pipe, item['key'])):
                            raise ValueError('Source changed or expired since preview; refresh before retrying.')
                        if item['target'] is not None and pipe.exists(item['target']):
                            raise ValueError('Rename target already exists; no keys were overwritten.')
                        server_time = pipe.time()
                        server_now = server_time[0]*1000 + server_time[1]//1000
                        pipe.multi()
                        if plan['action'] == 'ttl':
                            seconds = plan['options'].get('seconds')
                            expiry = None if seconds is None else server_now + max(1, int(seconds * 1000))
                            pipe.persist(item['key']) if seconds is None else pipe.pexpireat(item['key'], expiry)
                        elif plan['action'] == 'rename':
                            pipe.renamenx(item['key'], item['target'])
                        else:
                            pipe.unlink(item['key']) if unlink else pipe.delete(item['key'])
                        replies = _execute_mutation(pipe)
                        if plan['action'] != 'ttl' and not replies[0]:
                            raise ValueError('Key operation did not complete.')
                    row['status'] = 'success'
                    row['delete_mode'] = ('UNLINK' if unlink else 'DEL (UNLINK unavailable)') if plan['action'] == 'delete' else None
                    # Expected post-state derives from the confirmed transaction,
                    # not a later read that might bless somebody else's write.
                    if plan['action'] == 'delete':
                        item['after'] = {'exists': False, 'digest': None, 'expires_at_ms': None}
                    else:
                        item['after'] = dict(item['before'])
                        if plan['action'] == 'ttl':
                            seconds = plan['options'].get('seconds')
                            item['after']['expires_at_ms'] = expiry
                except Exception as error:
                    stopped = isinstance(error, _UnknownExecution)
                    row['status'], row['error'] = 'unknown' if stopped else 'failed', _error(error, adapter)
    except Exception:
        plan['state'] = 'finished'
        raise
    plan['state'] = 'finished'
    result = _result(identifier, plan['action'], results, cancelled)
    result['undo_available'] = any('after' in item for item in plan['items']) and (
        plan['action'] != 'delete' or bool(plan['options'].get('backup')))
    return result


def compensate(adapter, registry, identifier, *, scope, cancel_token=None):
    _writeable(adapter)
    plan = registry.get(identifier, scope)
    with registry.lock:
        if plan['state'] != 'finished':
            raise ValueError('Batch is not eligible for compensation.')
        plan['state'] = 'compensating'
    results, cancelled, stopped = [], False, False
    try:
        with session(adapter) as client:
            for item in plan['items']:
                if 'after' not in item:
                    continue
                row = {'key': item['key'], 'target': item['target'], 'status': 'unexecuted', 'error': ''}
                results.append(row)
                if stopped:
                    row['error'] = 'Not executed after an unknown compensation outcome.'
                    continue
                if cancel_token is not None and cancel_token.cancelled:
                    cancelled = True
                    continue
                try:
                    current_key = item['target'] if plan['action'] == 'rename' else item['key']
                    expiry = item['before']['expires_at_ms']
                    server_time = client.time()
                    if expiry is not None and expiry <= server_time[0]*1000 + server_time[1]//1000:
                        raise ValueError('Original expiry has passed; restoration is unavailable.')
                    with client.pipeline(transaction=True) as pipe:
                        pipe.watch(current_key, item['key'])
                        if not _same(item['after'], _snapshot(pipe, current_key)):
                            raise ValueError('Key changed after execution; compensation refused.')
                        if plan['action'] == 'rename' and pipe.exists(item['key']):
                            raise ValueError('Original key name is occupied; compensation refused.')
                        if plan['action'] == 'delete' and item['before']['dump'] is None:
                            raise ValueError('Delete has no explicit pre-execution backup.')
                        pipe.multi()
                        if plan['action'] == 'rename':
                            pipe.renamenx(current_key, item['key'])
                        elif plan['action'] == 'delete':
                            # RESTORE ABSTTL is Redis >= 5; never replace an occupied key.
                            pipe.restore(item['key'], 0, item['before']['dump'])
                            if expiry is not None:
                                pipe.pexpireat(item['key'], expiry)
                        else:
                            pipe.persist(item['key']) if expiry is None else pipe.pexpireat(item['key'], expiry)
                        _execute_mutation(pipe)
                    row['status'] = 'success'
                except Exception as error:
                    stopped = isinstance(error, _UnknownExecution)
                    row['status'], row['error'] = 'unknown' if stopped else 'failed', _error(error, adapter)
    finally:
        plan['state'] = 'unknown' if stopped else 'compensated'
    return _result(identifier, 'compensate', results, cancelled)


def export_keys(adapter, keys, destination, *, scope, cancel_token=None):
    keys = _keys(keys)
    destination = Path(destination)
    descriptor, temporary = tempfile.mkstemp(prefix='.redis-export-', dir=destination.parent)
    count = 0
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream, session(adapter) as client:
            stream.write(json.dumps({'format': 'baseskiff-redis-dump-v1', 'scope': scope,
                                     'created_at_ms': int(time.time()*1000),
                                     'semantics': 'Per-key Redis DUMP snapshots; expiry is absolute Unix ms. Not an atomic database snapshot.'}) + '\n')
            for key in keys:
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                # Read-only MULTI ensures dump/type/expiry are one atomic key view.
                with client.pipeline(transaction=True) as pipe:
                    pipe.time()
                    pipe.type(key)
                    pipe.pttl(key)
                    pipe.dump(key)
                    server_time, kind, ttl, dump = pipe.execute()
                if dump is not None and len(dump) > MAX_SNAPSHOT_BYTES:
                    raise ValueError('Exported key exceeds 16 MiB safety limit.')
                now = server_time[0]*1000 + server_time[1]//1000
                stream.write(json.dumps({'key_base64': base64.b64encode(key).decode(),
                                         'kind': kind.decode() if isinstance(kind, bytes) else kind,
                                         'expires_at_ms': now+ttl if ttl >= 0 else None,
                                         'exists': dump is not None,
                                         'dump_base64': base64.b64encode(dump).decode() if dump is not None else None}) + '\n')
                count += 1
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {'path': str(destination), 'exported_count': count, 'scope': scope}
