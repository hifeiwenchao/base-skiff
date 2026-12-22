"""Bounded HTTPS POST transport shared by telemetry and user-initiated feedback."""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import sys
from contextlib import suppress
from pathlib import Path

HOST = 'api.feiwenchao.com'
NETWORK_ERRORS = (OSError, http.client.HTTPException)
_MAX_RESPONSE = 64 * 1024


def _tls():
    context = ssl.create_default_context()
    if sys.platform != 'win32' and not context.cert_store_stats()['x509_ca']:
        # A frozen Conda interpreter can point at the build machine's missing CA bundle.
        for bundle in ('/etc/ssl/cert.pem', '/etc/ssl/certs/ca-certificates.crt',
                       '/etc/pki/tls/certs/ca-bundle.crt'):
            if Path(bundle).is_file():
                context.load_verify_locations(bundle)
                break
    return context


def post(host, path, body, content_type, *, timeout=10, cancel_token=None):
    # No cookie jar, redirect handler, stored credentials or cross-host connection reuse.
    connection = http.client.HTTPSConnection(host, timeout=timeout, context=_tls())

    def interrupt():
        sock = connection.sock
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    try:
        if cancel_token:
            cancel_token.bind(interrupt)
            cancel_token.raise_if_cancelled()
            connection.connect()
            cancel_token.raise_if_cancelled()
        connection.request('POST', path, body, {'Content-Type': content_type})
        with connection.getresponse() as response:
            raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raw = b''
            return response.status, raw, response.getheader('Retry-After')
    finally:
        if cancel_token:
            cancel_token.unbind(interrupt)
        connection.close()


def post_json(endpoint, body, *, cancel_token=None, timeout=10):
    return post(HOST, '/api/telemetry/v1/' + endpoint, body, 'application/json',
                timeout=2 if endpoint == 'report' else timeout, cancel_token=cancel_token)


def accepted(status, body):
    if status != 200:
        return None
    try:
        reply = json.loads(body.decode('utf-8'))
    except (ValueError, RecursionError):
        return None
    if isinstance(reply, dict) and type(reply.get('code')) is int and reply['code'] == 0:
        return reply
    return None


def retry_seconds(header):
    if header and header.isascii() and header.isdigit():
        return int(header) if len(header) <= 9 else 10**9
    return 0
