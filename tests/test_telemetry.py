"""Automatic launches and consent-gated, content-free crash diagnostics."""
import json
import os
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Queue
from threading import Event

import pytest

from baseskiff import __version__


@pytest.fixture
def clients(tmp_path, monkeypatch):
    from baseskiff import telemetry

    requests = Queue()
    opened = []

    def send(endpoint, body):
        requests.put((endpoint, body))
        return 200, b'{"code":0,"message":"ok","data":null}', None

    monkeypatch.setattr(telemetry.http, 'post_json', send)

    def create():
        client = telemetry.Telemetry(tmp_path)
        opened.append(client)
        return client

    yield create, requests
    for client in opened:
        client.close()


def test_first_launch_records_crashes_locally_until_user_allows(clients, tmp_path):
    create, requests = clients
    client = create()
    assert not (tmp_path / 'telemetry.sqlite').exists()
    assert not client.start()
    assert client.settings() == {'crashes': False}
    assert requests.get(timeout=2)[0] == 'report'
    client.exception(RuntimeError('customer data'))
    client.exception(IndexError('sensitive'), fatal=True)
    _wait_for_idle(client)
    assert requests.empty()
    with sqlite3.connect(client.store.path) as db:
        saved = [row[0] for row in db.execute('SELECT body FROM crashes ORDER BY rowid')]
    assert len(saved) == 2
    assert b'customer data' not in saved[0] and b'sensitive' not in saved[1]
    client.close()

    reopened = create()
    assert reopened.start()
    assert not reopened.start()
    _wait_for_idle(reopened)
    assert requests.get_nowait()[0] == 'report'
    assert requests.empty()
    reopened.configure(crashes=True)
    _wait_for_idle(reopened)
    assert [requests.get_nowait() for _ in saved] == [('crash', body) for body in saved]
    next_launch = create()
    assert not next_launch.start()
    _wait_for_idle(next_launch)
    assert next_launch.settings()['crashes']
    assert requests.get_nowait()[0] == 'report'
    assert requests.empty()


