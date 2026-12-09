"""Shared result exports, local CSV presets and read-only row navigation."""
import json
import math
import os
import tempfile
from datetime import date, time
from decimal import Decimal
from pathlib import Path

from .data_transfer import CsvOptions
from .typed_json import decode, encode


def _cell(value):
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal) or (isinstance(value, float) and not math.isfinite(value)):
        return str(value)
    if isinstance(value, int) and abs(value) >= 10**15:
        return str(value)
    if value is None or isinstance(value, (int, bool, float, str)):
        return value
    return json.dumps(encode(value), ensure_ascii=False)


class ResultToolsMixin:
    def transfer_presets(self, connection_id, database, table):
        with self._metadata() as db:
            records = db.execute('SELECT name, payload FROM transfer_presets WHERE scope=? ORDER BY name',
                                 (json.dumps([connection_id, database, table]),))
            return {name: json.loads(payload) for name, payload in records}

    def save_transfer_preset(self, connection_id, database, table, name, preset):
        name = name.strip()
        if not name or len(name) > 150:
            raise ValueError('Enter a template name (1–150 characters).')
        options = CsvOptions(**{key: preset[key] for key in ('encoding', 'delimiter', 'null_value')})
        options.validate()
        headers, mapping = preset.get('headers', []), preset.get('mapping', [])
        if not isinstance(headers, list) or not isinstance(mapping, list):
            raise ValueError('CSV template headers and mapping must be lists.')
        if len(headers) != len(mapping) or not all(isinstance(x, str) for x in [*headers, *mapping]):
            raise ValueError('Invalid CSV template mapping.')
        preset = dict(encoding=options.encoding, delimiter=options.delimiter, null_value=options.null_value,
                      headers=headers, mapping=mapping)
        scope = json.dumps([connection_id, database, table])
        with self._metadata() as db:
            db.execute('INSERT OR REPLACE INTO transfer_presets VALUES(?,?,?)', (scope, name, json.dumps(preset)))
        return name

    def export_displayed(self, destination, format, columns, rows):
        if format not in ('xlsx', 'ndjson') or not columns:
            raise ValueError('Select an export format and result columns.')
        count = 0
        destination = Path(destination)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            path = Path(temporary.name)
        try:
            if format == 'ndjson':
                with path.open('w', encoding='utf-8') as stream:
                    for count, row in enumerate(rows, 1):
                        stream.write(json.dumps({col: encode(row.get(col)) for col in columns}, ensure_ascii=False) + '\n')
            else:
                import xlsxwriter
                if len(columns) > 16384:
                    raise ValueError('The result exceeds Excel worksheet limits.')
                with xlsxwriter.Workbook(str(path), {'constant_memory': True, 'strings_to_formulas': False,
                                                      'strings_to_urls': False}) as book:
                    sheet = book.add_worksheet('Results')
                    def write_line(index, cells):
                        for column, value in enumerate(cells):
                            if sheet.write(index, column, value) != 0:
                                raise ValueError(f'Excel cannot store row {index+1}, column {column+1}.')
                    write_line(0, columns)
                    for count, row in enumerate(rows, 1):
                        if count >= 1048576:
                            raise ValueError('The result exceeds Excel worksheet limits.')
                        write_line(count, (_cell(row.get(col)) for col in columns))
            os.replace(path, destination)
        finally:
            path.unlink(missing_ok=True)
        return count

    def export_displayed_file(self, source, destination, format):
        """Read a native export snapshot without sending rows through the RPC pipe."""
        with Path(source).open(encoding='utf-8') as stream:
            columns = json.loads(stream.readline())
            if not isinstance(columns, list) or not all(isinstance(column, str) for column in columns):
                raise ValueError('Invalid result column list.')

            def read_rows():
                for line in stream:
                    row = decode(json.loads(line))
                    if not isinstance(row, dict):
                        raise ValueError('Invalid result row.')
                    yield row

            return self.export_displayed(destination, format, columns, read_rows())

    def row_links(self, connection_id, table, row, database=None):
        tools = self._catalog_tools()
        graph = tools.relationships(connection_id)
        nodes = {node['id']: node for node in graph['nodes']}
        if graph['engine'] == 'PostgreSQL' and '.' not in table:
            table = 'public.' + table
        if table in nodes:
            origin = table
        else:
            matches = [n for n in nodes if nodes[n]['name'] == table]
            origin = matches[0] if len(matches) == 1 else None
        links = []
        for edge in graph['edges']:
            source, target = edge['source'], edge['target']
            if origin not in (source, target) or target not in nodes:
                continue
            source_cols, target_cols = edge['columns'], edge['reference_columns']
            if graph['engine'] == 'SQLite' and not all(target_cols):
                constraints = self.list_constraints(connection_id, target)
                target_cols = next((c.columns for c in constraints if c.kind == 'PRIMARY KEY'), ())
            if not source_cols or len(source_cols) != len(target_cols):
                continue
            for direction, start, end, left, right in (
                ('outgoing', source, target, source_cols, target_cols),
                ('incoming', target, source, target_cols, source_cols),
            ):
                if start != origin or any(row.get(col) is None for col in left):
                    continue
                name = end if graph['engine'] == 'PostgreSQL' else nodes[end]['name']
                links.append(dict(name=edge['name'], direction=direction, table=name, columns=left,
                                  filters=dict(zip(right, (row[col] for col in left)))))
        return {'links': links, 'truncated': graph['truncated']}

    def linked_rows(self, connection_id, table, filters):
        if not filters:
            raise ValueError('Select a foreign key.')
        with self._catalog_tools().read_adapter(connection_id) as adapter:
            allowed = {c.name for c in adapter.get_schema(table)}
            if set(filters) - allowed:
                raise ValueError('Unknown relationship column.')
            where = ' AND '.join(f'{adapter.quote(key)}={bind}' for key, bind in zip(filters, adapter.binds(len(filters))))
            limit = ' FETCH FIRST 501 ROWS ONLY' if adapter.kind == 'Oracle' else ' LIMIT 501'
            with adapter.session() as db:
                return adapter._query(db, f'SELECT * FROM {adapter.table_sql(table)} WHERE {where}{limit}',
                                      tuple(filters.values()), limit=500)
