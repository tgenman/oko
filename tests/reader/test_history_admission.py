import asyncio

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from oko.collection.contracts import DiscoveryResult, SourceError
from oko.storage.transaction import transaction
from oko.subscriptions.history import InitialHistory
from tests.support.app import create_app
from tests.support.feed_url import HEADERS, add, verify
from tests.support.job_claim import claim_job
from tests.support.reader import wait_for
from tests.support.source import StructuredSource
from tests.support.storage import cleanup, database_url, owned_schemas
from tests.support.synthetic_material import material as Material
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


def test_initial_history_retry_partial_and_terminal_outcomes_survive_restart(tmp_path):
    def reply(request):
        if request.url.path == '/feed':
            return httpx.Response(
                200,
                text='<rss><channel><title>История</title>'
                + ''.join(
                    f'<item><guid>{n}</guid><title>{n}</title><link>https://source.test/{n}</link></item>'
                    for n in ['good', 'partial', 'retry', 'deleted']
                )
                + '</channel></rss>',
            )
        return httpx.Response(
            {'retry': 503, 'deleted': 404}.get(request.url.path[1:], 200),
            text='<article>Текст</article>' if request.url.path == '/good' else '<p>Анонс</p>',
        )

    def reader():
        return TestClient(
            create_app(tmp_path, token='test', rss_enabled=True, rss_transport=httpx.MockTransport(reply)),
            headers=HEADERS,
        )

    with reader() as client:
        feed = add(client, verify(client, 'https://source.test/feed')).json()

        def completed_history():
            history = client.get('/api/v3/settings/feed/' + feed['id']).json()['feed']['history']
            return history if history['state'] == 'complete' else None

        history = wait_for(client, completed_history)
        assert history['progress']['retrying'] == 0
        assert history['progress']['unavailable'] == 0
        assert history['progress']['loaded'] == 4
        assert history['progress']['incomplete'] >= 1
        assert history['state'] == 'complete'
        assert history['progress']['errors'] == []
    with reader() as client:
        history = client.get('/api/v3/settings/feed/' + feed['id']).json()['feed']['history']
        assert history['progress']['retrying'] == history['progress']['unavailable'] == 0
        assert history['progress']['loaded'] == 4
