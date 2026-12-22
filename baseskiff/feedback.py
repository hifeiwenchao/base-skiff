"""User-initiated feedback. Drafts, signed forms and screenshots never go to local storage."""
from __future__ import annotations

import json
import math
import random
import time
from collections import Counter
from threading import Event, Lock

from . import telemetry_http as http
from .cancellation import CancellationToken
from .feedback_images import Upload, prepare_image
from .telemetry_payload import APP_ID, valid_id

_SUBMIT = 'feedback/submit'
_TOKEN = 'oss_token'
# Reserve time for the server's 45-second image check, binding and receipt.
_IMAGE_SUBMIT_TIMEOUT = 60
_MESSAGES = {
    'content': ('请填写 1–2000 个字符的反馈，或添加截图。', 'Enter 1–2,000 characters or add a screenshot.'),
    'email': ('请填写单个有效邮箱，或留空。', 'Enter a single valid email address or leave it blank.'),
    'image': ('请选择最多 3 张静态 PNG、JPEG 或 WebP，每张不超过 5 MiB、8192 像素边长和 2000 万像素。',
              'Choose up to 3 still PNG, JPEG or WebP files. Each must be at most 5 MiB, 8,192 pixels per side and 20 MP.'),
    'changed': ('截图已更改，请移除并重新选择。', 'A screenshot changed. Remove it and select it again.'),
    'confirm': ('请先确认截图可以公开展示。', 'Confirm that the screenshots can be shared publicly.'),
    'upload': ('截图上传失败。可重试，或移除截图后仅提交文字。',
               'Screenshot upload failed. Retry, or remove screenshots to send text only.'),
    'unavailable': ('反馈服务暂时不可用，请稍后重试。', 'Feedback is unavailable. Try again later.'),
    'invalid': ('请检查反馈内容、邮箱和截图后重试。', 'Check the feedback, email and screenshots and try again.'),
    'conflict': ('此请求已提交。请关闭窗口后新建反馈。', 'Already submitted. Close and reopen to start new feedback.'),
    'unknown': ('尚未收到回执。重试将原样提交这条反馈。', 'Receipt pending. Retry to resend the same feedback.'),
    'limited': ('请求频繁，请在 {} 秒后重试。', 'Too many requests. Retry in {} seconds.'),
}


def _error(code, *, locked=False, delay=0):
    zh, en = _MESSAGES[code]
    return {'error': code, 'zh': zh.format(delay), 'en': en.format(delay),
            'locked': locked, 'retry_after': delay}


class _Failure(Exception):
    def __init__(self, code, **options):
        super().__init__(code)
        self.result = _error(code, **options)


def _fields(request_id, category, content, email, has_images):
    if not valid_id(request_id) or category not in ('bug', 'suggestion', 'other'):
        raise _Failure('invalid')
    if (not isinstance(content, str) or len(content) > 2000 or not (content or has_images)
            or (content and not content.strip())
            or any((ord(c) < 32 and c not in '\r\n\t') or ord(c) == 127 for c in content)):
        raise _Failure('content')
    data = {'request_id': request_id, 'category': category}
    if content:
        data['content'] = content
    if not isinstance(email, str) or len(email) > 254 or email != email.strip():
        raise _Failure('email')
    if email:
        from email_validator import EmailNotValidError, validate_email
        try:
            validate_email(email, check_deliverability=False)
        except EmailNotValidError:
            raise _Failure('email') from None
        data['email'] = email
    return data


def _wait(token, seconds):
    wake = Event()
    callback = wake.set
    token.bind(callback)
    try:
        wake.wait(seconds)
        token.raise_if_cancelled()
    finally:
        token.unbind(callback)


