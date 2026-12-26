"""Navigation reads feed facts without losing history from full responses."""

from fastapi.testclient import TestClient

from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery


def test_navigation_omits_history_reads_and_other_views_keep_history(tmp_path):
    feeds, _ = library(tmp_path, [1, 1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        nav = client.get('/api/v3/navigation')
        assert nav.status_code == 200
        assert int(nav.headers['X-Test-SQL']) <= 8
        assert not any('initial_history' in sql.lower() for sql in app.state.last_sql)
        unchanged = client.get('/api/v3/navigation', headers={'If-None-Match': nav.headers['ETag']})
        assert unchanged.status_code == 304
        assert int(unchanged.headers['X-Test-SQL']) <= 8
        assert not any('initial_history' in sql.lower() for sql in app.state.last_sql)

        subscriptions = client.get('/api/v3/subscriptions')
        assert subscriptions.status_code == 200
        histories = {feed['id']: feed['history'] for feed in subscriptions.json()['feeds']}
        assert set(histories) == set(feeds)
        assert all(value['state'] != 'absent' for value in histories.values())
        composition = client.get('/api/v3/reading-composition')
        assert composition.status_code == 200
        assert {item['feed']['id']: item['feed']['history'] for item in composition.json()['feeds']} == histories
        for feed in feeds:
            settings = client.get('/api/v3/settings/feed/' + feed)
            assert settings.status_code == 200
            assert settings.json()['feed']['history'] == histories[feed]
        details = client.get('/api/v3/status/details')
        assert details.status_code == 200
        assert {item['feed_id']: item['history'] for item in details.json()['initial_histories']} == histories

        assert client.delete('/api/v3/feeds/' + feeds[0]).status_code == 200

        def deleted_feed_history():
            store = app.state.host.require_store()
            basic = store.subscriptions.feeds(include_deleted=True)
            full = store.subscriptions.feeds_with_history(include_deleted=True)
            return next(f for f in basic if f['id'] == feeds[0]), next(f for f in full if f['id'] == feeds[0])

        basic, full = client.portal.call(deleted_feed_history)
        assert 'initial_history' not in basic
        assert full['initial_history'] is not None
        assert feeds[0] not in [item['id'] for item in client.get('/api/v3/subscriptions').json()['feeds']]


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
