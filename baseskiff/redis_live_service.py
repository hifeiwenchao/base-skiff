"""Bounded Redis live sessions with captured connection/database identity."""
from .redis_sessions import RedisSessionRegistry
from .redis_topology import inspect_topology


class RedisLiveServiceMixin:
    @property
    def redis_sessions(self):
        with self._lock:
            if not hasattr(self, '_redis_sessions'):
                self._redis_sessions = RedisSessionRegistry(self._redis_adapter)
            return self._redis_sessions

    def redis_topology(self, connection_id, *, database=None):
        return inspect_topology(self._redis_adapter(connection_id, database=database))

    def redis_subscribe(self, connection_id, channels, patterns=(), *, database=None):
        return self.redis_sessions.subscribe(connection_id, channels, patterns, database=database)

    def redis_poll(self, session_id, limit=100, timeout=0):
        return self.redis_sessions.poll(session_id, limit, timeout)

    def redis_stop(self, session_id):
        return self.redis_sessions.stop(session_id)

    def redis_export_messages(self, session_id, destination):
        return self.redis_sessions.export_messages(session_id, destination)

    def redis_publish(self, connection_id, channel, message, *, database=None):
        return self.redis_sessions.publish(connection_id, channel, message, database=database)

    def redis_stream(self, connection_id, key, operation, args=None, *, database=None):
        return self.redis_sessions.stream(connection_id, key, operation, args or {}, database=database)
