from bson import ObjectId

from baseskiff.adapters import MongoAdapter
from baseskiff.models import Connection


def test_mongo_browse_counts_only_on_request_and_uses_objectid_cursor(monkeypatch):
    ids = [ObjectId(f'{number:024x}') for number in range(1, 5)]
    collection = MongoBrowseCollection([{'_id': key} for key in ids] + [{'_id': True}])
    adapter = mongo_adapter(monkeypatch, collection)

    first = adapter.fetch_rows('records', page_size=2, count_total=False)
    assert [row['_id'] for row in first.rows] == ids[:2]
    assert not first.total_known and first.has_more and first.next_cursor
    assert collection.counts == 0

    second = adapter.fetch_rows('records', page=2, page_size=2, count_total=False, after_key=first.next_cursor)
    assert [row['_id'] for row in second.rows] == ids[2:]
    assert second.has_more and second.next_cursor is None
    assert collection.offsets == [0, 0, 2]

    third = adapter.fetch_rows('records', page=3, page_size=2, count_total='exact')
    assert third.rows == [{'_id': True}]
    assert third.total_known and third.total == 5 and not third.has_more
    assert collection.counts == 1


def test_mongo_browse_uses_stable_column_sort_and_catalog_without_counts(monkeypatch):
    collection = MongoBrowseCollection([{'_id': key, 'value': 2} for key in (3, 2, 1)])
    adapter = mongo_adapter(monkeypatch, collection)

    assert [(item.name, item.row_count) for item in adapter.list_tables()] == [('records', None)]
    result = adapter.fetch_rows('records', sort_column='value', page_size=2, count_total=False)
    assert [row['_id'] for row in result.rows] == [1, 2]
    assert result.next_cursor is None


def mongo_adapter(monkeypatch, collection):
    from contextlib import nullcontext

    class Database:
        def __getitem__(self, name):
            assert name == 'records'
            return collection

        def list_collection_names(self):
            return ['records']

    adapter = MongoAdapter(Connection('test', kind='MongoDB', database='browse'))
    monkeypatch.setattr(adapter, 'session', lambda: nullcontext(Database()))
    return adapter


class MongoBrowseCollection:
    def __init__(self, documents):
        self.documents = documents
        self.counts = 0
        self.offsets = []

    def count_documents(self, query, **_options):
        assert not query
        self.counts += 1
        return len(self.documents)

    def estimated_document_count(self, **_options):
        return len(self.documents)

    def find(self, query):
        documents = self.documents
        if query:
            bound = query['_id']['$gt']
            documents = [row for row in documents if type(row['_id']) is ObjectId and row['_id'] > bound]
        return MongoBrowseCursor(documents, self.offsets)


class MongoBrowseCursor:
    def __init__(self, documents, offsets):
        self.documents = documents
        self.offsets = offsets

    def sort(self, fields):
        for field, direction in reversed(fields):
            self.documents = sorted(self.documents, key=lambda row: (type(row[field]) is bool, row[field]),
                                    reverse=direction < 0)
        return self

    def skip(self, offset):
        self.offsets.append(offset)
        self.documents = self.documents[offset:]
        return self

    def limit(self, limit):
        self.documents = self.documents[:limit]
        return self

    def max_time_ms(self, _timeout):
        return self

    def __iter__(self):
        return iter(self.documents)
