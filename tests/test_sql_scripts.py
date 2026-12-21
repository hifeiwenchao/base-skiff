import os
import sqlite3
from decimal import Decimal

import pytest

from baseskiff.models import Connection, QueryResult
from baseskiff.sql_scripts import ScriptRunner


class Service:
    def __init__(self):
        self.connection = Connection(name='scripts', kind='SQLite')
        self.calls = []
    def _connection(self, connection_id):
        assert connection_id == self.connection.id
        return self.connection
    def execute(self, connection_id, query, cancel_token=None):
        self.calls.append(query)
        if 'missing' in query:
            raise RuntimeError('missing table')
        return QueryResult(columns=['value'], rows=[{'value':Decimal('1.234567890123456789')}, {'value':b'\xff'}], affected=2, total=2)


def test_multiple_results_and_typed_pagination_never_reexecute():
    service = Service()
    runner = ScriptRunner(service)
    try:
        result = runner.run(service.connection.id, "SELECT ';' AS literal; SELECT 2;")
        assert result['completed'] == 2
        assert len(result['results']) == 2
        page = runner.result_page(result['script_id'], 0, 1, 1)
        assert page.rows == [{'value':b'\xff'}]
        assert len(service.calls) == 2
        runner.release(result['script_id'])
        with pytest.raises(KeyError):
            runner.result_page(result['script_id'], 0)
    finally:
        runner.close_all()


def test_script_stops_after_failed_statement_and_preserves_first_result():
    service = Service()
    runner = ScriptRunner(service)
    try:
        result = runner.run(service.connection.id, 'SELECT 1; SELECT * FROM missing; SELECT 3')
        assert result['state'] == 'failed'
        assert result['completed'] == 1
        assert result['failed']['index'] == 1
        assert len(service.calls) == 2
        assert runner.result_page(result['script_id'], 0).rows[0]['value'] == Decimal('1.234567890123456789')
    finally:
        runner.close_all()


def test_procedural_and_transaction_scripts_are_rejected_before_execution():
    service = Service()
    runner = ScriptRunner(service)
    try:
        for script in ('BEGIN; SELECT 1; COMMIT;', 'CREATE TRIGGER t AFTER INSERT ON x BEGIN SELECT 1; END;'):
            with pytest.raises(ValueError):
                runner.run(service.connection.id, script)
        assert service.calls == []
    finally:
        runner.close_all()


def test_parameterized_manual_script_does_not_commit_caller_session():
    service = Service()
    service.sql_session_describe = lambda session_id: {'connection_id':service.connection.id, 'state':'active'}
    calls = []
    def execute(session_id, sql, parameters=(), cancel_token=None):
        calls.append((session_id, parameters))
        return QueryResult(columns=['x'], rows=[{'x':parameters[0]}], total=1)
    service.sql_session_execute = execute
    service.sql_session_commit = lambda *_: pytest.fail('caller session must never commit automatically')
    runner = ScriptRunner(service)
    try:
        result = runner.run(service.connection.id, 'SELECT ? AS x; SELECT ? AS x', [[1], [2]], 'caller')
        assert result['completed'] == 2
        assert not result['auto_commit']
        assert calls == [('caller',[1]), ('caller',[2])]
    finally:
        runner.close_all()


def test_actual_analysis_uses_real_execution_prefix_and_readonly_session(monkeypatch):
    from contextlib import contextmanager

    from baseskiff.adapters import SQLAdapter
    service = Service()
    service.connection.kind = 'PostgreSQL'
    calls = []
    @contextmanager
    def session(self, token=None):
        assert self.connection.read_only
        calls.append('session')
        yield object()
    def query(self, db, sql, values=()):
        calls.append(sql)
        return QueryResult(columns=['plan'], rows=[{'plan':'Actual Rows: 3'}])
    monkeypatch.setattr(SQLAdapter, 'session', session)
    monkeypatch.setattr(SQLAdapter, '_query', query)
    runner = ScriptRunner(service)
    try:
        result = runner.actual_analyze(service.connection.id, 'SELECT 1')
        assert result.rows[0]['plan'] == 'Actual Rows: 3'
        assert calls == ['session', 'EXPLAIN (ANALYZE, FORMAT JSON) SELECT 1']
        with pytest.raises(ValueError):
            runner.actual_analyze(service.connection.id, 'DELETE FROM items')
    finally:
        runner.close_all()


