"""Feedback is user-initiated, independent of diagnostics, and resumable by request ID."""
import io
import json
import uuid
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

import pytest
from PIL import Image, PngImagePlugin

from baseskiff import feedback
from baseskiff.cancellation import CancellationToken, QueryCancelled

OSS_HOST = 'base-skiff.oss-cn-shanghai.aliyuncs.com'


def identifier():
    return str(uuid.uuid4())


def reply(data):
    return 200, json.dumps({'code': 0, 'data': data}).encode(), None


def form(mime, now=None):
    now = now or datetime.now(timezone.utc)
    return {
        'upload_id': identifier(),
        'upload_url': f'https://{OSS_HOST}',
        'expires_at': (now + timedelta(minutes=5)).isoformat().replace('+00:00', 'Z'),
        'bind_expires_at': (now + timedelta(minutes=35)).isoformat().replace('+00:00', 'Z'),
        'fields': {
            'key': 'incoming/feedback_screenshot/' + uuid.uuid4().hex + '.png',
            'Content-Type': mime, 'Cache-Control': 'no-store', 'success_action_status': '201',
            'x-oss-forbid-overwrite': 'true', 'x-oss-signature-version': 'OSS4-HMAC-SHA256',
            'x-oss-credential': 'signed-only', 'x-oss-security-token': 'ephemeral-only',
            'x-oss-date': '20261221T040000Z', 'policy': 'private-policy', 'x-oss-signature': 'signature',
        },
    }


@pytest.fixture
def client(monkeypatch):
    def prohibited(*args, **kwargs):
        pytest.fail('Unexpected HTTP request')

    monkeypatch.setattr(feedback.http, 'post', prohibited)
    return feedback.FeedbackClient()


def image_at(tmp_path, index=0):
    path = tmp_path / f'private-name-{index}.png'
    info = PngImagePlugin.PngInfo()
    info.add_text('Comment', 'sensitive metadata')
    Image.new('RGB', (42, 24), (50, index, 126)).save(path, pnginfo=info)
    return str(path)


def select(client, path):
    preview = client.preview(path)
    assert preview['thumbnail'].startswith(b'\x89PNG')
    return {'path': path, 'digest': preview['digest']}


def test_text_only_retries_the_same_body_and_checks_receipt(client, monkeypatch):
    key, receipt = identifier(), identifier()
    prepared = client.prepare(key, 'suggestion', '希望\n保留标签', '', [], False)
    sent = []

    def server(host, path, body, content_type, **kwargs):
        assert host == 'api.feiwenchao.com' and path == '/api/telemetry/v1/feedback/submit'
        assert content_type == 'application/json'
        assert kwargs['timeout'] == 10
        sent.append(body)
        if len(sent) == 1:
            raise TimeoutError()
        if len(sent) == 2:
            return 503, b'proxy', None
        return reply({'feedback_id': receipt})

    monkeypatch.setattr(feedback.http, 'post', server)
    monkeypatch.setattr(feedback, '_wait', lambda *args: None)
    result = client.submit(prepared['submission'])
    assert result == {'feedback_id': receipt}
    assert len(sent) == 3 and len(set(sent)) == 1
    assert json.loads(sent[0]) == {
        'app_id': 'base-skiff', 'request_id': key, 'category': 'suggestion', 'content': '希望\n保留标签'}


@pytest.mark.parametrize(('content', 'email'), [
    ('', ''), ('   ', ''), ('x' * 2001, ''), ('a\x00b', ''), ('a\x7fb', ''),
    ('hello', ' a@example.com'), ('hello', 'Jane <jane@example.com>'), ('hello', 'a\n@example.com'),
])
def test_invalid_feedback_stays_local(client, content, email):
    assert 'error' in client.prepare(identifier(), 'other', content, email, [], False)


