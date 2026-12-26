"""Synthetic discovery admission and late responses after replacing the run."""

import asyncio

import pytest

from oko.collection.contracts import DiscoveryResult, SourceError
from oko.storage.transaction import transaction
from oko.subscriptions.history import InitialHistory
from tests.support.job_claim import claim_job
from tests.support.source import StructuredSource
from tests.support.storage import cleanup, owned_schemas
from tests.support.worker_library import collection_worker, worker_library


@pytest.mark.parametrize('failed', [False, True], ids=['late-page', 'late-error'])
def test_new_run_discards_late_discovery_result_and_error(tmp_path, failed):
    async def scenario():
        previous = owned_schemas()
        entered, release = asyncio.Event(), asyncio.Event()

        class Held:
            changes = None

            async def discover(self, cursor):
                entered.set()
                await release.wait()
                if failed:
                    raise SourceError('synthetic late failure', retryable=False)
                return DiscoveryResult((), 'late-cursor')

        store, _, _, _ = worker_library(tmp_path)
        task = None
        try:
            with transaction(store.db):
                store.subscriptions.history.configure('fixture', InitialHistory(count=1))
                store.collection_jobs.enqueue_discovery('fixture')
                store.db.execute("UPDATE feeds SET cursor='' WHERE id='fixture'")
            job = claim_job(store, store.clock(), feeds=['fixture'])
            assert job and job.kind == 'discover'
            worker = collection_worker(tmp_path, store, StructuredSource(Held()))
            task = asyncio.create_task(worker._execute(job))
            await asyncio.sleep(0.1)
            assert not task.done(), dict(
                store.db.execute(
                    'SELECT status,reason_code,reason_message,generation FROM jobs WHERE id=%s', (job.id,)
                ).fetchone()
            )
            await asyncio.wait_for(entered.wait(), 5)
            with transaction(store.db):
                store.subscriptions.history.start('fixture', InitialHistory(count=2), restore=True)
            history_before = dict(store.db.execute("SELECT * FROM initial_history WHERE feed='fixture'").fetchone())
            cursor_before = store.db.execute("SELECT cursor FROM feeds WHERE id='fixture'").fetchone()[0]
            release.set()
            await asyncio.wait_for(task, 5)
            task = None
            assert (
                dict(store.db.execute("SELECT * FROM initial_history WHERE feed='fixture'").fetchone())
                == history_before
            )
            assert store.db.execute("SELECT cursor FROM feeds WHERE id='fixture'").fetchone()[0] == cursor_before
            state = store.db.execute(
                'SELECT status,generation,reason_message FROM jobs WHERE id=%s', (job.id,)
            ).fetchone()
            assert state['status'] == 'pending' and state['generation'] > job.generation
            assert state['reason_message'] is None
        finally:
            release.set()
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            store.db.close()
            cleanup(created_after=previous)

    asyncio.run(scenario())
