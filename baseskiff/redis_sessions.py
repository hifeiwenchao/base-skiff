"""Dedicated bounded Pub/Sub lifetimes and explicit, nonblocking Stream tools."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from threading import Condition, Event, RLock, Thread

from .redis_operations import _bytes, _error, session


@dataclass
class _Subscription:
    adapter: object
    scope: dict
    condition: Condition = field(default_factory=Condition)
    stopped: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    messages: deque = field(default_factory=deque)
    archive: deque = field(default_factory=deque)
    archive_bytes: int = 0
    archive_dropped: int = 0
    state: str = 'starting'
    error: str = ''
    dropped: int = 0
    buffered_bytes: int = 0
    thread: Thread | None = None


def _integer(value, label, minimum=0, maximum=1000):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f'{label} must be between {minimum} and {maximum}.')
    return value


def _names(values, label, *, empty=False):
    if not isinstance(values, (list, tuple)) or not (0 if empty else 1) <= len(values) <= 100:
        raise ValueError(f'{label} must contain 1–100 explicit names.')
    names = list(dict.fromkeys(_bytes(value) for value in values))
    if sum(map(len, names)) > 65536:
        raise ValueError(f'{label} exceed 64 KiB.')
    return names


class RedisSessionRegistry:
    """Resolver returns a fresh, hydrated adapter capturing connection and DB.

    Each subscriber owns its network connection and SSH context on one dedicated
    daemon thread. Queue overflow drops the oldest message and increments a
    cumulative counter. Polling never acknowledges a Stream or writes Redis.
    """
    def __init__(self, resolver, *, max_sessions=16, max_buffer=1000, max_buffer_bytes=16*1024*1024):
        self.resolver = resolver
        self.max_sessions = _integer(max_sessions, 'Session limit', 1, 64)
        self.max_buffer = _integer(max_buffer, 'Buffer limit', 1, 10000)
        self.max_buffer_bytes = _integer(max_buffer_bytes, 'Buffer byte limit', 1024, 64*1024*1024)
        self._lock = RLock()
        self._subscriptions = {}

    def subscribe(self, connection_id, channels, patterns=None, *, database=None):
        channels = _names(channels, 'Channels', empty=True)
        patterns = _names(patterns or [], 'Patterns', empty=True)
        if not channels and not patterns:
            raise ValueError('Select at least one channel or pattern.')
        adapter = self.resolver(connection_id, database=database)
        if adapter.connection.kind != 'Redis':
            raise ValueError('This operation requires Redis.')
        identifier = uuid.uuid4().hex
        subscription = _Subscription(adapter, {'connection_id': connection_id,
                                               'database': int(adapter.connection.database or 0)})
        with self._lock:
            self._subscriptions = {key: value for key, value in self._subscriptions.items()
                                   if value.state not in {'stopped', 'failed'}}
            if len(self._subscriptions) >= self.max_sessions:
                raise ValueError('Too many active subscriptions; stop a session first.')
            self._subscriptions[identifier] = subscription
        subscription.thread = Thread(target=self._run, args=(subscription, channels, patterns),
                                     name=f'redis-pubsub-{identifier[:8]}', daemon=True)
        subscription.thread.start()
        if not subscription.ready.wait(10):
            subscription.stopped.set()
            raise TimeoutError('Subscription startup timed out; background cleanup is pending.')
        if subscription.state == 'failed':
            raise RuntimeError(subscription.error)
        return {'session_id': identifier, 'state': subscription.state, 'scope': subscription.scope,
                'max_buffer': self.max_buffer}

    def _run(self, subscription, channels, patterns):
        try:
            with session(subscription.adapter) as client, client.pubsub(ignore_subscribe_messages=False) as pubsub:
                if channels:
                    pubsub.subscribe(*channels)
                if patterns:
                    pubsub.psubscribe(*patterns)
                acknowledged = 0
                deadline = time.monotonic() + 8
                while acknowledged < len(channels) + len(patterns):
                    if subscription.stopped.is_set() or time.monotonic() >= deadline:
                        raise TimeoutError('Subscription acknowledgement did not complete.')
                    reply = pubsub.get_message(ignore_subscribe_messages=False, timeout=.25)
                    if reply and reply.get('type') in {'subscribe', 'psubscribe'}:
                        acknowledged += 1
                with subscription.condition:
                    subscription.state = 'subscribed'
                    subscription.ready.set()
                    subscription.condition.notify_all()
                while not subscription.stopped.is_set():
                    message = pubsub.get_message(ignore_subscribe_messages=True, timeout=.25)
                    if message is None or message.get('type') not in {'message', 'pmessage', 'smessage'}:
                        continue
                    with subscription.condition:
                        size = self._message_bytes(message)
                        if size > min(self.max_buffer_bytes, 1024*1024):
                            subscription.dropped += 1
                            subscription.archive_dropped += 1
                            subscription.condition.notify_all()
                            continue
                        while subscription.messages and (len(subscription.messages) >= self.max_buffer or
                                                          subscription.buffered_bytes+size > self.max_buffer_bytes):
                            subscription.buffered_bytes -= self._message_bytes(subscription.messages.popleft())
                            subscription.dropped += 1
                        retained = dict(message, received_at_ms=int(time.time()*1000))
                        subscription.messages.append(retained)
                        subscription.buffered_bytes += size
                        while subscription.archive and (len(subscription.archive) >= self.max_buffer or
                                                         subscription.archive_bytes+size > self.max_buffer_bytes):
                            subscription.archive_bytes -= self._message_bytes(subscription.archive.popleft())
                            subscription.archive_dropped += 1
                        subscription.archive.append(retained)
                        subscription.archive_bytes += size
                        subscription.condition.notify_all()
            with subscription.condition:
                subscription.state = 'stopped'
        except Exception as error:
            with subscription.condition:
                subscription.state = 'failed'
                subscription.error = _error(error, subscription.adapter)
        finally:
            subscription.ready.set()
            with subscription.condition:
                subscription.condition.notify_all()

    def _subscription(self, identifier):
        with self._lock:
            subscription = self._subscriptions.get(identifier)
        if subscription is None:
            raise ValueError('Subscription is unavailable or has expired.')
        return subscription

    @staticmethod
    def _message_bytes(message):
        return 256 + sum(len(value) if isinstance(value, (bytes, str)) else 0
                         for key, value in message.items() if key in {'data', 'channel', 'pattern'})

    def poll(self, session_id, limit=100, timeout=0):
        limit = _integer(limit, 'Message limit', 1, 1000)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 <= timeout <= 1:
            raise ValueError('Poll timeout must be between 0 and 1 second.')
        subscription = self._subscription(session_id)
        with subscription.condition:
            if not subscription.messages and subscription.state in {'starting', 'subscribed'} and timeout:
                subscription.condition.wait(timeout)
            messages = [subscription.messages.popleft() for _ in range(min(limit, len(subscription.messages)))]
            subscription.buffered_bytes -= sum(self._message_bytes(message) for message in messages)
            return {'session_id': session_id, 'messages': messages, 'buffered': len(subscription.messages),
                    'max_buffer': self.max_buffer, 'dropped': subscription.dropped,
                    'buffered_bytes': subscription.buffered_bytes, 'max_buffer_bytes': self.max_buffer_bytes,
                    'archived': len(subscription.archive), 'archive_dropped': subscription.archive_dropped,
                    'state': subscription.state, 'scope': subscription.scope, 'error': subscription.error}

    def stop(self, session_id):
        subscription = self._subscription(session_id)
        subscription.stopped.set()
        if subscription.thread:
            subscription.thread.join(timeout=1)
        with subscription.condition:
            if subscription.thread and subscription.thread.is_alive() and subscription.state != 'failed':
                subscription.state = 'stopping'
            return {'session_id': session_id, 'state': subscription.state, 'scope': subscription.scope,
                    'buffered': len(subscription.messages), 'dropped': subscription.dropped,
                    'error': subscription.error}

    def export_messages(self, session_id, destination):
        """Export the bounded archive, including messages already delivered by poll."""
        subscription = self._subscription(session_id)
        with subscription.condition:
            messages = list(subscription.archive)
            dropped = subscription.dropped
            archive_dropped = subscription.archive_dropped
        destination = Path(destination)
        descriptor, temporary = tempfile.mkstemp(prefix='.redis-messages-', dir=destination.parent)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                output.write(json.dumps({'format': 'baseskiff-redis-pubsub-v1', 'scope': subscription.scope,
                                         'dropped': dropped, 'created_at_ms': int(time.time()*1000),
                                         'archive_dropped': archive_dropped,
                                         'semantics': 'Bounded archive of recent received messages, including polled messages. Older and oversize messages are omitted and counted.'})+'\n')
                for message in messages:
                    row = {'type': message['type'], 'received_at_ms': message['received_at_ms']}
                    for field_name in ('channel', 'pattern', 'data'):
                        value = message.get(field_name)
                        row[field_name+'_base64'] = base64.b64encode(_bytes(value)).decode() if value is not None else None
                    output.write(json.dumps(row)+'\n')
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return {'path': str(destination), 'exported_count': len(messages), 'dropped': dropped,
                'archive_dropped': archive_dropped}

    def close_connection(self, connection_id):
        with self._lock:
            identifiers = [key for key, value in self._subscriptions.items()
                           if value.scope['connection_id'] == connection_id]
        return [self.stop(identifier) for identifier in identifiers]

    def close(self):
        with self._lock:
            subscriptions = list(self._subscriptions)
        for identifier in subscriptions:
            self.stop(identifier)

    def _adapter(self, connection_id, database, *, write=False):
        adapter = self.resolver(connection_id, database=database)
        if adapter.connection.kind != 'Redis':
            raise ValueError('This operation requires Redis.')
        if write and adapter.connection.read_only:
            raise ValueError('This connection is read-only.')
        return adapter

    def publish(self, connection_id, channel, message, *, database=None):
        adapter = self._adapter(connection_id, database, write=True)
        channel, message = _bytes(channel), _bytes(message)
        if len(channel) > 65536 or len(message) > 1024*1024:
            raise ValueError('Publish channel exceeds 64 KiB or message exceeds 1 MiB.')
        with session(adapter) as client:
            return {'receivers': client.publish(channel, message)}

    def stream(self, connection_id, key, operation, args=None, *, database=None):
        read = {'info', 'range', 'groups', 'consumers', 'pending'}
        write = {'add', 'delete', 'trim', 'ack', 'claim', 'groupcreate', 'groupdelete'}
        if operation not in read | write:
            raise ValueError('Unsupported Stream operation.')
        adapter = self._adapter(connection_id, database, write=operation in write)
        key, args = _bytes(key), dict(args or {})
        count = _integer(args.get('count', 100), 'Count', 1, 1000)
        def ids():
            values = args.get('ids', [])
            if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 1000:
                raise ValueError('Select 1–1000 explicit message IDs.')
            return [_bytes(value) for value in values]
        with session(adapter) as client:
            if operation == 'info':
                result = client.xinfo_stream(key)
            elif operation == 'range':
                minimum, maximum = args.get('min', '-'), args.get('max', '+')
                result = client.xrevrange(key, maximum, minimum, count=count) if args.get('reverse') else client.xrange(key, minimum, maximum, count=count)
            elif operation == 'groups':
                result = client.xinfo_groups(key)
            elif operation == 'consumers':
                result = client.xinfo_consumers(key, _bytes(args['group']))
            elif operation == 'pending':
                if args.get('detail'):
                    result = client.xpending_range(key, _bytes(args['group']), args.get('min', '-'),
                                                   args.get('max', '+'), count, consumername=args.get('consumer'))
                else:
                    result = client.xpending(key, _bytes(args['group']))
            elif operation == 'add':
                fields = args.get('fields')
                if not isinstance(fields, dict) or not 1 <= len(fields) <= 1000:
                    raise ValueError('XADD requires 1–1000 fields.')
                fields = {_bytes(name): _bytes(value) for name, value in fields.items()}
                if sum(len(name)+len(value) for name, value in fields.items()) > 1024*1024:
                    raise ValueError('Stream fields exceed 1 MiB.')
                result = client.xadd(key, fields, id=args.get('id', '*'))
            elif operation == 'delete':
                result = client.xdel(key, *ids())
            elif operation == 'trim':
                maximum = _integer(args['maxlen'], 'Max length', 0, 2147483647)
                result = client.xtrim(key, maxlen=maximum, approximate=bool(args.get('approximate', False)))
            elif operation == 'ack':
                result = client.xack(key, _bytes(args['group']), *ids())
            elif operation == 'claim':
                idle = _integer(args.get('min_idle_ms', 60000), 'Minimum idle ms', 0, 2147483647)
                result = client.xclaim(key, _bytes(args['group']), _bytes(args['consumer']), idle,
                                       ids(), justid=bool(args.get('justid', False)))
            elif operation == 'groupcreate':
                result = client.xgroup_create(key, _bytes(args['group']), id=args.get('id', '$'),
                                              mkstream=bool(args.get('mkstream', False)))
            else:
                result = client.xgroup_destroy(key, _bytes(args['group']))
        return {'operation': operation, 'result': result}
