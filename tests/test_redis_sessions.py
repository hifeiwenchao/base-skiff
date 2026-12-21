import base64
import json
import os
from contextlib import contextmanager

import fakeredis
import pytest

from baseskiff.adapters import RedisAdapter
from baseskiff.models import Connection
from baseskiff.redis_sessions import RedisSessionRegistry


@pytest.fixture
def sessions():
    server = fakeredis.FakeServer()
    adapters = []
    def resolver(connection_id, *, database=None):
        adapter = RedisAdapter(Connection(connection_id, kind='Redis', database=str(database or 0)))
        @contextmanager
        def session():
            with fakeredis.FakeRedis(server=server, db=int(adapter.connection.database)) as client:
                yield client
        adapter.session = session
        adapters.append(adapter)
        return adapter
    registry = RedisSessionRegistry(resolver, max_buffer=2)
    yield registry, adapters
    registry.close()


def test_binary_pubsub_bounded_buffer_and_stop(sessions):
    registry, _ = sessions
    subscribed = registry.subscribe('one', [b'channel:\xff'])
    for i in range(5):
        assert registry.publish('one', b'channel:\xff', bytes([i]))['receivers'] == 1
    subscription = registry._subscription(subscribed['session_id'])
    with subscription.condition:
        assert subscription.condition.wait_for(lambda: subscription.dropped >= 3, timeout=2)
    result = registry.poll(subscribed['session_id'], limit=1)
    assert result['dropped'] >= 3
    assert result['messages'][0]['channel'] == b'channel:\xff'
    assert isinstance(result['messages'][0]['data'], bytes)
    assert registry.stop(subscribed['session_id'])['state'] == 'stopped'


def test_stream_read_does_not_ack_and_writes_enforce_readonly(sessions):
    registry, adapters = sessions
    added = registry.stream('one', b'stream:\xff', 'add', {'fields': {b'f:\xff': b'v:\x00'}})
    identifier = added['result']
    rows = registry.stream('one', b'stream:\xff', 'range', {})['result']
    assert rows == [(identifier, {b'f:\xff': b'v:\x00'})]
    registry.stream('one', b'stream:\xff', 'groupcreate', {'group': 'group', 'id': '0'})
    adapter = adapters[-1]
    with adapter.session() as client:
        client.xreadgroup('group', 'consumer', {b'stream:\xff': '>'})
    pending = registry.stream('one', b'stream:\xff', 'pending', {'group': 'group'})['result']
    assert pending['pending'] == 1
    registry.stream('one', b'stream:\xff', 'range', {})
    assert registry.stream('one', b'stream:\xff', 'pending', {'group': 'group'})['result']['pending'] == 1
    original = registry.resolver
    def readonly(*args, **kwargs):
        adapter = original(*args, **kwargs)
        adapter.connection.read_only = True
        return adapter
    registry.resolver = readonly
    with pytest.raises(ValueError, match='read-only'):
        registry.stream('one', b'stream:\xff', 'ack', {'group': 'group', 'ids': [identifier]})
    with pytest.raises(ValueError, match='read-only'):
        registry.publish('one', 'channel', 'message')


def test_session_boundaries_and_no_arbitrary_commands(sessions):
    registry, _ = sessions
    with pytest.raises(ValueError):
        registry.subscribe('one', [])
    with pytest.raises(ValueError):
        registry.stream('one', 'stream', 'eval', {'script': 'return 1'})
    with pytest.raises(ValueError):
        registry.poll('missing')
    with pytest.raises(ValueError):
        registry.stream('one', 'stream', 'range', {'count': 1001})


def test_pubsub_byte_budget_drops_oversize_payload(sessions):
    registry, _ = sessions
    registry.max_buffer_bytes = 1024
    subscribed = registry.subscribe('one', ['channel'])
    registry.publish('one', 'channel', b'v' * 2048)
    subscription = registry._subscription(subscribed['session_id'])
    with subscription.condition:
        assert subscription.condition.wait_for(lambda: subscription.dropped == 1, timeout=2)
    result = registry.poll(subscribed['session_id'])
    assert result['messages'] == [] and result['buffered_bytes'] == 0


def test_stop_preserves_messages_and_export_retains_binary_bytes(sessions, tmp_path):
    registry, _ = sessions
    subscribed = registry.subscribe('one', [b'channel:\xff'])
    registry.publish('one', b'channel:\xff', b'value:\xfe')
    subscription = registry._subscription(subscribed['session_id'])
    with subscription.condition:
        assert subscription.condition.wait_for(lambda: len(subscription.messages) == 1, timeout=2)
    registry.stop(subscribed['session_id'])
    destination = tmp_path / 'messages.ndjson'
    exported = registry.export_messages(subscribed['session_id'], destination)
    assert exported['exported_count'] == 1
    rows = [json.loads(line) for line in destination.read_text().splitlines()]
    assert base64.b64decode(rows[1]['channel_base64']) == b'channel:\xff'
    assert base64.b64decode(rows[1]['data_base64']) == b'value:\xfe'
    if os.name != 'nt':
        assert destination.stat().st_mode & 0o777 == 0o600
    assert len(registry.poll(subscribed['session_id'])['messages']) == 1


def test_export_retains_already_polled_messages_in_bounded_archive(sessions, tmp_path):
    registry, _ = sessions
    subscribed = registry.subscribe('one', ['channel'])
    for index in range(4):
        registry.publish('one', 'channel', str(index))
    subscription = registry._subscription(subscribed['session_id'])
    with subscription.condition:
        assert subscription.condition.wait_for(lambda: subscription.dropped >= 2, timeout=2)
    assert len(registry.poll(subscribed['session_id'])['messages']) == 2
    destination = tmp_path / 'archive.ndjson'
    result = registry.export_messages(subscribed['session_id'], destination)
    rows = [json.loads(line) for line in destination.read_text().splitlines()]
    assert result['exported_count'] == 2
    assert rows[0]['archive_dropped'] == 2
    assert [base64.b64decode(row['data_base64']) for row in rows[1:]] == [b'2', b'3']
