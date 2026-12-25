"""Idle workers must not open write transactions when no Job is due."""

import asyncio

from oko.storage.transaction import transaction
from tests.support.source import StructuredSource
from tests.support.synthetic_source import SyntheticSource
from tests.support.worker_library import collection_worker, worker_library, workers


def test_idle_collection_and_processing_do_not_open_write_transactions(tmp_path):
    store, _, execution, tasks = worker_library(tmp_path)
    try:
        with transaction(store.db):
            store.db.execute('DELETE FROM jobs')
        collection = collection_worker(tmp_path, store, StructuredSource(SyntheticSource()))
        collection._started = True
        collection._source_revision = collection.service.source_revision()
        collection._history_revision = collection.service.history_revision()
        collection._collection_interval = 10**9
        collection._last_collection = collection._clock()
        collection._last_media_cleanup = collection._clock()
        store.processing.background = True
        processing = workers(execution, tasks)[0]
        queries = []
        store.db.set_trace_callback(queries.append)
        asyncio.run(collection.tick())
        collection._sources.clear()
        asyncio.run(collection.tick())
        asyncio.run(processing.tick())
        store.db.set_trace_callback(None)
        assert not [query for query in queries if query.upper().startswith(('BEGIN', 'COMMIT'))], queries
    finally:
        store.db.set_trace_callback(None)
        store.db.close()
