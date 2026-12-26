"""Known publication fetch admission during selection and pauses."""

import asyncio

import psycopg
import pytest

from oko.collection.contracts import SourceError
from oko.storage.transaction import transaction
from oko.subscriptions.history import InitialHistory
from tests.support.job_claim import claim_job
from tests.support.source import StructuredSource
from tests.support.storage import cleanup, database_url, owned_schemas
from tests.support.synthetic_material import material as Material
from tests.support.worker_library import collection_worker, worker_library


def setup_history(store, item):
    with transaction(store.db):
        store.subscriptions.history.configure('fixture', InitialHistory(count=1))
        store.subscriptions.history.enroll('fixture', [item], False)
        store.queue.enqueue_fetch(item)


@pytest.mark.parametrize('mode', ['paused', 'selecting'])
def test_paused_or_selecting_feed_does_not_starve_other_fetch(tmp_path, mode):
    previous = owned_schemas()
    store, item, _, _ = worker_library(tmp_path)
    try:
        setup_history(store, item)
        with transaction(store.db):
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('other','rss','other','fixture')"
            )
            store.queue.enqueue_fetch('other')
        with psycopg.connect(database_url(tmp_path), autocommit=True) as other:
            other.execute(
                'UPDATE initial_history SET paused=%s,scan_complete=%s WHERE feed=%s',
                (1 if mode == 'paused' else 0, 1 if mode == 'paused' else 0, 'fixture'),
            )
        job = claim_job(store, store.clock(), feeds=['fixture'])
        assert job and job.kind == 'fetch' and job.item == 'other'
        assert (
            store.db.execute("SELECT status FROM jobs WHERE kind='fetch' AND item=%s", (item,)).fetchone()[0]
            == 'pending'
        )
    finally:
        store.db.close()
        cleanup(created_after=previous)


@pytest.mark.parametrize('failed', [False, True], ids=['late-page', 'late-error'])
def test_inflight_fetch_does_not_commit_after_pause(tmp_path, failed):
    async def scenario():
        previous = owned_schemas()
        entered, release = asyncio.Event(), asyncio.Event()

        class Source:
            changes = None

            async def fetch(self, publication):
                entered.set()
                await release.wait()
                if failed:
                    raise SourceError('synthetic late failure', retryable=False)
                return Material('Updated', 'Late synthetic text')

        store, item, _, _ = worker_library(tmp_path)
        task = None
        try:
            setup_history(store, item)
            with transaction(store.db):
                store.subscriptions.history.enroll('fixture', [], True)
            worker = collection_worker(tmp_path, store, StructuredSource(Source()))
            job = claim_job(store, store.clock(), feeds=['fixture'])
            assert job and job.kind == 'fetch'
            task = asyncio.create_task(worker._execute(job))
            await asyncio.wait_for(entered.wait(), 5)
            before = store.db.execute('SELECT content FROM publications WHERE id=%s', (item,)).fetchone()[0]
            with psycopg.connect(database_url(tmp_path), autocommit=True) as other:
                other.execute("UPDATE initial_history SET paused=1,scan_complete=1 WHERE feed='fixture'")
            release.set()
            await asyncio.wait_for(task, 5)
            task = None
            row = store.db.execute(
                'SELECT status,generation,reason_message FROM jobs WHERE id=%s', (job.id,)
            ).fetchone()
            assert row['status'] == 'pending' and row['generation'] > job.generation and row['reason_message'] is None
            assert store.db.execute('SELECT content FROM publications WHERE id=%s', (item,)).fetchone()[0] == before
        finally:
            release.set()
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            store.db.close()
            cleanup(created_after=previous)

    asyncio.run(scenario())
