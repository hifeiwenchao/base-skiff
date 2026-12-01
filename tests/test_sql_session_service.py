from baseskiff.service import DatabaseService


def test_service_manual_transaction_uses_same_connection_and_history(tmp_path):
    service = DatabaseService(tmp_path)
    connection = service.list_connections()[0]
    service.execute(connection.id, 'CREATE TABLE manual_test(id INTEGER PRIMARY KEY, name TEXT)')
    session = service.sql_session_open(connection.id)['session_id']
    try:
        service.sql_session_begin(session)
        service.sql_session_execute(session, 'INSERT INTO manual_test VALUES (?, ?)', [1, 'draft'])
        assert service.execute(connection.id, 'SELECT * FROM manual_test').rows == []
        service.sql_session_commit(session)
        assert service.execute(connection.id, 'SELECT name FROM manual_test').rows == [{'name': 'draft'}]
        assert any(item.query == 'COMMIT [manual transaction]' for item in service.list_history(connection.id))
    finally:
        service.sql_session_close(session)
        service.sql_sessions.close_all()