def test_selection_requires_confirmation_and_matches_previously_seen_pixels(client, tmp_path):
    path = image_at(tmp_path)
    chosen = select(client, path)
    request_id = identifier()
    assert 'error' in client.prepare(request_id, 'bug', '', '', [chosen], False)
    assert 'error' in client.prepare(request_id, 'bug', '', '', [chosen] * 4, True)
    Image.new('RGB', (20, 20), 'green').save(path)
    assert 'error' in client.prepare(request_id, 'bug', '', '', [chosen], True)
    assert 'error' in client.submit({'request_id': request_id, 'content': 'text', 'path': path})


def test_partial_upload_reissues_only_missing_file_and_uncertain_submit_keeps_ids(
        client, tmp_path, monkeypatch):
    key, receipt = identifier(), identifier()
    files = [select(client, image_at(tmp_path, index)) for index in range(2)]
    grants, posts, submissions = [], [], []

    def server(host, path, body, content_type, **kwargs):
        assert b'private-name' not in body and b'sensitive metadata' not in body
        if path.endswith('/oss_token'):
            data = json.loads(body)
            assert data.keys() == {'app_id', 'request_id', 'scene', 'files'}
            assert (data['app_id'], data['scene'], data['request_id']) == (
                'base-skiff', 'feedback_screenshot', key)
            assert len(data['files']) == (2 if not grants else 1)
            uploads = [form(item['content_type']) for item in data['files']]
            grants.extend(zip(uploads, data['files'], strict=True))
            return reply({'uploads': uploads})
        if path.endswith('/feedback/submit'):
            assert kwargs['timeout'] > 45
            submissions.append(body)
            if len(submissions) <= 3:
                raise TimeoutError()
            return reply({'feedback_id': receipt})
        assert host == OSS_HOST and path == '/'
        assert content_type.startswith('multipart/form-data; boundary=')
        packet = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + content_type.encode() + b'\r\n\r\n' + body)
        parts = list(packet.iter_parts())
        fields = {part.get_param('name', header='Content-Disposition'): part.get_content()
                  for part in parts[:-1]}
        grant, info = grants[len(posts)]
        assert fields == grant['fields']
        file = parts[-1]
        assert file.get_filename() == 'screenshot' and file.get_content_type() == info['content_type']
        assert file.get_param('name', header='Content-Disposition') == 'file'
        pixels = file.get_payload(decode=True)
        assert len(pixels) == info['size']
        assert 'Comment' not in Image.open(io.BytesIO(pixels)).info
        posts.append(grant['upload_id'])
        return (403 if len(posts) == 2 else 201), b'<xml/>', None

    monkeypatch.setattr(feedback.http, 'post', server)
    monkeypatch.setattr(feedback, '_wait', lambda *args: None)
    args = (key, 'bug', '', 'me@example.com', files, True)
    assert 'error' in client.prepare(*args)
    assert not submissions
    prepared = client.prepare(*args)['submission']
    assert prepared['upload_ids'] == [posts[0], posts[2]]
    assert client.submit(prepared)['locked']
    assert client.submit(prepared) == {'feedback_id': receipt}
    assert len(set(submissions)) == 1 and len(grants) == 3
    assert json.loads(submissions[0]) == {
        'app_id': 'base-skiff', 'request_id': key, 'category': 'bug',
        'email': 'me@example.com', 'upload_ids': [posts[0], posts[2]]}


@pytest.mark.parametrize('target', [
    f'http://{OSS_HOST}', 'https://api.feiwenchao.com', f'https://a:password@{OSS_HOST}',
    'https://127.0.0.1', f'https://{OSS_HOST}/path?secret=1', f'https://{OSS_HOST}#x',
    f'https://{OSS_HOST}?', f'https://{OSS_HOST}:443', f'https://{OSS_HOST}.example.com',
    'https://inbox.example.com', 'https://other-app.oss-cn-shanghai.aliyuncs.com',
    'https://base-skiff.oss-cn-shanghai-internal.aliyuncs.com',
    'https://base-skiff.oss-cn-beijing.aliyuncs.com',
])
def test_invalid_form_target_rejected_before_upload(client, tmp_path, monkeypatch, target):
    chosen = select(client, image_at(tmp_path))
    upload = form('image/png')
    upload['upload_url'] = target

    def server(host, path, *args, **kwargs):
        assert path.endswith('/oss_token')
        return reply({'uploads': [upload]})

    monkeypatch.setattr(feedback.http, 'post', server)
    assert 'error' in client.prepare(identifier(), 'other', 'hello', '', [chosen], True)


