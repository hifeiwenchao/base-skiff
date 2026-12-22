"""Local screenshot preparation and one-use OSS form uploads for explicit feedback."""
from __future__ import annotations

import hashlib
import io
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import telemetry_http as http
from .telemetry_payload import APP_ID, valid_id

MAX_SIZE = 5 * 1024 * 1024
_FORMATS = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}
_UPLOAD_ORIGIN = f'https://{APP_ID}.oss-cn-shanghai.aliyuncs.com'


@dataclass(frozen=True, repr=False)
class Screenshot:
    digest: str
    content_type: str
    body: bytes
    thumbnail: bytes

    @property
    def metadata(self):
        return {'content_type': self.content_type, 'size': len(self.body)}


def prepare_image(path):
    from PIL import Image, ImageOps

    source = Path(path)
    if not source.is_file() or not 0 < source.stat().st_size <= MAX_SIZE:
        raise ValueError('Invalid screenshot file.')
    with source.open('rb') as stream:
        raw = stream.read(MAX_SIZE + 1)
    if len(raw) > MAX_SIZE:
        raise ValueError('Invalid screenshot size.')
    try:
        with Image.open(io.BytesIO(raw), formats=tuple(_FORMATS)) as image:
            if (max(image.size) > 8192 or image.width * image.height > 20_000_000
                    or getattr(image, 'n_frames', 1) != 1 or getattr(image, 'is_animated', False)):
                raise ValueError('Expected a static screenshot.')
            fmt = image.format
            ImageOps.exif_transpose(image, in_place=True)
            # Rebuild solely from oriented pixels. Never copy comments, EXIF, GPS or file names.
            mode = 'RGBA' if image.has_transparency_data and fmt != 'JPEG' else 'RGB'
            pixels = Image.new(mode, image.size)
            pixels.paste(image.convert(mode))
            encoded = io.BytesIO()
            pixels.save(encoded, format=fmt, quality=92)
            if not 0 < encoded.tell() <= MAX_SIZE:
                raise ValueError('Prepared screenshot is too large.')
            pixels.thumbnail((240, 144))
            thumb = io.BytesIO()
            pixels.save(thumb, format='PNG')
    except (Image.DecompressionBombError, SyntaxError, EOFError, OSError) as exc:
        raise ValueError('Invalid screenshot.') from exc
    # Local-only identity binds the selected preview to the exact file at submission.
    return Screenshot(hashlib.sha256(raw).hexdigest(), _FORMATS[fmt], encoded.getvalue(), thumb.getvalue())


def _deadline(value):
    if not isinstance(value, str) or not value.endswith('Z'):
        raise ValueError('Expected a UTC upload deadline.')
    return datetime.fromisoformat(value).timestamp()


@dataclass(frozen=True, repr=False)
class Upload:
    upload_id: str
    host: str
    fields: dict
    expires: float
    bind_until: float

    @classmethod
    def parse(cls, form, image):
        target = form['upload_url']
        if target not in (_UPLOAD_ORIGIN, _UPLOAD_ORIGIN + '/'):
            raise ValueError('Invalid upload destination.')
        fields = form['fields']
        expires, bind_until = _deadline(form['expires_at']), _deadline(form['bind_expires_at'])
        if (not valid_id(form['upload_id']) or not time.time() < expires < bind_until
                or not isinstance(fields, dict)
                or not all(re.fullmatch(r'[A-Za-z0-9_.-]+', name) and name.lower() != 'file'
                           and isinstance(value, str) for name, value in fields.items())
                or not fields['key'].startswith('incoming/feedback_screenshot/')
                or fields['Content-Type'] != image.content_type
                or fields['success_action_status'] != '201'
                or fields.get('x-oss-signature-version') != 'OSS4-HMAC-SHA256'
                or not all(fields.get(name) for name in ('x-oss-credential', 'x-oss-date', 'policy', 'x-oss-signature'))
                or fields['Cache-Control'] != 'no-store' or fields['x-oss-forbid-overwrite'] != 'true'):
            raise ValueError('Invalid upload form.')
        return cls(form['upload_id'], urlsplit(target).hostname, fields, expires, bind_until)

    def send(self, image, token):
        from urllib3.filepost import encode_multipart_formdata

        # Copy every signed field, including optional security tokens, then append file last.
        parts = [*self.fields.items(), ('file', ('screenshot', image.body, image.content_type))]
        body, content_type = encode_multipart_formdata(parts)
        if time.time() >= self.expires:
            raise ValueError('Expired upload form.')
        return http.post(self.host, '/', body, content_type, timeout=20, cancel_token=token)
