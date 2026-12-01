from baseskiff.sql_language import diagnose, format_sql, refactor


def test_diagnostics_preserve_parse_errors_and_unsupported_commands():
    result = diagnose('SELECT (', 'SQLite')
    assert result['errors']
    assert result['errors'][0]['line'] >= 1
    assert not diagnose('DELIMITER $$', 'MySQL')['supported']


def test_ast_table_refactor_preserves_literals_ctes_and_alias_bindings():
    sql = "WITH original AS (SELECT 1 AS id) SELECT physical.id, 'physical', original.id FROM physical JOIN original ON physical.id=original.id -- physical comment"
    result = refactor(sql, 'PostgreSQL', 'table', 'physical', 'new table')
    assert result['changes'] == 1
    assert '"new table" AS physical' in result['sql']
    assert "'physical'" in result['sql']
    assert 'WITH original AS' in result['sql']
    assert result['requires_review']
    assert refactor('WITH physical AS (SELECT 1) SELECT * FROM physical', 'PostgreSQL', 'table', 'physical', 'renamed')['changes'] == 0


def test_formatter_and_unsupported_refactors():
    import pytest
    assert 'SELECT' in format_sql('select 1 as x', 'Oracle')
    with pytest.raises(ValueError):
        refactor("EXECUTE IMMEDIATE 'SELECT * FROM physical'", 'Oracle', 'table', 'physical', 'renamed')
    with pytest.raises(ValueError):
        refactor('SELECT x FROM t', 'SQLite', 'column', 'x', 'y')
