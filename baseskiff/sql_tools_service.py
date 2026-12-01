"""Shared SQL language, scripts, analysis and migration facade."""
from .migrations import MigrationManager
from .models import QueryResult
from .sql_language import diagnose, format_sql, refactor
from .sql_scripts import ScriptRunner, compare_plans


class SQLToolsServiceMixin:
    @property
    def script_runner(self):
        with self._lock:
            if not hasattr(self, '_script_runner'):
                self._script_runner = ScriptRunner(self)
            return self._script_runner

    @property
    def migration_manager(self):
        with self._lock:
            if not hasattr(self, '_migration_manager'):
                self._migration_manager = MigrationManager(self)
            return self._migration_manager

    def sql_diagnose(self, query, engine):
        return diagnose(query, engine)

    def sql_format(self, query, engine):
        return format_sql(query, engine)

    def sql_refactor(self, query, engine, kind, old, new):
        return refactor(query, engine, kind, old, new)

    def sql_run_script(self, connection_id, script, parameters=None, session_id=None, cancel_token=None):
        return self.script_runner.run(connection_id, script, parameters, session_id, cancel_token)

    def sql_result_page(self, script_id, index, offset=0, limit=100):
        return self.script_runner.result_page(script_id, index, offset, limit)

    def sql_release_result(self, script_id):
        return self.script_runner.release(script_id)

    def sql_export_result(self, script_id, index, destination):
        return self.script_runner.export_result(script_id, index, destination)

    def sql_compare_plans(self, before, after):
        before = QueryResult(**before) if isinstance(before, dict) else before
        after = QueryResult(**after) if isinstance(after, dict) else after
        return compare_plans(before, after)

    def sql_actual_analyze(self, connection_id, query, cancel_token=None):
        return self.script_runner.actual_analyze(connection_id, query, cancel_token)

    def migration_create_project(self, directory, name, engine):
        return self.migration_manager.create_project(directory, name, engine)

    def migration_write(self, directory, name, sql, snapshot=None):
        return self.migration_manager.write_migration(directory, name, sql, snapshot)

    def migration_list(self, directory):
        return self.migration_manager.list_migrations(directory)

    def migration_apply(self, connection_id, directory, cancel_token=None):
        return self.migration_manager.apply(connection_id, directory, cancel_token)
