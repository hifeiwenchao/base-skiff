"""Read-only primary-key data comparisons and searchable database metadata."""
import json
from collections.abc import Mapping
from datetime import date, datetime, time
from decimal import Decimal
from math import isfinite

from .adapters import _same_grid_value
from .sql_catalog import CatalogTools
from .typed_json import encode

_MAX_DIFF_ROWS = 5000
_MAX_METADATA_ROWS = 20000
_MAX_DIFF_BYTES = 8 * 1024 * 1024
_METADATA_FIELDS = {'name', 'column', 'type', 'definition'}
_VIEW_KINDS = {'view', 'materialized_view'}

_COLUMN_SQL = {
    'PostgreSQL': """
        SELECT n.nspname AS schema_name, c.relname AS object_name,
            CASE c.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized_view' ELSE 'table' END AS kind,
            a.attname AS column_name, format_type(a.atttypid,a.atttypmod) AS declared_type
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE a.attnum>0 AND NOT a.attisdropped AND c.relkind IN ('r','p','v','m','f')
            AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
            AND has_schema_privilege(n.oid, 'USAGE')
            AND has_column_privilege(c.oid, a.attnum, 'SELECT,INSERT,UPDATE,REFERENCES')
        ORDER BY n.nspname,c.relname,a.attnum
    """,
    'MySQL': """
        SELECT c.TABLE_SCHEMA AS schema_name, c.TABLE_NAME AS object_name,
            CASE t.TABLE_TYPE WHEN 'VIEW' THEN 'view' ELSE 'table' END AS kind,
            c.COLUMN_NAME AS column_name, c.COLUMN_TYPE AS declared_type
        FROM information_schema.COLUMNS c JOIN information_schema.TABLES t
            ON t.TABLE_SCHEMA=c.TABLE_SCHEMA AND t.TABLE_NAME=c.TABLE_NAME
        WHERE c.TABLE_SCHEMA=DATABASE()
        ORDER BY c.TABLE_NAME,c.ORDINAL_POSITION
    """,
    'Oracle': """
        SELECT USER AS schema_name, c.table_name AS object_name,
            CASE WHEN v.view_name IS NULL THEN 'table' ELSE 'view' END AS kind,
            c.column_name, c.data_type AS declared_type
        FROM user_tab_columns c LEFT JOIN user_views v ON v.view_name=c.table_name
        ORDER BY c.table_name,c.column_id
    """,
}


def _row_limit(adapter, sql, values, size):
    bind = adapter.binds(1, len(values))[0]
    clause = f' FETCH FIRST {bind} ROWS ONLY' if adapter.kind == 'Oracle' else f' LIMIT {bind}'
    return sql + clause, (*values, size)


def _identity_value(value):
    if isinstance(value, bool):
        return ('bool', value)
    if isinstance(value, (int, Decimal, float)):
        if isinstance(value, Decimal) and not value.is_finite() or isinstance(value, float) and not isfinite(value):
            raise ValueError('Non-finite primary key values are not supported.')
        return ('number', value)
    if isinstance(value, (str, bytes, date, datetime, time)):
        return (type(value), value)
    try:
        hash(value)
    except TypeError as error:
        raise ValueError('Unsupported primary key value type.') from error
    return (type(value), value)


def _read_diff_rows(adapter, table, keys, filters, limit):
    predicates, params = [], []
    for column, value in filters.items():
        name = adapter.quote(column)
        if value is None:
            predicates.append(f'{name} IS NULL')
        else:
            predicates.append(f'{name} = {adapter.binds(1, len(params))[0]}')
            params.append(value)
    where = ' WHERE ' + ' AND '.join(predicates) if predicates else ''
    order = ', '.join(adapter.quote(key) for key in keys)
    sql, params = _row_limit(adapter,
        f'SELECT * FROM {adapter.table_sql(table)}{where} ORDER BY {order}', params, limit + 1)
    with adapter.session() as db:
        rows = adapter._query(db, sql, params, limit=limit + 1).rows
    if len(rows) > limit:
        raise ValueError('The comparison reached its row limit. Apply a narrower filter or increase the limit.')
    indexed = {}
    for row in rows:
        if any(row[key] is None for key in keys):
            raise ValueError('A primary key contains NULL and cannot identify a row safely.')
        identity = tuple(_identity_value(row[key]) for key in keys)
        if identity in indexed:
            raise ValueError('Duplicate primary key in the selected data.')
        indexed[identity] = row
    return indexed


def _data_diff(left, right, keys, columns):
    differences = []
    size = 0
    summary = dict.fromkeys(('left_only', 'right_only', 'changed', 'equal'), 0)
    for identity in dict.fromkeys((*left, *right)):
        first, second = left.get(identity), right.get(identity)
        changed = []
        if first is None:
            kind = 'right_only'
        elif second is None:
            kind = 'left_only'
        else:
            changed = [name for name in columns if not _same_grid_value(first[name], second[name])]
            kind = 'changed' if changed else 'equal'
        summary[kind] += 1
        if kind != 'equal':
            row = first if first is not None else second
            difference = {'kind': kind, 'key': {name: row[name] for name in keys},
                          'left': first, 'right': second, 'columns': changed}
            size += len(json.dumps(encode(difference), ensure_ascii=True))
            if size > _MAX_DIFF_BYTES:
                raise ValueError('The differences exceed the report size limit. Apply a narrower filter.')
            differences.append(difference)
    return {'rows': differences, 'summary': summary, 'scanned_left': len(left), 'scanned_right': len(right)}


