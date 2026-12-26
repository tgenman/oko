from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.job_claim import retry_job
from tests.support.storage import Store
from tests.support.youtube_action import youtube_action


def test_job_problem_change_invalidates_http_etag_and_rollback_preserves_it(tmp_path, postgres_url):
    from fastapi.testclient import TestClient

    from tests.support.app import create_app
    from tests.support.reader import HEADERS

    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True)
    with TestClient(app, headers=HEADERS) as client:

        def seed():
            store = app.state.host.require_store()
            with store.db:
                return store.db.execute(
                    "INSERT INTO jobs(kind,item,status,generation) VALUES ('discover','feed','running',1) RETURNING id"
                ).fetchone()[0]

        job_id = client.portal.call(seed)
        first = client.get('/api/v3/status/details')
        assert first.status_code == 200
        etag = first.headers['etag']
        assert client.get('/api/v3/status/details', headers={'If-None-Match': etag}).status_code == 304

        def fail_then_rollback():
            store = app.state.host.require_store()
            try:
                with transaction(store.db):
                    retry_job(store, Job(job_id, 'discover', 'feed', 1), 1, 'missing', code='synthetic-error')
                    raise RuntimeError('rollback')
            except RuntimeError:
                pass

        client.portal.call(fail_then_rollback)
        assert client.get('/api/v3/status/details', headers={'If-None-Match': etag}).status_code == 304

        def retry():
            store = app.state.host.require_store()
            retry_job(store, Job(job_id, 'discover', 'feed', 1), 1, 'missing', code='synthetic-error')

        client.portal.call(retry)
        updated = client.get('/api/v3/status/details', headers={'If-None-Match': etag})
        assert updated.status_code == 200 and updated.headers['etag'] != etag
        assert any(p['code'] == 'source_unavailable' for p in updated.json()['problems']['current'])
        statements = []
        client.portal.call(lambda: setattr(app.state.host.require_store().db, 'trace', statements.append))
        try:
            assert (
                client.get('/api/v3/status/details', headers={'If-None-Match': updated.headers['etag']}).status_code
                == 304
            )
        finally:
            client.portal.call(lambda: setattr(app.state.host.require_store().db, 'trace', None))
        assert not any('FROM jobs\n' in sql for sql in statements)


def test_configure_codex_resumes_only_jobs_waiting_for_a_model(tmp_path, postgres_url):
    from oko.processing.execution import CodexChoice, CodexSettings
    from tests.support.storage_action import storage_action

    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            for item, code in [
                ('choice', 'codex-choice'),
                ('private', 'ai-permission'),
                ('failure', 'processing-failed'),
            ]:
                store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES (%s,'rss',%s)", (item, item))
                store.db.execute(
                    "INSERT INTO jobs(kind,item,status,next,reason_code,reason_message) VALUES ('filter',%s,'pending',123,%s,'waiting')",
                    (item, code),
                )
        choice = CodexChoice(model='synthetic', reasoning_effort='low', fast=False)
        storage_action(store.effects, 'configure_codex', CodexSettings(filter=choice, theses=choice))
        assert [
            tuple(row)
            for row in store.db.execute(
                "SELECT item,next,reason_code,reason_message FROM jobs WHERE kind='filter' ORDER BY item"
            )
        ] == [
            ('choice', 0, None, None),
            ('failure', 123, 'processing-failed', 'waiting'),
            ('private', 123, 'ai-permission', 'waiting'),
        ]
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
