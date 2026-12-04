"""Read-only SQL catalogs, normalized schema snapshots and migration previews."""
from contextlib import contextmanager
from dataclasses import asdict, replace

from .adapters import SQLAdapter
from .sql_structure import StructureDraft

_SUPPORTED = {
    'SQLite': {'table', 'view', 'trigger', 'index'},
    'PostgreSQL': {'table', 'view', 'materialized_view', 'sequence', 'function', 'procedure', 'trigger', 'index'},
    'MySQL': {'table', 'view', 'function', 'procedure', 'trigger'},
    'Oracle': {'table', 'view', 'sequence', 'function', 'procedure', 'trigger', 'index'},
}


class CatalogTools:
    def __init__(self, connection_resolver, *, max_objects=5000):
        if max_objects < 1:
            raise ValueError('Catalog limit must be positive.')
        self._resolver = connection_resolver
        self.max_objects = max_objects

    @contextmanager
    def _adapter(self, connection_id):
        connection = replace(self._resolver(connection_id), read_only=True)
        if connection.kind not in _SUPPORTED:
            raise ValueError('SQL catalogs require a SQL connection.')
        if connection.ssh_enabled:
            if connection.kind == 'SQLite':
                raise ValueError('SQLite does not support SSH tunnels.')
            from .ssh import ssh_endpoint
            with ssh_endpoint(connection) as endpoint:
                yield SQLAdapter(connection, endpoint=endpoint)
        else:
            yield SQLAdapter(connection)

    @staticmethod
    def _rows(adapter, db, sql, values=(), limit=5001):
        result = adapter._query(db, sql, values, limit=limit)
        return [{key.lower(): value for key, value in row.items()} for row in result.rows], result.truncated

    def list_objects(self, connection_id, types=None):
        with self._adapter(connection_id) as adapter:
            return self._list(adapter, types)

    def _list(self, adapter, types=None):
        engine = adapter.kind
        requested = _SUPPORTED[engine] if types is None else set(types)
        if not requested <= _SUPPORTED[engine]:
            raise ValueError('Unsupported catalog object type for this engine.')
        if engine == 'SQLite':
            sql = "SELECT '' AS schema,name,type AS kind FROM sqlite_master WHERE type IN ('table','view','trigger','index') AND name NOT LIKE 'sqlite_%' ORDER BY type,name"
        elif engine == 'PostgreSQL':
            sql = '''SELECT n.nspname AS schema,c.relname AS name,
                CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'table' WHEN 'v' THEN 'view'
                WHEN 'm' THEN 'materialized_view' WHEN 'S' THEN 'sequence' ELSE 'index' END AS kind
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE c.relkind IN ('r','p','v','m','S','i') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
                UNION ALL SELECT n.nspname,p.proname,CASE WHEN p.prokind='p' THEN 'procedure' ELSE 'function' END
                FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE p.prokind IN ('f','p') AND n.nspname NOT IN ('pg_catalog','information_schema')
                UNION ALL SELECT n.nspname,t.tgname,'trigger' FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                JOIN pg_namespace n ON n.oid=c.relnamespace WHERE NOT t.tgisinternal AND n.nspname NOT IN ('pg_catalog','information_schema')
                ORDER BY schema,kind,name'''
        elif engine == 'MySQL':
            sql = '''SELECT TABLE_SCHEMA AS `schema`,TABLE_NAME AS name,CASE TABLE_TYPE WHEN 'VIEW' THEN 'view' ELSE 'table' END AS kind
                FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()
                UNION ALL SELECT ROUTINE_SCHEMA,ROUTINE_NAME,LOWER(ROUTINE_TYPE) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE()
                UNION ALL SELECT TRIGGER_SCHEMA,TRIGGER_NAME,'trigger' FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE()
                ORDER BY `schema`,kind,name'''
        else:
            sql = '''SELECT USER AS schema,OBJECT_NAME AS name,LOWER(OBJECT_TYPE) AS kind FROM user_objects
                WHERE OBJECT_TYPE IN ('TABLE','VIEW','SEQUENCE','FUNCTION','PROCEDURE','TRIGGER','INDEX')
                AND GENERATED='N' ORDER BY OBJECT_TYPE,OBJECT_NAME'''
        with adapter.session() as db:
            rows, truncated = self._rows(adapter, db, sql, limit=self.max_objects + 1)
        # The global bound is explicit even when a filter selects few objects.
        truncated = truncated or len(rows) > self.max_objects
        rows = [row for row in rows[:self.max_objects] if row['kind'] in requested]
        return {'engine': engine, 'rows': rows, 'truncated': truncated,
                'supported_types': sorted(_SUPPORTED[engine])}

    def definition(self, connection_id, kind, name, schema=''):
        with self._adapter(connection_id) as adapter:
            return self._definition(adapter, kind, name, schema)

    def _definition(self, adapter, kind, name, schema=''):
        if kind not in _SUPPORTED[adapter.kind]:
            raise ValueError('Unsupported catalog object type for this engine.')
        if not isinstance(name, str) or not name or '\x00' in name or not isinstance(schema, str) or '\x00' in schema:
            raise ValueError('Invalid catalog object identity.')
        engine = adapter.kind
        with adapter.session() as db:
            if engine == 'SQLite':
                rows, truncated = self._rows(adapter, db,
                    'SELECT sql FROM sqlite_master WHERE type=? AND name=?', (kind, name), limit=2)
            elif engine == 'MySQL':
                target = '.'.join(adapter.quote(value) for value in (schema or adapter.connection.database, name) if value)
                rows, truncated = self._rows(adapter, db, f'SHOW CREATE {kind.upper()} {target}', limit=2)
                if rows:
                    sql = next((value for key, value in rows[0].items() if key.startswith('create ') or key == 'sql original statement'), None)
                    rows = [{'sql': sql}]
            elif engine == 'Oracle':
                rows, truncated = self._rows(adapter, db,
                    "SELECT DBMS_METADATA.GET_DDL(:1,:2,COALESCE(:3,USER)) AS sql FROM dual",
                    (kind.upper(), name, schema or None), limit=2)
            else:
                schema = schema or 'public'
                if kind in {'function', 'procedure'}:
                    sql = "SELECT pg_get_functiondef(p.oid) AS sql FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname=%s AND p.proname=%s AND p.prokind=%s"
                    values = (schema, name, 'p' if kind == 'procedure' else 'f')
                elif kind == 'trigger':
                    sql = 'SELECT pg_get_triggerdef(t.oid,true) AS sql FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND t.tgname=%s AND NOT t.tgisinternal'
                    values = (schema, name)
                elif kind in {'view', 'materialized_view'}:
                    sql = 'SELECT pg_get_viewdef(c.oid,true) AS sql FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname=%s AND c.relkind=%s'
                    values = (schema, name, 'm' if kind == 'materialized_view' else 'v')
                elif kind == 'index':
                    sql = "SELECT pg_get_indexdef(c.oid) AS sql FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname=%s AND c.relkind='i'"
                    values = (schema, name)
                else:
                    # PostgreSQL has no complete pg_get_tabledef/sequence DDL.
                    # Never present a lossy reconstruction as an exact definition.
                    return {'engine': engine, 'kind': kind, 'schema': schema, 'name': name,
                            'sql': None, 'available': False, 'reason': 'Exact DDL is unavailable from this PostgreSQL catalog; use a schema dump.'}
                rows, truncated = self._rows(adapter, db, sql, values, limit=2)
        if not rows:
            raise LookupError('Catalog object not found or not visible.')
        if len(rows) != 1 or truncated:
            raise ValueError('Object name is ambiguous (overloaded routine or repeated trigger name).')
        sql = rows[0].get('sql')
        return {'engine': engine, 'kind': kind, 'schema': schema, 'name': name,
                'sql': sql, 'available': sql is not None,
                'definition_type': 'query' if engine == 'PostgreSQL' and kind in {'view', 'materialized_view'} else 'ddl'}

    @staticmethod
    def _table_name(adapter, row):
        return row['schema'] + '.' + row['name'] if row['schema'] and adapter.kind == 'PostgreSQL' else row['name']

    def snapshot(self, connection_id):
        with self._adapter(connection_id) as adapter:
            listing = self._list(adapter, {'table', 'view'} )
            objects = []
            metadata_truncated = False
            original_query = adapter._query
            def checked_query(*args, **kwargs):
                nonlocal metadata_truncated
                result = original_query(*args, **kwargs)
                metadata_truncated = metadata_truncated or result.truncated
                return result
            adapter._query = checked_query
            for row in listing['rows']:
                item = dict(row)
                name = self._table_name(adapter, row)
                item['columns'] = [asdict(column) for column in adapter.get_schema(name)]
                item['indexes'] = sorted((asdict(index) for index in adapter.list_indexes(name)), key=lambda index:index['name']) if row['kind'] == 'table' else []
                item['constraints'] = sorted((asdict(value) for value in adapter.list_constraints(name)), key=lambda value:value['name']) if row['kind'] == 'table' else []
                definition = self._definition(adapter, row['kind'], row['name'], row['schema'])
                item['sql'] = definition['sql']
                objects.append(item)
            return {'version': 1, 'engine': adapter.kind, 'objects': objects,
                    'complete': not (listing['truncated'] or metadata_truncated),
                    'truncated': listing['truncated'] or metadata_truncated}

    @staticmethod
    def compare(left, right):
        if left.get('engine') != right.get('engine') or left.get('engine') not in _SUPPORTED:
            raise ValueError('Schema comparison requires snapshots from the same SQL engine.')
        if not left.get('complete', False) or not right.get('complete', False):
            raise ValueError('Incomplete snapshots cannot produce a reliable schema comparison.')
        changes, statements, manual = [], [], []
        def change(kind, identity, before, after, risk='review'):
            changes.append({'kind': kind, 'object': identity, 'before': before, 'after': after, 'risk': risk})
        def identity(item):
            return (item.get('schema', ''), item['kind'], item['name'])
        old, new = ({identity(item):item for item in snapshot['objects']} for snapshot in (left, right))
        for key in sorted(old.keys() | new.keys()):
            label = '.'.join(part for part in (key[0], key[2]) if part)
            before, after = old.get(key), new.get(key)
            if before is None or after is None:
                change('object_added' if before is None else 'object_removed', label, before, after,
                       'destructive' if after is None else 'review')
                manual.append({'object': label, 'reason': 'Object creation/removal requires reviewed DDL; no automatic destructive SQL is generated.'})
                continue
            if before == after:
                continue
            if key[1] != 'table':
                change('definition_changed', label, before, after)
                manual.append({'object': label, 'reason': 'Review and replace the object definition manually.'})
                continue
            if before.get('sql') != after.get('sql'):
                change('table_definition_changed', label, before.get('sql'), after.get('sql'))
                manual.append({'object': label, 'reason': 'Review exact table DDL for changes not represented by normalized metadata.'})
            old_columns = {column['name']:column for column in before['columns']}
            new_columns = {column['name']:column for column in after['columns']}
            for name in sorted(old_columns.keys() | new_columns.keys()):
                a, b = old_columns.get(name), new_columns.get(name)
                if a == b:
                    continue
                kind = 'column_added' if a is None else 'column_removed' if b is None else 'column_changed'
                change(kind, label + '.' + name, a, b, 'destructive' if b is None else 'review')
                if a is None and b['nullable'] and b.get('default') is None and not b['primary_key'] and not b.get('extra') and not b.get('generation_expression'):
                    try:
                        from .models import ColumnInfo
                        draft = StructureDraft(left['engine'], label if left['engine'] in {'PostgreSQL', 'Oracle'} else key[2],
                            [ColumnInfo(**column) for column in before['columns']], [])
                        draft.add_column(name, b['data_type'])
                        statements.extend(draft.statements)
                        continue
                    except ValueError:
                        pass
                manual.append({'object': label + '.' + name, 'reason': 'Column change requires reviewed engine-specific DDL.'})
            for field in ('indexes', 'constraints'):
                if before[field] != after[field]:
                    change(field + '_changed', label, before[field], after[field])
                    manual.append({'object': label, 'reason': f'Review {field} changes and their dependencies.'})
        return {'engine': left['engine'], 'changes': changes, 'statements': statements, 'manual': manual,
                'direction': 'left_to_right', 'executed': False}

    def relationships(self, connection_id):
        with self._adapter(connection_id) as adapter:
            listing = self._list(adapter, {'table'})
            nodes = [dict(row, id='.'.join(value for value in (row['schema'], row['name']) if value)) for row in listing['rows']]
            edges = []
            for row, node in zip(listing['rows'], nodes):
                for value in adapter.list_constraints(self._table_name(adapter, row)):
                    if value.kind.upper() != 'FOREIGN KEY' or not value.reference_table:
                        continue
                    target = value.reference_table
                    if '.' not in target and row['schema']:
                        target = row['schema'] + '.' + target
                    edges.append({'source': node['id'], 'target': target, 'name': value.name,
                        'columns': list(value.columns), 'reference_columns': list(value.reference_columns),
                        'on_update': value.on_update, 'on_delete': value.on_delete})
            return {'engine': adapter.kind, 'nodes': nodes, 'edges': sorted(edges, key=lambda edge:(edge['source'], edge['name'])),
                    'truncated': listing['truncated'], 'source': 'foreign_keys'}

    def references(self, connection_id, kind, name, schema=''):
        with self._adapter(connection_id) as adapter:
            if kind not in _SUPPORTED[adapter.kind]:
                raise ValueError('Unsupported catalog object type for this engine.')
            if adapter.kind == 'SQLite':
                return {'rows': [], 'available': False, 'reason': 'SQLite does not expose a complete object dependency catalog; relationships exposes declared foreign keys.'}
            if adapter.kind == 'PostgreSQL':
                sql = '''SELECT pg_describe_object(d.classid,d.objid,d.objsubid) AS dependent,
                    pg_describe_object(d.refclassid,d.refobjid,d.refobjsubid) AS referenced,d.deptype AS dependency_type
                    FROM pg_depend d JOIN pg_class c ON d.refclassid='pg_class'::regclass AND c.oid=d.refobjid
                    JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname=%s ORDER BY dependent,referenced'''
                values = (schema or 'public', name)
                if kind in {'function', 'procedure', 'trigger'}:
                    return {'rows': [], 'available': False, 'reason': 'This dependency lookup supports relations only.'}
            elif adapter.kind == 'MySQL':
                if kind not in {'table', 'view'}:
                    return {'rows': [], 'available': False, 'reason': 'MySQL exposes catalog dependencies here for tables and views only.'}
                sql = '''SELECT VIEW_SCHEMA AS dependent_schema,VIEW_NAME AS dependent,TABLE_SCHEMA AS referenced_schema,TABLE_NAME AS referenced
                    FROM information_schema.VIEW_TABLE_USAGE WHERE TABLE_SCHEMA=COALESCE(%s,DATABASE()) AND TABLE_NAME=%s ORDER BY VIEW_SCHEMA,VIEW_NAME'''
                values = (schema or None, name)
            else:
                sql = '''SELECT OWNER AS dependent_schema,NAME AS dependent,TYPE AS dependent_type,
                    REFERENCED_OWNER AS referenced_schema,REFERENCED_NAME AS referenced,REFERENCED_TYPE AS referenced_type
                    FROM all_dependencies WHERE REFERENCED_OWNER=COALESCE(:1,USER) AND REFERENCED_NAME=:2 AND REFERENCED_TYPE=:3
                    ORDER BY OWNER,NAME,TYPE'''
                values = (schema or None, name, kind.upper())
            with adapter.session() as db:
                rows, truncated = self._rows(adapter, db, sql, values, self.max_objects)
            return {'rows': rows, 'available': True, 'truncated': truncated, 'source': 'server_catalog'}
