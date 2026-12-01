"""Dialect-aware SQL diagnostics and conservative, scope-aware AST edits."""
import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, ParseError
from sqlglot.optimizer.scope import traverse_scope

DIALECTS = {'SQLite':'sqlite', 'PostgreSQL':'postgres', 'MySQL':'mysql', 'Oracle':'oracle'}


def dialect(engine):
    try:
        return DIALECTS[engine]
    except KeyError:
        raise ValueError('Choose a supported SQL engine.') from None


def parse_sql(sql, engine):
    if not isinstance(sql, str) or not sql.strip() or len(sql.encode('utf-8')) > 1024 * 1024 or '\x00' in sql:
        raise ValueError('Enter SQL text of at most 1 MiB without NUL.')
    return [node for node in sqlglot.parse(sql, read=dialect(engine), error_level=ErrorLevel.RAISE) if node is not None]


def _supported(node):
    # SQLGlot's generic Command fallback is not a parsed AST, and procedural
    # commands require dialect-specific execution delimiters beyond this API.
    roots = (exp.Query, exp.DML, exp.DDL, exp.Alter, exp.Drop, exp.Describe, exp.Show, exp.Set, exp.Transaction, exp.Commit, exp.Rollback, exp.Use)
    return isinstance(node, roots) and not any(isinstance(value, exp.Command) for value in node.walk())


def diagnose(sql, engine):
    dialect(engine)
    try:
        nodes = parse_sql(sql, engine)
    except ParseError as error:
        errors = [{'message':item.get('description', str(error)), 'line':item.get('line', 1),
                   'column':item.get('col', 1), 'highlight':item.get('highlight', '')} for item in error.errors]
        return {'engine':engine, 'supported':True, 'valid':False, 'errors':errors, 'statements':0}
    except ValueError as error:
        return {'engine':engine, 'supported':True, 'valid':False,
                'errors':[{'message':str(error), 'line':1, 'column':1, 'highlight':''}], 'statements':0}
    supported = all(_supported(node) for node in nodes)
    return {'engine':engine, 'supported':supported, 'valid':supported and bool(nodes),
            'errors':[] if supported else [{'message':'This dialect statement has no supported AST.', 'line':1, 'column':1, 'highlight':''}],
            'statements':len(nodes), 'parser':'sqlglot'}


def format_sql(sql, engine):
    nodes = parse_sql(sql, engine)
    if not all(_supported(node) for node in nodes):
        raise ValueError('Formatting is unavailable for unsupported statement syntax.')
    return ';\n\n'.join(node.sql(dialect=dialect(engine), pretty=True) for node in nodes)


def refactor(sql, engine, kind, old, new):
    """Rename physical SELECT sources, preserving their stable reference aliases.

    CTE references are scopes, not physical tables. Literal/dynamic SQL is never
    searched. The caller must review generated SQL before executing it.
    """
    if kind != 'table':
        raise ValueError('Only scoped table-source renaming is supported.')
    if any(not isinstance(value, str) or not value or '\x00' in value for value in (old, new)):
        raise ValueError('Enter nonempty literal identifier names without NUL.')
    nodes = parse_sql(sql, engine)
    if len(nodes) != 1 or not isinstance(nodes[0], exp.Query) or not _supported(nodes[0]):
        raise ValueError('Refactoring requires a single SELECT query; dynamic/procedural SQL is unsupported.')
    node = nodes[0]
    if any(isinstance(value, exp.Into) for value in node.walk()):
        raise ValueError('SELECT INTO is not supported by the refactor tool.')
    changes, seen = 0, set()
    for scope in traverse_scope(node):
        for alias, (_source_node, source) in scope.selected_sources.items():
            if not isinstance(source, exp.Table) or source.name != old or id(source) in seen:
                continue
            # Multi-part column qualifiers cannot be retained by a local alias.
            if any(column.table == old and (column.db or column.catalog) for column in scope.columns):
                raise ValueError('Fully qualified column references require manual refactoring.')
            seen.add(id(source))
            if not source.alias:
                source.set('alias', exp.TableAlias(this=source.this.copy()))
            source.set('this', exp.to_identifier(new, quoted=True))
            changes += 1
    return {'sql':node.sql(dialect=dialect(engine), pretty=True), 'changes':changes,
            'requires_review':True, 'kind':kind, 'parser':'sqlglot'}
