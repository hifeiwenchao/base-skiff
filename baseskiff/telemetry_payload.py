"""The only fields that may leave the application in a diagnostic report."""
from __future__ import annotations

import builtins
import json
import platform
import re
import sys
import uuid

APP_ID = 'base-skiff'
MAX_CRASH_BYTES = 256 * 1024
VERSION = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._+-]{0,63}')
NATIVE_FAULTS = {
    '.exception': ('fatal', 'NSException', 'Uncaught native exception'),
    '.worker': ('error', 'WorkerDisconnected', 'Local database service disconnected unexpectedly'),
}
_OS = {'win32': 'windows', 'darwin': 'macos', 'linux': 'linux', 'freebsd': 'freebsd'}
_ARCH = {
    'amd64': 'amd64', 'x86_64': 'amd64', 'x86': '386', 'i386': '386', 'i686': '386',
    'arm64': 'arm64', 'aarch64': 'arm64', 'arm': 'arm', 'armv7l': 'arm', 'riscv64': 'riscv64',
}
_ERROR_TYPES = {name: kind for name, kind in vars(builtins).items()
                if isinstance(kind, type) and issubclass(kind, Exception)}
_MESSAGE = 'Unexpected application exception'
_FRAME = re.compile(r'baseskiff(?:\.[A-Za-z_][A-Za-z_0-9]*){2,12}:[0-9]{1,9}')


def valid_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value, version=4)) == value
    except ValueError:
        return False


def environment():
    os_name = _OS.get(sys.platform, 'other')
    fields = {'os': os_name}
    try:
        fields['arch'] = _ARCH.get(platform.machine().lower(), 'other')
        # Custom kernel releases can include host or user names. Keep numeric components only.
        release = platform.mac_ver()[0] if os_name == 'macos' else platform.release()
        version = re.match(r'[0-9]+(?:\.[0-9]+)*', release)
        if version and len(version[0]) <= 64:
            fields['os_version'] = version[0]
    except (OSError, ValueError):
        pass
    return fields


def exception_info(error):
    # Never format exceptions or tracebacks. Both can include SQL, paths or credentials.
    kind = type(error)
    name = kind.__name__ if _ERROR_TYPES.get(kind.__name__) is kind else 'Exception'
    info = {'type': name, 'message': _MESSAGE}
    frames = []
    trace = error.__traceback__
    while trace is not None and len(frames) < 24:
        frame = trace.tb_frame
        module = frame.f_globals.get('__name__', '')
        if isinstance(module, str):
            location = f'{module}.{frame.f_code.co_name}:{trace.tb_lineno}'
            if len(location) <= 256 and _FRAME.fullmatch(location):
                frames.append(location)
        trace = trace.tb_next
    if frames:
        info['stack_trace'] = '\n'.join(reversed(frames))
    return info


def encode(installation_id, event_id, occurred, version, **fields):
    payload = dict(app_id=APP_ID, installation_id=installation_id, event_id=event_id,
                   timestamp=occurred, version=version, **fields)
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def valid_crash(body, installation_id, event_id, occurred):
    """Check the allowlist again on disk replay, including the nested exception and runtime."""
    if not valid_id(event_id) or len(body) > MAX_CRASH_BYTES:
        return False
    try:
        data = json.loads(body.decode('utf-8'))
        version, level, error = data['version'], data['level'], data['exception']
        if not VERSION.fullmatch(version) or level not in ('fatal', 'error'):
            return False
        kind = error['type']
        if kind in _ERROR_TYPES:
            details = {'type': kind, 'message': _MESSAGE}
            if 'stack_trace' in error:
                frames = error['stack_trace'].split('\n')
                if len(frames) > 24 or not all(len(f) <= 256 and _FRAME.fullmatch(f) for f in frames):
                    return False
                details['stack_trace'] = error['stack_trace']
            runtime = data['runtime']['version']
            if not VERSION.fullmatch(runtime):
                return False
            fields = {'os': data['os']}
            if data['os'] not in _OS.values() and data['os'] != 'other':
                return False
            if 'arch' in data:
                if data['arch'] not in _ARCH.values() and data['arch'] != 'other':
                    return False
                fields['arch'] = data['arch']
            if 'os_version' in data:
                release = data['os_version']
                if len(release) > 64 or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)*', release):
                    return False
                fields['os_version'] = release
            fields.update(level=level, exception=details, runtime={'name': 'python', 'version': runtime})
        else:
            if (level, kind, error['message']) not in NATIVE_FAULTS.values():
                return False
            fields = dict(os='macos', level=level, exception={'type': kind, 'message': error['message']})
        # Rebuilding the canonical bytes also rejects duplicate, extra, or mismatched fields.
        return body == encode(installation_id, event_id, occurred, version, **fields)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return False