class ExploreToolsServiceMixin:
    def table_data_diff(self, left_connection_id, left_table, right_connection_id, right_table, filters=None, limit=1000):
        limit = max(1, min(_MAX_DIFF_ROWS, int(limit)))
        filters = {} if filters is None else filters
        if not isinstance(filters, Mapping):
            raise ValueError('Filters must map column names to exact values.')
        catalog = CatalogTools(self._connection)
        with catalog.read_adapter(left_connection_id) as left, catalog.read_adapter(right_connection_id) as right:
            if left.kind != right.kind:
                raise ValueError('Choose two SQL connections of the same database type.')
            left_schema, right_schema = left.get_schema(left_table), right.get_schema(right_table)
            keys = [column.name for column in left_schema if column.primary_key]
            if not keys or set(keys) != {column.name for column in right_schema if column.primary_key}:
                raise ValueError('Both tables must declare the same primary key columns.')
            columns = [column.name for column in left_schema]
            if set(columns) != {column.name for column in right_schema}:
                raise ValueError('Both tables must have the same column names.')
            if not filters.keys() <= set(columns):
                raise ValueError('The filter references an unknown column.')
            first = _read_diff_rows(left, left_table, keys, filters, limit)
            second = _read_diff_rows(right, right_table, keys, filters, limit)
            result = _data_diff(first, second, keys, columns)
            return {**result, 'engine': left.kind, 'left_connection': left.connection.name,
                    'right_connection': right.connection.name, 'left_table': left_table,
                    'right_table': right_table, 'filters': dict(filters)}

    def metadata_search(self, connection_id, query, fields=None, limit=100):
        if not isinstance(query, str) or not query.strip():
            raise ValueError('Enter a metadata search term.')
        needle = query.strip().casefold()
        limit = max(1, min(500, int(limit)))
        requested = _METADATA_FIELDS if fields is None else set(fields)
        if not requested or not requested <= _METADATA_FIELDS:
            raise ValueError('Choose one or more supported metadata fields.')
        catalog = CatalogTools(self._connection)
        entries = []
        truncation = False
        scanned = 0
        with catalog.read_adapter(connection_id) as adapter:
            listing = catalog._list(adapter)
            objects = listing['rows']
            truncation |= listing['truncated']

            def append(schema, kind, name, field, column, detail):
                if detail is not None and needle in str(detail).casefold() and len(entries) <= limit:
                    entries.append(dict(schema=schema, kind=kind, name=name, field=field,
                                        column=column, detail=str(detail)[:2000]))

            if 'name' in requested:
                for row in objects:
                    scanned += 1
                    append(row['schema'], row['kind'], row['name'], 'name', '', row['name'])
            if requested & {'column', 'type'} and len(entries) <= limit:
                if adapter.kind == 'SQLite':
                    for row in objects:
                        if row['kind'] not in {'table', 'view'}:
                            continue
                        for column in adapter.get_schema(row['name']):
                            scanned += 1
                            if 'column' in requested:
                                append('', row['kind'], row['name'], 'column', column.name, column.name)
                            if 'type' in requested:
                                append('', row['kind'], row['name'], 'type', column.name, column.data_type)
                        if scanned >= _MAX_METADATA_ROWS or len(entries) > limit:
                            truncation = True
                            break
                else:
                    sql, values = _row_limit(adapter, _COLUMN_SQL[adapter.kind], (), _MAX_METADATA_ROWS + 1)
                    with adapter.session() as db:
                        columns, _ = catalog._rows(adapter, db, sql, values, limit=_MAX_METADATA_ROWS + 1)
                    truncation |= len(columns) > _MAX_METADATA_ROWS
                    for row in columns[:_MAX_METADATA_ROWS]:
                        scanned += 1
                        args = row['schema_name'], row['kind'], row['object_name']
                        if 'column' in requested:
                            append(*args, 'column', row['column_name'], row['column_name'])
                        if 'type' in requested:
                            append(*args, 'type', row['column_name'], row['declared_type'])
            if 'definition' in requested and len(entries) <= limit:
                views = [row for row in objects if row['kind'] in _VIEW_KINDS]
                truncation |= len(views) > 200
                for row in views[:200]:
                    scanned += 1
                    try:
                        result = catalog._definition(adapter, row['kind'], row['name'], row['schema'])
                    except LookupError:
                        truncation = True
                        continue
                    truncation |= not result['available']
                    append(row['schema'], row['kind'], row['name'], 'definition', '', result['sql'])
                    if len(entries) > limit:
                        break
        return {'rows': entries[:limit], 'truncated': truncation or len(entries) > limit, 'scanned': scanned}
