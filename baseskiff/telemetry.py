"""Opt-in desktop startup counts and content-free exception diagnostics."""
from __future__ import annotations

import platform
import random
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from . import __version__
from . import telemetry_http as http
from . import telemetry_payload as payload
from .telemetry_store import CRASH_TTL, MAX_CRASHES, Consent, TelemetryStore

_LIMITS = {'report': 4096, 'crash': payload.MAX_CRASH_BYTES}
_BACKOFF = (5, 30)
_STORAGE_ERRORS = (OSError, sqlite3.Error)


def _outcome(status, body):
    if status == 429 or 500 <= status < 600:
        return 'retry'
    return 'accepted' if http.accepted(status, body) else 'rejected'


def _retry_delay(attempt, retry_after):
    return max(http.retry_seconds(retry_after), _BACKOFF[attempt]) + random.random()


@dataclass
class _Delivery:
    endpoint: str
    grant: str
    event_id: str
    occurred: int
    body: bytes
    due: float = 0
    attempt: int = 0

    @property
    def expires(self):
        return self.occurred + (86400 if self.endpoint == 'report' else CRASH_TTL)


class Telemetry:
    """One instance per app process. Only a desktop launch explicitly calls start()."""

    def __init__(self, data_dir):
        self.store = TelemetryStore(data_dir)
        self._condition = threading.Condition()
        self._queue = {}
        self._started = False
        self._closed = False
        self._sender = None

    def _consent(self):
        try:
            return self.store.consent()
        except _STORAGE_ERRORS:
            return Consent()

    def settings(self, *, native=False):
        return self._options(self.store.consent(), native)

    def _options(self, state, native):
        result = {'startup': bool(state.startup), 'crashes': bool(state.crashes)}
        if native and state.crashes and payload.VERSION.fullmatch(__version__):
            try:
                marker = self.store.marker_prefix(state.crashes, __version__)
                if marker:
                    result['marker'] = marker
            except _STORAGE_ERRORS:
                pass
        return result

    @contextmanager
    def monitor(self):
        """Chain existing Python hooks. Qt can keep running after a slot raises."""
        previous, previous_thread = sys.excepthook, threading.excepthook

        def callback(kind, error, traceback):
            try:
                self.exception(error)
            finally:
                previous(kind, error, traceback)

        def thread_failed(args):
            try:
                if args.thread is not self._sender:
                    self.exception(args.exc_value)
            finally:
                previous_thread(args)

        sys.excepthook, threading.excepthook = callback, thread_failed
        try:
            yield
        except Exception as error:
            self.exception(error, fatal=True)
            raise
        finally:
            if sys.excepthook is callback:
                sys.excepthook = previous
            if threading.excepthook is thread_failed:
                threading.excepthook = previous_thread
            self.close()

    def configure(self, startup, crashes, *, native=False):
        state = self.store.configure(startup, crashes)
        with self._condition:
            for key, item in list(self._queue.items()):
                if item.grant not in (state.startup, state.crashes):
                    del self._queue[key]
            self._condition.notify()
        return self._options(state, native)

    def start(self, *, launch=True):
        with self._condition:
            if self._started or self._closed:
                return
            self._started = True
        state = self._consent()
        if launch and state.startup:
            try:
                self._record(state, 'report', event='startup')
            except (OSError, ValueError, RuntimeError):
                pass
        if state.crashes:
            try:
                self._import_markers(state)
                if not launch:
                    return
                for key, occurred, body, due in self.store.pending(state.crashes):
                    if payload.valid_crash(body, state.installation_id, key, occurred):
                        self._enqueue(_Delivery('crash', state.crashes, key, occurred, body, due))
                    else:
                        self.store.finish(key)
            except _STORAGE_ERRORS:
                pass

    def _import_markers(self, state):
        now = int(time.time())
        for path, event_id, version, occurred in self.store.native_markers(state.crashes):
            if payload.VERSION.fullmatch(version) and now - CRASH_TTL <= occurred <= now + 300:
                level, kind, message = payload.NATIVE_FAULTS[path.suffix]
                body = payload.encode(state.installation_id, event_id, occurred, version,
                                      os='macos', level=level, exception={'type': kind, 'message': message})
                self.store.save(state.crashes, event_id, occurred, body)
            path.unlink(missing_ok=True)

    def exception(self, error, *, fatal=False):
        if self._closed or not isinstance(error, Exception):
            return
        try:
            state = self._consent()
            if state.crashes:
                self._record(state, 'crash', level='fatal' if fatal else 'error',
                             exception=payload.exception_info(error),
                             runtime={'name': 'python', 'version': platform.python_version()})
        except Exception:
            # Diagnostics must never replace the exception that triggered the hook.
            pass

    def unexpected(self, error):
        # Handled SQL, connection, input and cancellation errors are routine user operations.
        if type(error) in (AssertionError, AttributeError, IndexError, UnboundLocalError, RecursionError):
            self.exception(error)

    def _record(self, state, endpoint, **fields):
        event_id = str(uuid.uuid4())
        occurred = int(time.time())
        body = payload.encode(state.installation_id, event_id, occurred, __version__,
                              **payload.environment(), **fields)
        if len(body) > _LIMITS[endpoint] or not payload.VERSION.fullmatch(__version__):
            return
        grant = state.startup
        if endpoint == 'crash':
            grant = state.crashes
            try:
                if not self.store.save(grant, event_id, occurred, body) or fields['level'] == 'fatal':
                    return
            except _STORAGE_ERRORS:
                return
        self._enqueue(_Delivery(endpoint, grant, event_id, occurred, body))

    def _enqueue(self, item):
        with self._condition:
            if self._closed or item.due > item.expires:
                return
            if item.endpoint == 'crash':
                pending = [key for key, task in self._queue.items() if task.endpoint == 'crash']
                if len(pending) >= MAX_CRASHES:
                    del self._queue[pending[0]]
            self._queue[item.event_id] = item
            if self._sender is None:
                self._sender = threading.Thread(target=self._run, name='baseskiff-reports', daemon=True)
                try:
                    self._sender.start()
                except RuntimeError:
                    self._sender = None
                    self._queue.clear()
                    return
            self._condition.notify()

    def _run(self):
        while True:
            with self._condition:
                if self._closed or not self._queue:
                    self._sender = None
                    return
                item = min(self._queue.values(), key=lambda task: task.due)
                delay = item.due - time.time()
                if delay > 0:
                    self._condition.wait(delay)
                    continue
                del self._queue[item.event_id]
            try:
                self._deliver(item)
            except _STORAGE_ERRORS:
                pass

    def _deliver(self, item):
        startup = item.endpoint == 'report'
        if not item.occurred - 300 <= int(time.time()) <= item.expires:
            if not startup:
                self.store.finish(item.event_id)
            return
        allowed = self.store.claim(item.grant, item.event_id, startup=startup)
        if allowed is None or self._closed:
            return
        if allowed:
            item.due = allowed
            self._enqueue(item)
            return
        try:
            status, body, retry_after = http.post_json(item.endpoint, item.body)
            outcome = _outcome(status, body)
        except http.NETWORK_ERRORS:
            status, outcome, retry_after = 0, 'retry', None
        if outcome == 'retry':
            item.due = time.time() + _retry_delay(min(item.attempt, len(_BACKOFF) - 1), retry_after)
            active = self.store.defer(item.grant, item.event_id, item.due, throttled=status == 429)
            if active and item.attempt < len(_BACKOFF):
                item.attempt += 1
                self._enqueue(item)
        elif not startup and outcome == 'accepted':
            self.store.finish(item.event_id)
        elif not startup:
            # Preserve an unacknowledged report until expiry, but do not retry a permanent rejection.
            self.store.defer(item.grant, item.event_id, item.expires + 1)

    def close(self):
        with self._condition:
            self._closed = True
            self._queue.clear()
            self._condition.notify()
