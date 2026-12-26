from fastapi.testclient import TestClient

from oko.storage.feeds.history import History
from oko.storage.postgres_connection import PostgresConnection
from oko.subscriptions.history import InitialHistory
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, wait_for_recovery


def test_compact_status_and_details_revalidate_independently(tmp_path):
    library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        first = client.get('/api/v3/status')
        assert first.status_code == 200
        body = first.json()
        assert body['enabled'] is False
        assert body['collection']['state'] == 'idle'
        assert body['processing']['state'] == 'idle'
        assert isinstance(body['problems'], list)
        assert not {'work', 'initial_histories', 'youtube'} & body.keys()
        assert body['runtime_state'] == 'disabled' and not body['work_allowed']
        repeated = client.get('/api/v3/status', headers={'If-None-Match': first.headers['etag']})
        assert repeated.status_code == 304 and not repeated.content
        details = client.get('/api/v3/status/details')
        assert details.status_code == 200
        assert {'current', 'count', 'updated_at'} <= details.json()['problems'].keys()
        assert (
            client.get('/api/v3/status/details', headers={'If-None-Match': details.headers['etag']}).status_code == 304
        )
        assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
        changed = client.get('/api/v3/status', headers={'If-None-Match': first.headers['etag']})
        assert changed.status_code == 200 and changed.json()['enabled'] is True


def test_refresh_resumes_paused_history_and_continues_other_work(tmp_path):
    from oko.storage.processing.scheduling import refresh_feed
    from oko.storage.transaction import transaction

    feeds, _ = library(tmp_path, [1, 1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)

        def refresh():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.subscriptions.history.pause(feeds[0], True)
                store.db.execute(
                    "UPDATE jobs SET status='failed',reason_message='failed' WHERE kind IN ('fetch','discover')"
                )
                store.db.execute("""INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status)
                    SELECT 'm'||id,id,'photo','','photo','unavailable' FROM publications""")
                store.db.execute("""INSERT INTO jobs(kind,item,status,reason_code)
                    SELECT 'download_media',id,'unavailable','media_unavailable' FROM media_files""")
                for feed in feeds:
                    refresh_feed(store.subscriptions, store.jobs, feed, [])
            assert not store.subscriptions.history.status(feeds[0])['paused']
            for kind in ('discover', 'fetch', 'download_media'):
                rows = store.db.execute('SELECT status,reason_message FROM jobs WHERE kind=%s', (kind,)).fetchall()
                assert [tuple(row) for row in rows] == [('pending', None)] * len(feeds)

        client.portal.call(refresh)


def test_status_revalidates_after_history_changes_during_projection(tmp_path):
    feeds, _ = library(tmp_path, [1])
    dsn = (tmp_path / '.test-database-url').read_text().strip()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)

        def install():
            store = app.state.host.require_store()
            previous = store.problems.current
            fired = False

            def interleave(now):
                nonlocal fired
                found = previous(now)
                if not fired:
                    fired = True
                    connection = PostgresConnection(dsn)
                    try:
                        with connection:
                            History(connection).discovery_state(feeds[0], {'warnings': ['late change']})
                    finally:
                        connection.close()
                return found

            store.problems.current = interleave
            return previous

        previous = client.portal.call(install)

        def restore_current():
            app.state.host.require_store().problems.current = previous

        try:
            first = client.get('/api/v3/status/details')
            assert first.status_code == 200, first.text

            refreshed = client.get('/api/v3/status/details', headers={'If-None-Match': first.headers['ETag']})
            assert refreshed.status_code == 200, refreshed.text
            assert any(
                'late change' in entry['history']['progress']['warnings']
                for entry in refreshed.json()['initial_histories']
            )
        finally:
            client.portal.call(restore_current)


def test_catalog_tracks_cancellation_and_run_replacement_without_validators(tmp_path):
    feeds, items = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        path = '/api/v3/subscriptions'

        def apply_change(action):
            store = app.state.host.require_store()
            with store.db:
                history = store.subscriptions.history
                if action == 'waiting':
                    history.enroll(feeds[0], items, False)
                    history.discovery_state(
                        feeds[0],
                        dict(
                            history_waiting=True,
                            history_error='short wait',
                            history_retry_at=1800000000.0,
                            warnings=['notice'],
                        ),
                    )
                elif action == 'cancelled':
                    history.cancel(feeds[0])
                else:
                    history.start(feeds[0], InitialHistory(count=3))

        run = None
        for change in ['waiting', 'cancelled', 'new']:
            client.portal.call(apply_change, change)
            response = client.get(path, headers={'If-None-Match': '"old-tag"'})
            assert response.status_code == 200, response.text
            assert 'etag' not in response.headers
            history = response.json()['feeds'][0]['history']
            if change == 'waiting':
                assert history['state'] == 'waiting'
                assert history['progress']['warnings'] == ['notice']
                assert history['progress']['discovery_problem']['message'] == 'short wait'
                assert history['retry_at'] is not None
                run = history['run']
            elif change == 'cancelled':
                assert history['state'] == 'cancelled' and history['run'] == run
                assert history['progress']['stop_reason'] == 'cancelled'
            else:
                assert history['run'] != run
                assert history['selection'] == {'mode': 'count', 'count': '3'}
                assert history['progress']['warnings'] == [] and history['progress']['available'] == 0