def test_decline_clears_pending_and_allows_manual_opt_in_during_cooldown(clients, monkeypatch):
    create, requests = clients
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    app = create()
    app.exception(TypeError(), fatal=True)
    assert app.start()
    app.configure(crashes=False)
    assert app.store.consent().declined_at == now
    assert requests.get(timeout=2)[0] == 'report'
    with sqlite3.connect(app.store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM crashes').fetchone() == (0,)
    now += 29 * 86400
    app.exception(IndexError())
    app.close()
    second = create()
    assert not second.start()
    _wait_for_idle(second)
    assert requests.get_nowait()[0] == 'report'
    assert requests.empty()
    second.configure(crashes=True)
    _wait_for_idle(second)
    assert second.store.consent().declined_at is None
    assert json.loads(requests.get_nowait()[1])['exception']['type'] == 'IndexError'
    assert requests.empty()


def test_decline_boundary_expiration_and_repeat_refusal(clients, monkeypatch):
    create, requests = clients
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    first = create()
    first.configure(crashes=False)
    first.exception(IndexError())
    now += 30 * 86400
    expired = create()
    assert not expired.start()
    assert requests.get(timeout=2)[0] == 'report'
    with sqlite3.connect(first.store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM crashes').fetchone() == (0,)
    expired.exception(AssertionError())
    second = create()
    assert second.start()
    assert requests.get(timeout=2)[0] == 'report'
    second.configure(crashes=False)
    assert second.store.consent().declined_at == now
    now += 23 * 86400
    second.exception(AssertionError())
    now += 7 * 86400 - 1
    assert not create().start()
    assert requests.get(timeout=2)[0] == 'report'
    now += 1
    assert create().start()
    assert requests.get(timeout=2)[0] == 'report'
    assert requests.empty()


def test_invalid_or_foreign_reports_do_not_prompt_or_hide_valid_reports(clients):
    create, requests = clients
    app = create()
    app.exception(ValueError('sensitive'))
    with sqlite3.connect(app.store.path) as db:
        body = db.execute('SELECT body FROM crashes').fetchone()[0]
        db.execute('DELETE FROM crashes')
        for _ in range(6):
            db.execute('INSERT INTO crashes VALUES(?,?,?,0)', (str(uuid.uuid4()), int(time.time()), body))
    assert not app.start()
    assert requests.get(timeout=2)[0] == 'report'
    with sqlite3.connect(app.store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM crashes').fetchone() == (0,)
        for _ in range(6):
            db.execute('INSERT INTO crashes VALUES(?,?,?,0)', (str(uuid.uuid4()), int(time.time()), b'{}'))
    app.exception(AttributeError())
    other = create()
    assert other.start()
    assert requests.get(timeout=2)[0] == 'report'
    other.configure(crashes=True)
    _wait_for_idle(other)
    assert json.loads(requests.get_nowait()[1])['exception']['type'] == 'AttributeError'
    assert requests.empty()


@pytest.mark.parametrize('was_allowed', [False, True])
def test_legacy_installation_and_explicit_grant_survive_upgrade(clients, tmp_path, was_allowed):
    from baseskiff.telemetry_payload import encode

    create, requests = clients
    installation, key, event = (str(uuid.uuid4()) for _ in range(3))
    now = int(time.time())
    original = encode(installation, event, now, '0.0.9', os='macos', level='fatal',
                      exception={'type': 'NSException', 'message': 'Uncaught native exception'})
    with sqlite3.connect(tmp_path / 'telemetry.sqlite') as db:
        db.execute('CREATE TABLE consent(id INTEGER PRIMARY KEY, installation_id TEXT, startup TEXT, crashes TEXT)')
        db.execute('INSERT INTO consent VALUES(1,?,?,?)', (installation, '', key if was_allowed else ''))
        db.execute('CREATE TABLE crashes(event_id TEXT PRIMARY KEY, occurred INTEGER, body BLOB, retry_at REAL DEFAULT 0)')
        db.execute('INSERT INTO crashes VALUES(?,?,?,0)', (event, now, original))
    upgraded = create()
    assert upgraded.start() is (not was_allowed)
    _wait_for_idle(upgraded)
    assert upgraded.settings()['crashes'] == was_allowed
    assert json.loads(requests.get_nowait()[1])['installation_id'] == installation
    if was_allowed:
        assert requests.get_nowait() == ('crash', original)
    assert requests.empty()


def test_invalid_installation_drops_its_consent_crashes_and_native_markers(clients):
    create, requests = clients
    first = create()
    options = first.configure(crashes=True, native=True)
    Path(options['marker'] + '.worker').touch()
    original = first.store.consent()
    first.exception(RuntimeError(), fatal=True)
    with sqlite3.connect(first.store.path) as db:
        db.execute("UPDATE consent SET installation_id='invalid'")
    first.close()
    next_app = create()
    assert not next_app.start()
    _wait_for_idle(next_app)
    current = next_app.store.consent()
    assert current.installation_id != original.installation_id
    assert current.crash_key != original.crash_key
    assert not current.allowed
    assert json.loads(requests.get_nowait()[1])['installation_id'] == current.installation_id
    assert requests.empty()


def test_duplicate_allow_does_not_replay_another_batch(clients):
    create, requests = clients
    app = create()
    for _ in range(6):
        app.exception(AssertionError(), fatal=True)
    assert app.start()
    assert requests.get(timeout=2)[0] == 'report'
    app.configure(crashes=True)
    _wait_for_idle(app)
    assert [requests.get_nowait()[0] for _ in range(5)] == ['crash'] * 5
    app.configure(crashes=True)
    _wait_for_idle(app)
    assert requests.empty()
    next_app = create()
    assert not next_app.start()
    _wait_for_idle(next_app)
    assert [requests.get_nowait()[0] for _ in range(2)] == ['report', 'crash']
    assert requests.empty()


def test_upgrade_preserves_startup_backoff_independently_of_crash_permission(clients, tmp_path):
    create, requests = clients
    installation, grant = str(uuid.uuid4()), str(uuid.uuid4())
    deadline = time.time() + 120
    with sqlite3.connect(tmp_path / 'telemetry.sqlite') as db:
        db.execute('CREATE TABLE consent(id INTEGER PRIMARY KEY, installation_id TEXT, startup TEXT, crashes TEXT)')
        db.execute('INSERT INTO consent VALUES(1,?,?,?)', (installation, grant, ''))
        db.execute('CREATE TABLE cooldowns(grant_id TEXT PRIMARY KEY, until REAL NOT NULL)')
        db.execute('INSERT INTO cooldowns VALUES(?,?)', (grant, deadline))
    client = create()
    assert not client.start()
    client.configure(crashes=True)
    client.exception(AssertionError())
    assert requests.get(timeout=2)[0] == 'crash'
    assert client.store.claim(installation, str(uuid.uuid4()), startup=True) == deadline
    assert requests.empty()
    client.close()


def test_one_report_per_main_process_and_stable_installation(clients):
    create, requests = clients
    launches = []
    for _ in range(2):
        app = create()
        app.start()
        app.start()
        endpoint, body = requests.get(timeout=2)
        assert endpoint == 'report'
        assert len(body) <= 4096
        event = json.loads(body)
        assert event['app_id'] == 'base-skiff'
        assert event['version'] == __version__
        assert event['event'] == 'startup'
        assert event.keys() <= {'app_id', 'version', 'installation_id', 'event_id', 'event',
                                'timestamp', 'os', 'os_version', 'arch'}
        assert abs(event['timestamp'] - time.time()) < 5
        for name in ('event_id', 'installation_id'):
            assert str(uuid.UUID(event[name], version=4)) == event[name]
        launches.append(event)
        app.close()
    assert launches[0]['installation_id'] == launches[1]['installation_id']
    assert launches[0]['event_id'] != launches[1]['event_id']
    assert requests.empty()


def test_concurrent_first_launch_shares_one_installation(clients):
    create, requests = clients
    apps = [create() for _ in range(8)]

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda app: app.start(), apps))
    events = [json.loads(requests.get(timeout=3)[1]) for _ in apps]
    assert len({event['installation_id'] for event in events}) == 1
    assert len({event['event_id'] for event in events}) == len(apps)


def test_crashes_are_independent_persisted_sanitized_and_replayed(clients, tmp_path):
    create, requests = clients
    app = create()
    app.configure(crashes=True)
    app.start()
    assert requests.get(timeout=2)[0] == 'report'
    secret = 'SELECT password FROM users /Users/alice/private admin@example.com token=secret'
    try:
        raise ValueError(secret)
    except ValueError as failure:
        app.exception(failure, fatal=True)
    app.close()
    assert requests.empty()
    assert secret.encode() not in (tmp_path / 'telemetry.sqlite').read_bytes()
    if os.name != 'nt':
        assert app.store.path.stat().st_mode & 0o777 == 0o600
    second = create()
    assert not second.start()
    assert requests.get(timeout=2)[0] == 'report'
    endpoint, body = requests.get(timeout=2)
    assert endpoint == 'crash'
    assert len(body) <= 262144
    assert secret.encode() not in body and b'example.com' not in body and b'/Users/' not in body
    fatal = json.loads(body)
    assert fatal['level'] == 'fatal' and 'event' not in fatal
    assert fatal['exception']['type'] == 'ValueError'
    assert fatal['exception']['message']
    assert type(fatal['timestamp']) is int
    second.exception(RuntimeError(secret))
    endpoint, data = requests.get(timeout=2)
    assert endpoint == 'crash'
    assert json.loads(data)['level'] == 'error'
    assert json.loads(data)['installation_id'] == fatal['installation_id']
    assert json.loads(data)['event_id'] != fatal['event_id']
    assert secret.encode() not in data
    assert requests.empty()


def test_expiration_queue_limit_and_revocation(clients, tmp_path, monkeypatch):
    create, requests = clients
    app = create()
    app.configure(crashes=True)
    now = time.time()
    with monkeypatch.context() as old:
        old.setattr(time, 'time', lambda: now - 7 * 86400 - 10)
        app.exception(TimeoutError(), fatal=True)
    app.close()
    another = create()
    another.start()
    assert requests.get(timeout=2)[0] == 'report'
    for _ in range(24):
        another.exception(IndexError(), fatal=True)
    another.close()
    path = tmp_path / 'telemetry.sqlite'
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM crashes').fetchone() == (20,)
    last = create()
    last.start()
    assert requests.get(timeout=2)[0] == 'report'
    for _ in range(5):
        assert json.loads(requests.get(timeout=2)[1])['exception']['type'] == 'IndexError'
    last.configure(crashes=False)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM crashes').fetchone() == (0,)
    last.configure(crashes=True)
    assert not create().start()
    assert requests.get(timeout=2)[0] == 'report'
    assert requests.empty()


def test_network_does_not_block_start_or_quit(clients, monkeypatch):
    from baseskiff import telemetry

    create, requests = clients
    app = create()
    entered, release = Event(), Event()

    def offline(endpoint, body):
        requests.put(endpoint)
        entered.set()
        release.wait(3)
        raise TimeoutError()

    monkeypatch.setattr(telemetry.http, 'post_json', offline)
    try:
        start = time.monotonic()
        app.start()
        assert entered.wait(1)
        app.configure(crashes=False)
        app.close()
        assert time.monotonic() - start < 1.5
        assert requests.get_nowait() == 'report'
    finally:
        release.set()


def test_unavailable_storage_never_sends_and_invalid_settings_are_rejected(clients, tmp_path):
    create, requests = clients
    app = create()
    with pytest.raises(ValueError):
        app.configure(crashes='false')
    (tmp_path / 'telemetry.sqlite').mkdir()
    with pytest.raises((OSError, sqlite3.Error)):
        app.configure(crashes=True)
    app.start()
    app.exception(RuntimeError())
    assert requests.empty()


@pytest.mark.parametrize(('status', 'body', 'expected'), [
    (200, b'{"code":0}', 'accepted'), (200, b'{"code":false}', 'rejected'),
    (200, b'{"code":10422}', 'rejected'), (200, b'<html>', 'rejected'),
    (403, b'{"code":0}', 'rejected'), (400, b'', 'rejected'), (422, b'', 'rejected'),
    (429, b'', 'retry'), (500, b'bad gateway', 'retry'), (503, b'', 'retry'),
    (302, b'{"code":0}', 'rejected'),
])
def test_server_reply_requires_http_and_business_success(status, body, expected):
    from baseskiff.telemetry import _outcome
    assert _outcome(status, body) == expected


def test_retries_repeat_the_same_bytes_and_respect_server_delay(clients, monkeypatch):
    from baseskiff import telemetry
    create, requests = clients
    delays = []
    replies = iter([TimeoutError(), (429, b'', '65'), (503, b'', None)])
    app = create()

    def transient(endpoint, body):
        requests.put(body)
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        return response

    original = telemetry._retry_delay

    def immediate(attempt, retry_after):
        delays.append(original(attempt, retry_after))
        return 0

    monkeypatch.setattr(telemetry.http, 'post_json', transient)
    monkeypatch.setattr(telemetry, '_retry_delay', immediate)
    app.start()
    bodies = [requests.get(timeout=2) for _ in range(3)]
    assert len(set(bodies)) == 1
    assert 5 <= delays[0] <= 6 and 65 <= delays[1] <= 66
    assert 30 <= original(1, None) <= 31
    assert 5 <= original(0, 'invalid') <= 6
    assert requests.empty()


def test_replay_keeps_original_version_and_filters_corrupt_local_records(clients, monkeypatch):
    from baseskiff import telemetry

    create, requests = clients
    app = create()
    app.configure(crashes=True)
    app.exception(RuntimeError('secret'), fatal=True)
    with sqlite3.connect(app.store.path) as db:
        original = db.execute('SELECT body FROM crashes').fetchone()[0]
        for field in ('message', 'stack_trace', 'extra'):
            data = json.loads(original)
            data['event_id'] = str(uuid.uuid4())
            data['exception'][field] = 'SELECT * FROM sensitive'
            db.execute('INSERT INTO crashes VALUES(?,?,?,0)',
                       (data['event_id'], data['timestamp'], json.dumps(data).encode()))
    app.close()
    monkeypatch.setattr(telemetry, '__version__', '1.2.3')
    next_app = create()
    next_app.start()
    assert requests.get(timeout=2)[0] == 'report'
    assert requests.get(timeout=2) == ('crash', original)
    _wait_for_idle(next_app)
    assert requests.empty()


def _wait_for_idle(app):
    sender = app._sender
    if sender:
        sender.join(timeout=2)
        assert not sender.is_alive()


def test_rejection_is_never_retried_or_mistaken_for_acknowledgement(clients, monkeypatch):
    from baseskiff import telemetry

    create, requests = clients
    app = create()
    app.configure(crashes=True)
    monkeypatch.setattr(telemetry.http, 'post_json', lambda *args: (200, b'{"code":10422}', None))
    app.exception(RuntimeError())
    _wait_for_idle(app)
    with sqlite3.connect(app.store.path) as db:
        assert db.execute('SELECT count(*) FROM crashes').fetchone()[0] == 1
    app.close()
    def send(endpoint, body):
        requests.put(endpoint)
        return 200, b'{"code":0}', None

    monkeypatch.setattr(telemetry.http, 'post_json', send)
    reopened = create()
    reopened.start()
    _wait_for_idle(reopened)
    assert requests.get_nowait() == 'report'
    assert requests.empty()


def test_concurrent_launches_claim_a_pending_crash_only_once(clients, monkeypatch):
    from baseskiff import telemetry

    create, requests = clients
    entered, release = Event(), Event()

    def blocked(endpoint, body):
        if endpoint == 'report':
            return 200, b'{"code":0}', None
        requests.put(json.loads(body)['event_id'])
        entered.set()
        release.wait(3)
        return 200, b'{"code":0}', None

    monkeypatch.setattr(telemetry.http, 'post_json', blocked)
    app = create()
    app.configure(crashes=True)
    app.exception(AssertionError(), fatal=True)
    app.close()
    first, second = create(), create()
    try:
        first.start()
        assert entered.wait(1)
        second.start()
        requests.get(timeout=1)
        with pytest.raises(Empty):
            requests.get(timeout=0.15)
    finally:
        release.set()
    _wait_for_idle(first)


def test_rate_limit_survives_relaunch_and_is_independent_per_endpoint(clients, monkeypatch):
    from baseskiff import telemetry

    create, requests = clients
    app = create()
    app.configure(crashes=True)
    for _ in range(2):
        app.exception(RuntimeError(), fatal=True)
    app.close()

    def throttled(endpoint, body):
        requests.put(endpoint)
        return (429, b'', '120') if endpoint == 'crash' else (200, b'{"code":0}', None)

    monkeypatch.setattr(telemetry.http, 'post_json', throttled)
    first = create()
    first.start()
    assert requests.get(timeout=2) == 'report'
    assert requests.get(timeout=2) == 'crash'
    with pytest.raises(Empty):
        requests.get(timeout=0.15)
    first.close()
    second = create()
    second.start()
    assert requests.get(timeout=2) == 'report'
    with pytest.raises(Empty):
        requests.get(timeout=0.15)
    second.configure(crashes=False)
    _wait_for_idle(second)


def test_unavailable_platform_metadata_does_not_break_launch(clients, monkeypatch):
    import platform

    create, requests = clients
    app = create()

    def broken_platform():
        raise OSError('unavailable platform probe')

    monkeypatch.setattr(platform, 'machine', broken_platform)
    app.start()
    _wait_for_idle(app)
    assert requests.get_nowait()[0] == 'report'


def test_another_window_revoking_and_reenabling_does_not_revive_an_old_retry(clients, monkeypatch):
    from baseskiff import telemetry

    create, requests = clients
    first, other = create(), create()
    first.configure(crashes=True)
    installation = first.store.consent().installation_id
    release = Event()

    def lost_reply(endpoint, body):
        requests.put(endpoint)
        release.wait(timeout=2)
        raise TimeoutError()

    monkeypatch.setattr(telemetry.http, 'post_json', lost_reply)
    monkeypatch.setattr(telemetry, '_retry_delay', lambda *_: 0)
    first.exception(AssertionError())
    try:
        assert requests.get(timeout=2) == 'crash'
        other.configure(crashes=False)
        other.configure(crashes=True)
    finally:
        release.set()
    _wait_for_idle(first)
    assert other.store.consent().installation_id == installation
    assert requests.empty()