@pytest.mark.parametrize(('field', 'value'), [
    ('x-oss-signature-version', 'OSS2'), ('x-oss-credential', ''), ('x-oss-date', None),
    ('policy', ''), ('x-oss-signature', None), ('Content-Type', 'image/jpeg'),
    ('file', 'unexpected'), ('x-oss-forbid-overwrite', 'false'),
])
def test_invalid_signed_fields_stop_the_entire_batch(client, tmp_path, monkeypatch, field, value):
    files = [select(client, image_at(tmp_path, i)) for i in range(2)]
    valid, invalid = form('image/png'), form('image/png')
    if value is None:
        del invalid['fields'][field]
    else:
        invalid['fields'][field] = value

    def server(host, path, *args, **kwargs):
        assert path.endswith('/oss_token')
        return reply({'uploads': [valid, invalid]})

    monkeypatch.setattr(feedback.http, 'post', server)
    assert client.prepare(identifier(), 'other', '', '', files, True)['error'] == 'upload'


def test_unbound_bucket_never_silently_removes_screenshots(client, tmp_path, monkeypatch):
    files = [select(client, image_at(tmp_path))]
    key, receipt = identifier(), identifier()
    calls = []

    def server(host, path, body, *args, **kwargs):
        calls.append(path)
        if path.endswith('/oss_token'):
            return 403, b'{"code":10403}', None
        assert json.loads(body)['content'] == 'text'
        return reply({'feedback_id': receipt})

    monkeypatch.setattr(feedback.http, 'post', server)
    assert client.prepare(key, 'other', 'text', '', files, True)['error'] == 'upload'
    assert calls == ['/api/telemetry/v1/oss_token']
    text_only = client.prepare(key, 'other', 'text', '', [], False)['submission']
    assert client.submit(text_only) == {'feedback_id': receipt}


def test_only_refresh_attachments_that_may_expire_during_binding(client, tmp_path, monkeypatch):
    key = identifier()
    files = [select(client, image_at(tmp_path, i)) for i in range(2)]
    issued = []
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(feedback.time, 'time', lambda: now.timestamp())

    def server(host, path, body, *args, **kwargs):
        if path.endswith('/oss_token'):
            request = json.loads(body)
            assert request['request_id'] == key
            assert len(request['files']) == 1
            issued.append(form('image/png', now))
            return reply({'uploads': [issued[-1]]})
        assert path == '/'
        return 201, b'', None

    monkeypatch.setattr(feedback.http, 'post', server)
    client.prepare(key, 'other', '', '', files[:1], True)
    now += timedelta(minutes=20)
    client.prepare(key, 'other', '', '', files, True)
    now += timedelta(minutes=14, seconds=30)
    prepared = client.prepare(key, 'other', '', '', files, True)['submission']
    assert len(issued) == 3
    assert prepared['upload_ids'] == [issued[2]['upload_id'], issued[1]['upload_id']]


def test_correcting_a_rejected_submission_preserves_valid_attachments(client, tmp_path, monkeypatch):
    key, receipt = identifier(), identifier()
    files = [select(client, image_at(tmp_path, i)) for i in range(3)]
    issued = []

    def server(host, path, body, *args, **kwargs):
        if path == '/':
            return 201, b'', None
        data = json.loads(body)
        assert data['request_id'] == key
        if path.endswith('/oss_token'):
            forms = [form('image/png') for _ in data['files']]
            issued.extend(item['upload_id'] for item in forms)
            return reply({'uploads': forms})
        if len(issued) == 2:
            return 422, b'{"code":10422}', None
        assert data['upload_ids'] == [issued[0], issued[2]]
        return reply({'feedback_id': receipt})

    monkeypatch.setattr(feedback.http, 'post', server)
    initial = client.prepare(key, 'bug', '', '', files[:2], True)['submission']
    assert client.submit(initial)['error'] == 'invalid'
    corrected = client.prepare(key, 'bug', '', '', files[::2], True)['submission']
    assert client.submit(corrected) == {'feedback_id': receipt}
    assert len(issued) == 3


