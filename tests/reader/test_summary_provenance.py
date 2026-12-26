import asyncio
import json

import pytest

from oko.collection.adapters import ExternalKey, ExternalReference, Platform
from oko.domain.job import Job
from oko.storage.library import material_read
from oko.storage.snapshot import reading_snapshot
from oko.storage.transaction import read_snapshot, transaction
from tests.support.codex import CodexService
from tests.support.collection_acceptance import apply_simulated_collection, running_collection_job
from tests.support.filters import filter_model
from tests.support.reading_cost import library
from tests.support.storage import Store
from tests.support.worker_library import pass_worker, worker_library, workers


def test_linked_title_roundtrip_rejects_real_late_model_reply(tmp_path):
    from tests.support.source import StructuredSource
    from tests.support.synthetic_material import material as Material
    from tests.support.worker_library import saved, workers

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        native = filter_model([], theses=True)

        async def model(request):
            entered.set()
            await release.wait()
            return native.handler(request)

        store, item, execution, tasks = worker_library(tmp_path)
        try:
            with transaction(store.db):
                store.db.execute(
                    """INSERT INTO publications(id,url,platform,external_id,status,content,title,discovered_at)
                    SELECT 'linked','https://example.org/linked','other_web','linked','ready',content,'Old title',discovered_at FROM publications WHERE id=%s""",
                    (item,),
                )
                store.db.execute(
                    "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,'linked')",
                    (item,),
                )
                store.processing.reconcile_accepted_item(item)
            worker = workers(execution, tasks, CodexService(model))[0]
            await worker.tick()
            await asyncio.wait_for(entered.wait(), 2)
            old_job = tasks._ai_job
            for title in ('New title', 'Old title'):
                with transaction(store.db):
                    material = StructuredSource(None).describe(
                        store.publication('linked'), Material(title, 'Useful text')
                    )
                    job_for_collection = running_collection_job(store, 'fetch', 'linked')
                    _, effects = execution.require_store().collected_publication.accept_content('linked', material)
                    apply_simulated_collection(store, effects, job=job_for_collection)
            assert old_job and not store.queue.valid(old_job)
            release.set()
            await tasks._ai
            assert saved(store, item)['filtered_content'] == {}
        finally:
            release.set()
            if tasks._ai:
                await tasks._ai
            store.db.close()

    asyncio.run(scenario())


def test_cancelled_stays_cancelled_and_explicit_retry_replaces_stale_summary(tmp_path, postgres_url):
    store, item, execution, tasks = worker_library(tmp_path, database_url=postgres_url)
    try:
        asyncio.run(pass_worker(workers(execution, tasks)[0], tasks))
        asyncio.run(pass_worker(workers(execution, tasks)[1], tasks))
        with transaction(store.db):
            row = store.db.execute(
                "UPDATE jobs SET status='running',generation=generation+1 WHERE item=%s AND kind='theses' RETURNING id,generation",
                (item,),
            ).fetchone()
            store.jobs.cancel(Job(row['id'], 'theses', item, row['generation']))
            row = store.db.execute(
                'SELECT platform,external_id,summarized_content FROM publications WHERE id=%s', (item,)
            ).fetchone()
            saved = row['summarized_content']
            store.publications.identify(
                item,
                ExternalReference(
                    ExternalKey(Platform(row['platform']), row['external_id']), 'https://example.test/new'
                ),
            )
        assert (
            store.db.execute("SELECT status FROM jobs WHERE item=%s AND kind='theses'", (item,)).fetchone()[0]
            == 'cancelled'
        )
        assert (
            store.db.execute('SELECT summarized_content FROM publications WHERE id=%s', (item,)).fetchone()[0] == saved
        )
        asyncio.run(pass_worker(workers(execution, tasks)[0], tasks))
        assert store.theses.read(item) is None
        with transaction(store.db):
            assert tasks.retry_processing(item, 'theses')
        assert (
            store.db.execute("SELECT status FROM jobs WHERE item=%s AND kind='theses'", (item,)).fetchone()[0]
            == 'pending'
        )
        asyncio.run(pass_worker(workers(execution, tasks)[1], tasks))
        assert store.theses.read(item) is not None
    finally:
        store.db.close()


