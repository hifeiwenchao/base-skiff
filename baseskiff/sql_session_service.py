"""Persistent SQL session facade shared by Qt and the native RPC worker."""
from __future__ import annotations

from .models import QueryResult
from .sql_sessions import SQLSessionRegistry


class SQLSessionServiceMixin:
    @property
    def sql_sessions(self):
        with self._lock:
            if not hasattr(self, '_sql_sessions'):
                self._sql_sessions = SQLSessionRegistry(self._connection)
            return self._sql_sessions

    def sql_session_open(self, connection_id):
        return self.sql_sessions.open(connection_id)

    def sql_session_describe(self, session_id):
        return self.sql_sessions.describe(session_id)

    def _sql_session_operation(self, session_id, description, function, cancel_token=None):
        state = self.sql_sessions.describe(session_id)
        result = []
        def run(_adapter):
            value = function()
            result.append(value)
            return value if isinstance(value, QueryResult) else QueryResult()
        self._perform(state['connection_id'], description, run, cancel_token=cancel_token)
        return result[0]

    def sql_session_begin(self, session_id):
        return self._sql_session_operation(session_id, 'BEGIN [manual transaction]',
                                           lambda: self.sql_sessions.begin(session_id))

    def sql_session_execute(self, session_id, query, parameters=(), cancel_token=None):
        return self._sql_session_operation(session_id, query,
            lambda: self.sql_sessions.execute(session_id, query, parameters, cancel_token), cancel_token)

    def sql_session_commit(self, session_id, cancel_token=None):
        return self._sql_session_operation(session_id, 'COMMIT [manual transaction]',
            lambda: self.sql_sessions.commit(session_id, cancel_token), cancel_token)

    def sql_session_rollback(self, session_id):
        return self._sql_session_operation(session_id, 'ROLLBACK [manual transaction]',
                                           lambda: self.sql_sessions.rollback(session_id))

    def sql_session_savepoint(self, session_id, name):
        return self._sql_session_operation(session_id, 'SAVEPOINT ' + name,
                                           lambda: self.sql_sessions.savepoint(session_id, name))

    def sql_session_rollback_to(self, session_id, name):
        return self._sql_session_operation(session_id, 'ROLLBACK TO ' + name,
                                           lambda: self.sql_sessions.rollback_to(session_id, name))

    def sql_session_release_savepoint(self, session_id, name):
        return self._sql_session_operation(session_id, 'RELEASE SAVEPOINT ' + name,
                                           lambda: self.sql_sessions.release_savepoint(session_id, name))

    def sql_session_close(self, session_id):
        return self.sql_sessions.close(session_id)