def test_feedback_http_errors_do_not_leak_responses_or_bypass_limits(client, monkeypatch):
    attempts = []

    def server(*args, **kwargs):
        attempts.append(args)
        return 429, b'sensitive response', '66'

    monkeypatch.setattr(feedback.http, 'post', server)
    body = client.prepare(identifier(), 'other', '与启动和崩溃无关', '', [], False)['submission']
    result = client.submit(body)
    assert result['retry_after'] >= 66 and 'sensitive' not in str(result)
    assert client.submit(body)['retry_after'] > 60
    assert len(attempts) == 1
    token = CancellationToken()
    token.cancel()
    with pytest.raises(QueryCancelled):
        client.submit(body, cancel_token=token)


@pytest.mark.parametrize('fmt', ['JPEG', 'PNG', 'WEBP'])
def test_screenshots_apply_orientation_and_remove_private_metadata(tmp_path, fmt):
    from baseskiff.feedback_images import prepare_image

    path = tmp_path / 'image'
    exif = Image.Exif()
    exif[0x010E] = 'sensitive metadata'
    exif[0x0112] = 6
    Image.new('RGB', (56, 32), 'green').save(path, format=fmt, exif=exif)
    prepared = prepare_image(path)
    for data in (prepared.body, prepared.thumbnail):
        assert b'sensitive metadata' not in data
        with Image.open(io.BytesIO(data)) as decoded:
            assert decoded.size == (32, 56)
            assert not decoded.getexif()


def test_reject_oversized_mislabeled_or_moving_images(client, tmp_path):
    path = tmp_path / 'screenshot.png'
    path.write_bytes(b'<svg/>')
    assert client.preview(path)['error'] == 'image'
    Image.new('RGB', (8193, 1)).save(path)
    assert client.preview(path)['error'] == 'image'
    Image.new('RGB', (10, 10), 'white').save(
        path, save_all=True, append_images=[Image.new('RGB', (10, 10), 'blue')])
    assert client.preview(path)['error'] == 'image'
    with path.open('wb') as stream:
        stream.truncate(5 * 1024 * 1024 + 1)
    assert client.preview(path)['error'] == 'image'


def test_expired_form_is_never_uploaded_and_conflict_blocks_draft(client, tmp_path, monkeypatch):
    image = select(client, image_at(tmp_path))
    grant = form('image/png')
    grant['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat().replace('+00:00', 'Z')
    calls = []

    def server(host, path, *args, **kwargs):
        calls.append(path)
        if path.endswith('/oss_token'):
            return reply({'uploads': [grant]})
        return 409, b'conflict', None

    monkeypatch.setattr(feedback.http, 'post', server)
    key = identifier()
    assert client.prepare(key, 'other', 'text', '', [image], True)['error'] == 'upload'
    data = client.prepare(key, 'other', 'text', '', [], False)['submission']
    result = client.submit(data)
    assert result['error'] == 'conflict' and result['locked']
    assert calls == ['/api/telemetry/v1/oss_token', '/api/telemetry/v1/feedback/submit']


def test_cancel_during_upload_prevents_next_file_and_submission(client, tmp_path, monkeypatch):
    token = CancellationToken()
    files = [select(client, image_at(tmp_path, i)) for i in range(2)]
    calls = []

    def server(host, path, *args, **kwargs):
        calls.append(path)
        if path.endswith('/oss_token'):
            return reply({'uploads': [form('image/png'), form('image/png')]})
        token.cancel()
        return 201, b'<xml/>', None

    monkeypatch.setattr(feedback.http, 'post', server)
    with pytest.raises(QueryCancelled):
        client.prepare(identifier(), 'other', '', '', files, True, token)
    assert calls == ['/api/telemetry/v1/oss_token', '/']
