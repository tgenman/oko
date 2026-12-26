from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.publications import filter_state
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery


def test_completion_metadata_includes_hidden_and_survives_restart(tmp_path):
    from tests.support.filters import FilterSource, filter_model, setup_filters
    from tests.support.reader import wait_for

    options = dict(source=FilterSource(), token='test', api_only=True, codex_client=filter_model([]))
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        setup_filters(client)
        cards = wait_for(
            client,
            lambda: (
                rows
                if len(rows := read_all_cards(client, '/api/v3/cards')) == 2
                and all(filter_state(client.get('/api/v3/publication/' + r['id']).json()) == 'ready' for r in rows)
                else None
            ),
        )
        for card in cards:
            assert client.post('/api/v3/materials/' + card['id'] + '/viewed').status_code == 200
        nav = client.get('/api/v3/reading-composition').json()
        assert nav['feeds'][0]['count'] == 0
        assert nav['feeds'][0]['has_unviewed'] is True
        assert len(read_all_cards(client, '/api/v3/cards?show_hidden=true')) == 1
        preview = client.post('/api/v3/folders/fixture/completion/preview').json()
        assert client.post('/api/v3/folders/fixture/completion', json={'token': preview['token']}).status_code == 200
        assert client.get('/api/v3/reading-composition').json()['feeds'][0]['has_unviewed'] is False
        assert client.get('/api/v3/subscriptions').json()['feeds'][0]['id'] == 'fixture'
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get('/api/v3/reading-composition').json()['feeds'][0]['has_unviewed'] is False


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


def test_navigation_omits_history_reads_and_other_views_keep_history(tmp_path):
    feeds, _ = library(tmp_path, [2, 1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        nav = client.get('/api/v3/navigation')
        assert nav.status_code == 200
        assert int(nav.headers['X-Test-SQL']) <= 8
        assert not any(
            ('initial_history' in sql.lower() or 'history_members' in sql.lower()) for sql in app.state.last_sql
        )
        unchanged = client.get('/api/v3/navigation', headers={'If-None-Match': nav.headers['ETag']})
        assert unchanged.status_code == 304
        assert int(unchanged.headers['X-Test-SQL']) <= 8
        assert not any(
            ('initial_history' in sql.lower() or 'history_members' in sql.lower()) for sql in app.state.last_sql
        )

        body = nav.json()
        assert body['total'] == 3
        assert len(body['folders']) == 2
        listed = [feed for folder in body['folders'] for feed in folder['feeds']]
        assert {feed['id'] for feed in listed} == set(feeds)
        assert {folder['count'] for folder in body['folders']} == {1, 2}
        assert all({'id', 'title', 'avatar_url', 'count'} <= set(feed) for feed in listed)
        tag = nav.headers['etag']
        assert not unchanged.content
        assert client.patch('/api/v3/feeds/' + feeds[0], json={'title': 'Changed'}).status_code == 200
        updated = client.get('/api/v3/navigation', headers={'If-None-Match': tag})
        assert updated.status_code == 200 and updated.headers['etag'] != tag
        assert any(feed['title'] == 'Changed' for folder in updated.json()['folders'] for feed in folder['feeds'])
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


def test_restore_unread_is_preserved_during_projection(tmp_path):
    feeds, _ = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)

        def set_restore():
            store = app.state.host.require_store()
            with store.db:
                store.db.execute('UPDATE initial_history SET restore_unread=true WHERE feed=%s', (feeds[0],))

        client.portal.call(set_restore)
        response = client.get('/api/v3/settings/feed/' + feeds[0])
        assert response.status_code == 200, response.text
        assert response.json()['feed']['history']['state'] != 'absent'
        assert (
            client.portal.call(
                lambda: (
                    app.state.host.require_store()
                    .db.execute('SELECT restore_unread FROM initial_history WHERE feed=%s', (feeds[0],))
                    .fetchone()[0]
                )
            )
            is True
        )
