import asyncio
import json

import pytest

from oko.collection.adapters import ExternalKey, ExternalReference, Platform
from oko.domain.job import Job
from oko.storage.transaction import transaction
from oko.subscriptions.subscriptions import Overrides
from tests.support.codex import CodexService
from tests.support.collection_acceptance import apply_simulated_collection, running_collection_job
from tests.support.filters import filter_model
from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action
from tests.support.worker_library import pass_worker, worker_library, workers


@pytest.mark.parametrize('restore', [False, True], ids=['changed', 'roundtrip'])
def test_url_change_revokes_running_summary_even_when_restored(tmp_path, restore):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        native = filter_model([], theses=True)

        async def model(request):
            entered.set()
            await release.wait()
            return native.handler(request)

        store, item, execution, tasks = worker_library(tmp_path)
        try:
            await pass_worker(workers(execution, tasks)[0], tasks)
            tasks._ai = None
            tasks._ai_job = None
            worker = workers(execution, tasks, CodexService(model))[1]
            await worker.tick()
            await asyncio.wait_for(entered.wait(), 2)
            old = tasks._ai_job
            row = store.db.execute('SELECT platform,external_id,url FROM publications WHERE id=%s', (item,)).fetchone()
            key = ExternalKey(Platform(row['platform']), row['external_id'])
            urls = ['https://example.test/changed']
            if restore:
                urls.append(row['url'])
            for url in urls:
                with transaction(store.db):
                    store.publications.identify(item, ExternalReference(key, url))
                    store.processing.reconcile_accepted_item(item)

            assert old is not None and not store.queue.valid(old)
            release.set()
            await tasks._ai
            row = store.db.execute('SELECT summarized_content FROM publications WHERE id=%s', (item,)).fetchone()
            import json

            assert json.loads(row['summarized_content']) == {}, row['summarized_content']
        finally:
            release.set()
            if tasks._ai:
                await tasks._ai
            store.db.close()

    asyncio.run(scenario())


def test_url_invalidation_survives_restart_with_saved_results_intact(tmp_path):
    from tests.support.storage import Store

    store, item, execution, tasks = worker_library(tmp_path)
    try:
        asyncio.run(pass_worker(workers(execution, tasks)[0], tasks))
        asyncio.run(pass_worker(workers(execution, tasks)[1], tasks))
        row = store.db.execute(
            'SELECT platform,external_id,filtered_content,summarized_content FROM publications WHERE id=%s', (item,)
        ).fetchone()
        before = tuple(row)[2:]
        with transaction(store.db):
            store.publications.identify(
                item,
                ExternalReference(
                    ExternalKey(Platform(row['platform']), row['external_id']), 'https://example.test/new'
                ),
            )
        store.db.close()
        store = Store(tmp_path, lambda _: None)
        row = store.db.execute(
            'SELECT filtered_content,summarized_content FROM publications WHERE id=%s', (item,)
        ).fetchone()
        assert tuple(row) == before
        assert store.inputs.filter_result(item)['status'] == 'pending'
        assert store.theses.read(item) is None
        assert json.loads(row['summarized_content'])
    finally:
        store.db.close()


def test_linked_title_change_rollback_restores_running_parent(tmp_path):
    from tests.support.source import StructuredSource
    from tests.support.synthetic_material import material as Material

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
            job = store.jobs.claim_processing('filter', store.clock())
            prepared = execution.require_store().results.prepare(item, 'filter')
            assert job and prepared.input
            store.jobs.save_input(job, prepared.input)
        with pytest.raises(RuntimeError, match='rollback'):
            with transaction(store.db):
                material = StructuredSource(None).describe(
                    store.publication('linked'), Material('New title', 'Useful text')
                )
                job_for_collection = running_collection_job(store, 'fetch', 'linked')
                _, effects = execution.require_store().collected_publication.accept_content('linked', material)
                apply_simulated_collection(store, effects, job=job_for_collection)
                assert not store.queue.valid(job)
                raise RuntimeError('rollback')
        assert store.queue.valid(job)
        assert store.db.execute("SELECT title FROM publications WHERE id='linked'").fetchone()[0] == 'Old title'
    finally:
        store.db.close()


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


def test_cancelled_theses_stay_cancelled_when_settings_change(tmp_path, postgres_url):
    store, item, execution, tasks = worker_library(tmp_path, database_url=postgres_url)
    try:
        with transaction(store.db):
            subscription_action(store, 'update_settings', 'oko', 'global', Overrides(prompt_filters=''))
            storage_action(store.effects, 'settings_changed')
        asyncio.run(pass_worker(workers(execution, tasks)[1], tasks))
        with transaction(store.db):
            row = store.db.execute(
                "UPDATE jobs SET status='running',generation=generation+1 WHERE item=%s AND kind='theses' RETURNING id,generation",
                (item,),
            ).fetchone()
            store.jobs.cancel(Job(row['id'], 'theses', item, row['generation']))
        service = store.effects
        with transaction(store.db):
            service.update_settings('oko', 'global', Overrides(theses=False, prompt_filters=''))
        with transaction(store.db):
            service.update_settings('oko', 'global', Overrides(theses=True, prompt_filters=''))
        status = store.db.execute('SELECT status FROM jobs WHERE id=%s', (row['id'],)).fetchone()[0]
        assert status == 'cancelled'
        assert store.theses.read(item) is not None
    finally:
        store.db.close()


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
