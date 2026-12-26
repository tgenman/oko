import pytest

from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.job_claim import retry_job
from tests.support.storage import Store
from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action
from tests.support.youtube_action import youtube_action


@pytest.mark.parametrize(
    'operation,expected_status,expected_generation',
    [
        ('cancel', 'cancelled', 2),
        ('block', 'blocked', 1),
    ],
)
def test_stopping_running_processing_preserves_generation_and_rollback(
    tmp_path,
    postgres_url,
    operation,
    expected_status,
    expected_generation,
):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('feed','feed','Feed','default','rss','rss','connected',ARRAY[]::text[])"
            )
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('article','other_web','article','feed')"
            )
            job_id = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation,reason_code,reason_message) VALUES ('theses','article','running',1,'model-invalid','failure') RETURNING id"
            ).fetchone()[0]
        job = Job(job_id, 'theses', 'article', 1)
        before = store.problems.current(1)
        with pytest.raises(ValueError, match='rollback'):
            with transaction(store.db):
                getattr(store.jobs, operation)(job)
                raise ValueError('rollback')
        assert tuple(store.db.execute('SELECT status,generation FROM jobs WHERE id=%s', (job_id,)).fetchone()) == (
            'running',
            1,
        )
        assert store.problems.current(1) == before
        with transaction(store.db):
            getattr(store.jobs, operation)(Job(job_id, 'theses', 'article', 0))
        assert tuple(store.db.execute('SELECT status,generation FROM jobs WHERE id=%s', (job_id,)).fetchone()) == (
            'running',
            1,
        )
        with transaction(store.db):
            getattr(store.jobs, operation)(job)
        assert tuple(store.db.execute('SELECT status,generation FROM jobs WHERE id=%s', (job_id,)).fetchone()) == (
            expected_status,
            expected_generation,
        )
    finally:
        store.db.close()


def test_settings_reconciliation_and_problem_roll_back_together(tmp_path, postgres_url):
    from oko.subscriptions.subscriptions import Overrides
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        with store.db:
            row = store.db.execute(
                "UPDATE jobs SET status='pending',reason_message='failure',reason_code='model-invalid' WHERE kind='filter' AND item=%s RETURNING id",
                (item,),
            ).fetchone()
        before = store.problems.current(1)
        assert before
        with pytest.raises(ValueError, match='rollback'):
            with transaction(store.db):
                subscription_action(store, 'update_settings', 'feed', 'fixture', Overrides(filter_enabled=False))
                storage_action(store.effects, 'settings_changed', 'feed', 'fixture')
                assert store.db.execute('SELECT status FROM jobs WHERE id=%s', (row['id'],)).fetchone()[0] == 'blocked'
                raise ValueError('rollback')
        assert store.db.execute('SELECT status FROM jobs WHERE id=%s', (row['id'],)).fetchone()[0] == 'pending'
        assert store.problems.current(1) == before
    finally:
        store.db.close()


def test_settings_reenable_blocked_processing_with_same_input(tmp_path, postgres_url):
    from oko.subscriptions.subscriptions import Overrides
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        before = store.db.execute(
            "SELECT id,input_snapshot FROM jobs WHERE kind='filter' AND item=%s", (item,)
        ).fetchone()
        for enabled, expected in [(False, None), (True, 'pending')]:
            with transaction(store.db):
                subscription_action(store, 'update_settings', 'feed', 'fixture', Overrides(filter_enabled=enabled))
                storage_action(store.effects, 'settings_changed', 'feed', 'fixture')
            after = store.db.execute(
                "SELECT input_snapshot,status FROM jobs WHERE kind='filter' AND item=%s", (item,)
            ).fetchone()
            if expected is None:
                assert after is None
            else:
                assert tuple(after) == (before['input_snapshot'], expected)
    finally:
        store.db.close()


def test_processing_waits_for_pending_initial_collection_even_with_text(tmp_path, postgres_url):
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute("UPDATE publications SET status='pending_collection' WHERE id=%s", (item,))

            preparation = store.results.prepare(item, 'filter')
            assert preparation.outcome == 'waiting' and preparation.reason == 'input_pending'
            store.db.execute("UPDATE publications SET status='pending_filtering' WHERE id=%s", (item,))
            preparation = store.results.prepare(item, 'filter')
            assert preparation.outcome == 'model' and preparation.input is not None
            assert store.results.candidates('filter', item=item)
    finally:
        store.db.close()


def test_mark_viewed_through_store_keeps_retry_without_status_get(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('feed','feed','Feed','default','rss','rss','connected',ARRAY[]::text[])"
            )
            store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('item','rss','item')")
            store.db.execute("UPDATE publications SET feed_id='feed' WHERE id='item'")
            job_id = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation) VALUES ('filter','item','running',1) RETURNING id"
            ).fetchone()[0]
        retry_job(store, Job(job_id, 'filter', 'item', 1), 1, 'missing', code='synthetic-error')
        before = store.problems.current(1)
        assert [p['code'] for p in before] == ['synthetic-error']
        with transaction(store.db):
            assert store.mutations.viewed_set(['item'])
        assert store.problems.current(1) == before
    finally:
        store.db.close()


def test_http_etag_after_caption_deadline_without_host_tick(tmp_path, postgres_url):
    from fastapi.testclient import TestClient

    from tests.support.app import create_app
    from tests.support.reader import HEADERS

    clock = [100.0]
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app, headers=HEADERS) as client:

        def setup():
            store = app.state.host.require_store()
            with store.db:
                store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('p','youtube','p')")
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','synthetic','captions','pending')"
                )
                job_id = store.db.execute(
                    "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1) RETURNING id"
                ).fetchone()[0]
            retry_job(store, Job(job_id, 'download_media', 'm', 1), 1, 'missing', code='synthetic-error')
            youtube_action(store, 'blocked', clock[0], 900)
            app.state.host.execution.check_storage = None

        client.portal.call(setup)
        paused = client.get('/api/v3/status/details')
        assert paused.status_code == 200
        clock[0] = 1001.0
        after = client.get('/api/v3/status/details', headers={'If-None-Match': paused.headers['etag']})
        assert after.status_code == 200
        problem = next(p for p in after.json()['problems']['current'] if p['code'] == 'source_unavailable')

        assert problem['created_at']
        assert client.get('/api/v3/status/details', headers={'If-None-Match': after.headers['etag']}).status_code == 304
        committed = client.get('/api/v3/status/details')
        assert committed.headers['etag'] == after.headers['etag']
        assert committed.json()['problems'] == after.json()['problems']


def test_processing_retry_clears_previous_reason_without_shortening_source_wait(tmp_path, postgres_url):
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        with transaction(store.db):
            deadline = store.wall_clock() + 3600
            row = store.db.execute(
                "UPDATE jobs SET status='failed',generation=5,reason_code='source-wait',reason_message='old',wait_scope='source',retry_at=%s,next=123 WHERE kind='filter' AND item=%s RETURNING id",
                (deadline, item),
            ).fetchone()
            assert row is not None
            assert store.processing.retry_processing(item, 'filter')
            job = store.db.execute(
                'SELECT status,generation,wait_scope,retry_at,reason_code,reason_message FROM jobs WHERE id=%s',
                (row['id'],),
            ).fetchone()
            assert tuple(job) == ('pending', 6, 'source', deadline, None, None)
    finally:
        store.db.close()