class FeedbackClient:
    """The UI retains the exact prepared submission until it receives a receipt."""

    def __init__(self):
        self._lock = Lock()
        self._limits = {}
        self._uploads = {}

    @staticmethod
    def preview(path):
        try:
            image = prepare_image(path)
        except (TypeError, ValueError, OSError):
            return _error('image')
        return {'digest': image.digest, 'thumbnail': image.thumbnail, 'size': len(image.body)}

    def _check_limit(self, endpoint):
        remaining = math.ceil(self._limits.get(endpoint, 0) - time.monotonic())
        if remaining > 0:
            raise _Failure('limited', locked=endpoint == _SUBMIT, delay=remaining)

    def _request(self, endpoint, data, token):
        body = json.dumps({'app_id': APP_ID, **data}, ensure_ascii=False, separators=(',', ':')).encode()
        if len(body) > 32768:
            raise _Failure('invalid')
        submitting = endpoint == _SUBMIT
        timeout = _IMAGE_SUBMIT_TIMEOUT if submitting and data.get('upload_ids') else 10
        for attempt in range(3):
            token.raise_if_cancelled()
            self._check_limit(endpoint)
            try:
                status, raw, retry = http.post_json(endpoint, body, cancel_token=token, timeout=timeout)
            except http.NETWORK_ERRORS:
                status, raw, retry = 0, b'', None
            reply = http.accepted(status, raw)
            if reply and isinstance(reply.get('data'), dict):
                return reply['data']
            token.raise_if_cancelled()
            if status == 409:
                raise _Failure('conflict', locked=True)
            if status == 429:
                self._limits[endpoint] = time.monotonic() + max(1, http.retry_seconds(retry))
                self._check_limit(endpoint)
            if status and not 500 <= status < 600:
                if 400 <= status < 500:
                    if not submitting:
                        raise _Failure('upload')
                    raise _Failure('unavailable' if status == 403 else 'invalid')
                break
            delay = max(1 + attempt * 2, http.retry_seconds(retry))
            if delay > 8 or attempt == 2:
                if delay > 8:
                    self._limits[endpoint] = time.monotonic() + delay
                break
            _wait(token, delay + random.random())
        raise _Failure('unknown' if submitting else 'upload', locked=submitting)

    def _attachments(self, request_id, screenshots, token):
        # Only confirmed upload IDs and their binding deadlines survive a partial attempt.
        keys, missing = [], []
        occurrences = Counter()
        for selected in screenshots:
            token.raise_if_cancelled()
            image = prepare_image(selected['path'])
            if image.digest != selected['digest']:
                raise _Failure('changed')
            occurrences[image.digest] += 1
            key = (request_id, image.digest, occurrences[image.digest])
            keys.append(key)
            if key not in self._uploads or self._uploads[key][1] <= time.time() + _IMAGE_SUBMIT_TIMEOUT:
                missing.append((key, image))
        self._uploads = {key: self._uploads[key] for key in keys if key in self._uploads}
        if missing:
            self._check_limit('oss')
            data = self._request(_TOKEN, {
                'request_id': request_id, 'scene': 'feedback_screenshot',
                'files': [image.metadata for _, image in missing],
            }, token)
            forms = [Upload.parse(form, image) for form, (_, image) in zip(data['uploads'], missing, strict=True)]
            for form, (key, image) in zip(forms, missing, strict=True):
                token.raise_if_cancelled()
                status, _, retry = form.send(image, token)
                if status == 429:
                    self._limits['oss'] = time.monotonic() + max(1, http.retry_seconds(retry))
                    self._check_limit('oss')
                if status != 201:
                    raise _Failure('upload')
                self._uploads[key] = (form.upload_id, form.bind_until)
        ids = [self._uploads[key][0] for key in keys]
        if len(ids) != len(set(ids)):
            self._uploads.clear()
            raise _Failure('upload')
        if min(self._uploads[key][1] for key in keys) <= time.time() + _IMAGE_SUBMIT_TIMEOUT:
            # A reissued form does not extend the binding deadline of earlier uploads.
            raise _Failure('upload')
        return ids

    def prepare(self, request_id, category, content, email, screenshots, confirmed, cancel_token=None):
        token = cancel_token or CancellationToken()
        token.raise_if_cancelled()
        try:
            fields = _fields(request_id, category, content, email, bool(screenshots))
            if not isinstance(screenshots, list) or len(screenshots) > 3:
                return _error('image')
            if screenshots:
                if confirmed is not True:
                    return _error('confirm')
                with self._lock:
                    fields['upload_ids'] = self._attachments(request_id, screenshots, token)
            return {'submission': fields}
        except _Failure as exc:
            return exc.result
        except (ValueError, KeyError, TypeError, OverflowError, AttributeError, *http.NETWORK_ERRORS):
            token.raise_if_cancelled()
            return _error('upload')

    def submit(self, submission, cancel_token=None):
        token = cancel_token or CancellationToken()
        token.raise_if_cancelled()
        try:
            ids = submission.get('upload_ids', [])
            fields = _fields(submission['request_id'], submission['category'], submission.get('content', ''),
                             submission.get('email', ''), bool(ids))
            if ids:
                if (not isinstance(ids, list) or len(ids) > 3 or not all(map(valid_id, ids))
                        or len(ids) != len(set(ids))):
                    return _error('invalid')
                fields['upload_ids'] = ids
            if fields != submission:
                return _error('invalid')
            with self._lock:
                data = self._request(_SUBMIT, fields, token)
                if not valid_id(data.get('feedback_id')):
                    return _error('unknown', locked=True)
                self._uploads.clear()
                return {'feedback_id': data['feedback_id']}
        except _Failure as exc:
            if exc.result['error'] == 'unavailable':
                # A disabled app or scene invalidates all outstanding upload IDs. Field
                # corrections reuse matching uploads with enough time left to bind.
                with self._lock:
                    self._uploads.clear()
            return exc.result
        except (AttributeError, ValueError, TypeError, KeyError):
            return _error('invalid')
