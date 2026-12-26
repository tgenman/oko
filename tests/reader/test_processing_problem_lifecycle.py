from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action
from tests.support.job_claim import retry_job
import json
import pytest
from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.storage import Store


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
    from tests.support.worker_library import worker_library
    from oko.subscriptions.subscriptions import Overrides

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
                storage_action(store, 'settings_changed', 'feed', 'fixture')
                assert store.db.execute('SELECT status FROM jobs WHERE id=%s', (row['id'],)).fetchone()[0] == 'blocked'
                raise ValueError('rollback')
        assert store.db.execute('SELECT status FROM jobs WHERE id=%s', (row['id'],)).fetchone()[0] == 'pending'
        assert store.problems.current(1) == before
    finally:
        store.db.close()


def test_settings_reenable_blocked_processing_with_same_input(tmp_path, postgres_url):
    from tests.support.worker_library import worker_library
    from oko.subscriptions.subscriptions import Overrides

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        before = store.db.execute(
            "SELECT id,input_snapshot FROM jobs WHERE kind='filter' AND item=%s", (item,)
        ).fetchone()
        for enabled, expected in [(False, 'blocked'), (True, 'pending')]:
            with transaction(store.db):
                subscription_action(store, 'update_settings', 'feed', 'fixture', Overrides(filter_enabled=enabled))
                storage_action(store, 'settings_changed', 'feed', 'fixture')
            after = store.db.execute(
                'SELECT id,input_snapshot,status FROM jobs WHERE id=%s', (before['id'],)
            ).fetchone()
            assert (after['id'], after['input_snapshot'], after['status']) == (
                before['id'],
                before['input_snapshot'],
                expected,
            )
    finally:
        store.db.close()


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
            assert store.jobs.retry_processing(item, 'filter')
            job = store.db.execute(
                'SELECT status,generation,wait_scope,retry_at,reason_code,reason_message FROM jobs WHERE id=%s',
                (row['id'],),
            ).fetchone()
            assert tuple(job) == ('pending', 6, 'source', deadline, None, None)
    finally:
        store.db.close()


def test_changed_processing_input_clears_previous_job_reason(tmp_path, postgres_url):
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        with store.db:
            row = store.db.execute(
                "UPDATE jobs SET status='failed',reason_code='model-invalid',reason_message='old' WHERE kind='filter' AND item=%s RETURNING id",
                (item,),
            ).fetchone()
            assert row is not None
            store.jobs.reconcile('filter', [(item, 'changed-input-signature', False, 'new-revision')])
            job = store.db.execute(
                'SELECT status,reason_code,reason_message FROM jobs WHERE id=%s', (row['id'],)
            ).fetchone()
            assert tuple(job) == ('pending', None, None)
    finally:
        store.db.close()


def test_processing_waits_for_pending_initial_collection_even_with_text(tmp_path, postgres_url):
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute("UPDATE publications SET status='pending_collection' WHERE id=%s", (item,))
            from oko.storage.processing_state import ProcessingRepository

            preparation = ProcessingRepository(store).prepare(item, 'filter')
            assert preparation.outcome == 'waiting' and preparation.reason == 'input_pending'
    finally:
        store.db.close()


def test_processing_uses_saved_content_after_collection(tmp_path, postgres_url):
    from tests.support.worker_library import worker_library
    from oko.storage.processing_state import ProcessingRepository

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute("UPDATE publications SET status='pending_filtering' WHERE id=%s", (item,))
            preparation = ProcessingRepository(store).prepare(item, 'filter')
            assert preparation.outcome == 'model' and preparation.input is not None
            assert ProcessingRepository(store).candidates('filter', item=item)
    finally:
        store.db.close()


def test_work_status_uses_job_reason_and_ignores_completed_absence(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id) VALUES ('article','other_web','article')"
            )
            store.db.execute(
                "INSERT INTO jobs(kind,item,status,reason_code,reason_message) VALUES ('filter','article','pending','model-invalid','Current explanation')"
            )
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('sub','article','subtitle','','subtitle','unavailable')"
            )
            store.db.execute(
                "INSERT INTO jobs(kind,item,status,reason_code,reason_message) VALUES ('download_media','sub','done','subtitles_absent','No subtitles')"
            )
            work = store.work_summary(include_problems=True)
            assert len(work) == 1 and work[0].error_code == 'model-invalid'
            deadline = store.wall_clock() + 120
            db = store.db
            db.execute(
                "UPDATE jobs SET reason_code=NULL,reason_message=NULL,wait_scope='source',retry_at=%s,next=%s WHERE kind='filter' AND item='article'",
                (deadline, store.clock() + 120),
            )
            waiting = store.work_summary()
            assert len(waiting) == 1 and waiting[0].error_code == 'source-wait' and waiting[0].retry_at is not None
            db.execute(
                "UPDATE jobs SET status='failed',wait_scope=NULL,retry_at=NULL WHERE kind='filter' AND item='article'"
            )
            failed = store.work_summary(include_problems=True)
            assert len(failed) == 1 and failed[0].status == 'failed' and failed[0].error_code == 'filter-failed'
    finally:
        store.db.close()