def test_cache_private_permissions_and_capacity_eviction():
    import stat
    service = Service()
    runner = ScriptRunner(service, max_runs=1)
    try:
        first = runner.run(service.connection.id, 'SELECT 1')
        path = runner._runs[first['script_id']]['paths'][0]
        assert path.is_file()
        if os.name != 'nt':
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        runner.run(service.connection.id, 'SELECT 2')
        assert not path.exists()
        with pytest.raises(KeyError):
            runner.result_page(first['script_id'], 0)
    finally:
        runner.close_all()


def test_actual_sqlite_script_commits_each_statement_and_keeps_late_failure(tmp_path):
    from baseskiff.adapters import SQLAdapter
    service = Service()
    path = tmp_path / 'script.sqlite'
    sqlite3.connect(path).close()
    service.connection.path = str(path)
    service.execute = lambda connection_id, query, cancel_token=None: SQLAdapter(service.connection).execute(query, cancel_token)
    runner = ScriptRunner(service)
    try:
        result = runner.run(service.connection.id, "CREATE TABLE items(value TEXT); INSERT INTO items VALUES('a;b'); SELECT * FROM items; SELECT * FROM missing")
        assert result['completed'] == 3
        assert result['state'] == 'failed'
        assert runner.result_page(result['script_id'], 2).rows == [{'value':'a;b'}]
        with sqlite3.connect(path) as db:
            assert db.execute('SELECT value FROM items').fetchall() == [('a;b',)]
    finally:
        runner.close_all()


def test_parent_cancellation_survives_statement_commit_boundary():
    from baseskiff.cancellation import CancellationToken
    service = Service()
    parent = CancellationToken()
    def execute(connection_id, query, cancel_token=None):
        cancel_token.begin_commit()
        # Cancellation during a statement's commit cannot interrupt that commit,
        # but must still prevent the next statement in the script.
        assert parent.cancel()
        return QueryResult(affected=1)
    service.execute = execute
    runner = ScriptRunner(service)
    try:
        result = runner.run(service.connection.id, 'SELECT 1; SELECT 2', cancel_token=parent)
        assert result['completed'] == 1
        assert result['state'] == 'cancelled'
        assert result['failed']['index'] == 1
    finally:
        runner.close_all()


def test_export_all_cached_rows_is_lossless_and_never_reruns_sql(tmp_path):
    import json

    from baseskiff.native.wire import decode
    service = Service()
    runner = ScriptRunner(service)
    try:
        run = runner.run(service.connection.id,'SELECT 1')
        destination = tmp_path/'result.json'
        report = runner.export_result(run['script_id'],0,destination)
        result = decode(json.loads(destination.read_text()))
        assert result['rows'][0]['value'] == Decimal('1.234567890123456789')
        assert result['rows'][1]['value'] == b'\xff'
        assert report['rows'] == 2
        assert report['scope'] == 'cached_result'
        assert len(service.calls) == 1
        with pytest.raises(FileExistsError):
            runner.export_result(run['script_id'],0,destination)
    finally:
        runner.close_all()


def test_plan_comparison_does_not_execute_queries():
    from baseskiff.sql_scripts import compare_plans
    old = QueryResult(columns=['QUERY PLAN'],rows=[{'QUERY PLAN':[{'Plan':{'Node Type':'Seq Scan','Relation Name':'items','Total Cost':10,'Actual Rows':100}}]}])
    new = QueryResult(columns=['QUERY PLAN'],rows=[{'QUERY PLAN':[{'Plan':{'Node Type':'Index Scan','Relation Name':'items','Total Cost':3,'Actual Rows':20}}]}])
    comparison = compare_plans(old,new)
    assert comparison['changes'][0]['kind'] == 'operator_changed'
    assert comparison['changes'][0]['metrics']['Total Cost']['delta'] == -7
    assert comparison['executed'] is False
    assert comparison == compare_plans(old,new)


def test_plan_comparison_preserves_changed_mysql_text_metrics():
    from baseskiff.sql_scripts import compare_plans
    before = QueryResult(columns=['EXPLAIN'],rows=[{'EXPLAIN':'-> Table scan on items (cost=0.35 rows=1) (actual time=0.010..0.011 rows=1 loops=1)'}])
    after = QueryResult(columns=['EXPLAIN'],rows=[{'EXPLAIN':'-> Table scan on items (cost=0.35 rows=1) (actual time=5.010..8.011 rows=1 loops=1)'}])
    comparison = compare_plans(before,after)
    assert comparison['changes']
    assert any('actual time' in str(change) for change in comparison['changes'])
