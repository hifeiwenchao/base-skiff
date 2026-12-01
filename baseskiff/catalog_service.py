"""Shared service facade for read-only SQL catalog operations."""
from .sql_catalog import CatalogTools


class CatalogServiceMixin:
    def _catalog_tools(self):
        return CatalogTools(self._connection)

    def catalog_objects(self, connection_id, types=None):
        return self._catalog_tools().list_objects(connection_id, types)

    def catalog_definition(self, connection_id, kind, name, schema=''):
        return self._catalog_tools().definition(connection_id, kind, name, schema)

    def schema_snapshot(self, connection_id):
        return self._catalog_tools().snapshot(connection_id)

    def compare_schema_snapshots(self, left, right):
        return self._catalog_tools().compare(left, right)

    def schema_relationships(self, connection_id):
        return self._catalog_tools().relationships(connection_id)

    def object_references(self, connection_id, kind, name, schema=''):
        return self._catalog_tools().references(connection_id, kind, name, schema)