def test_saved_result_must_not_use_new_attempt_sources_as_its_provenance(tmp_path, postgres_url):
    store, item, execution, tasks = worker_library(tmp_path, database_url=postgres_url)
    try:
        with transaction(store.db):
            store.db.execute(
                """INSERT INTO publications(id,url,platform,external_id,status,content,title,discovered_at)
                SELECT 'linked','https://example.org/linked','other_web','linked','ready',content,title,discovered_at FROM publications WHERE id=%s""",
                (item,),
            )
            store.db.execute(
                "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,'linked')",
                (item,),
            )
            store.processing.reconcile_accepted_item(item)
        asyncio.run(pass_worker(workers(execution, tasks)[0], tasks))
        asyncio.run(pass_worker(workers(execution, tasks)[1], tasks))
        with transaction(store.db):
            row = store.db.execute(
                "SELECT input_snapshot FROM jobs WHERE kind='theses' AND item=%s", (item,)
            ).fetchone()
            sources = row[0]['sources']
            assert any(source['id'] == 'linked' for source in sources)
            # Model a newer attempt whose selected blocks exclude linked, while
            # the earlier accepted result remains stored.
            store.db.execute(
                "UPDATE jobs SET status='running',input_snapshot=jsonb_set(input_snapshot,'{sources}',%s::jsonb) WHERE kind='theses' AND item=%s",
                (json.dumps([s for s in sources if s['id'] != 'linked']), item),
            )
            store.publications.identify(
                'linked', ExternalReference(ExternalKey(Platform.other_web, 'linked'), 'https://example.test/new')
            )
        meta = json.loads(
            store.db.execute('SELECT processing_metadata FROM publications WHERE id=%s', (item,)).fetchone()[0]
        )
        asyncio.run(pass_worker(workers(execution, tasks)[0], tasks))
        assert store.theses.read(item) is None
        assert meta['summary'].get('source_url_stale') is True
    finally:
        store.db.close()


def seed(root):
    feeds, items = library(root, [1, 1, 1])
    store = Store(root, lambda _: None)
    try:
        owner, other, grandchild_owner = feeds
        item = items[0]
        with transaction(store.db):
            store.db.execute('UPDATE feeds SET public_ai=1 WHERE id=%s', (owner,))
            store.db.execute('UPDATE feeds SET public_ai=0 WHERE id=ANY(%s)', ([other, grandchild_owner],))
            for identity, feed in [
                ('first', other),
                ('no-owner', None),
                ('same-owner', owner),
                ('grandchild', grandchild_owner),
            ]:
                store.db.execute(
                    """INSERT INTO publications(id,url,platform,external_id,feed_id,title,content,status)
                    VALUES (%s,%s,'other_web',%s,%s,%s,%s::jsonb,'ready')""",
                    (
                        identity,
                        'https://fixture.test/' + identity,
                        identity,
                        feed,
                        identity,
                        '{"blocks":[],"extra":{}}',
                    ),
                )
            # Do not assume lexical or identity order equals the saved link order.
            for target in ('same-owner', 'no-owner', 'first'):
                store.db.execute(
                    'INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,%s)',
                    (item, target),
                )
            store.db.execute(
                "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES ('no-owner','grandchild')"
            )
        return feeds, item
    finally:
        store.db.close()


@pytest.mark.parametrize('condition', ['viewed', 'deleted'])
def test_linked_owner_remains_in_public_ai_check_when_viewed_or_deleted(tmp_path, condition):
    feeds, item = seed(tmp_path)
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            if condition == 'viewed':
                store.db.execute("UPDATE publications SET viewed=true WHERE id='first'")
            else:
                store.db.execute('UPDATE feeds SET deleted=true WHERE id=%s', (feeds[1],))
        with read_snapshot(store.db), reading_snapshot(), material_read.material_inputs(store.db, {item}):
            value = material_read.current(store.db)
            assert value is not None
            previous = {
                row['feed_id']
                for row in store.db.execute(
                    """SELECT DISTINCT p.feed_id FROM publications p
                WHERE p.feed_id IS NOT NULL AND (p.id=%s OR p.id IN
                    (SELECT target_publication_id FROM publication_links WHERE source_publication_id=%s))""",
                    (item, item),
                )
            }
            assert value.owners[item] == previous == set(feeds[:2])
            assert store.inputs.live_settings(item)['public_ai'] is False
    finally:
        store.db.close()
