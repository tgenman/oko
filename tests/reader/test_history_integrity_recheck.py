"""History repair must invalidate status and use bounded SQL during reconciliation."""

import psycopg
from fastapi.testclient import TestClient
from tests.support.reading_cost import library, traced_app, wait_for_recovery
from tests.support.reader import HEADERS


def test_invalid_member_outcome_changes_conditional_status_in_both_directions(tmp_path):
    feeds, _ = library(tmp_path, [1])
    dsn = (tmp_path / '.test-database-url').read_text().strip()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        healthy = client.get('/api/v3/status/details')
        assert healthy.status_code == 200
        with psycopg.connect(dsn, autocommit=True) as other:
            other.execute(
                "INSERT INTO history_members(feed,item,outcome) VALUES (%s,'invalid-item','garbage')", (feeds[0],)
            )
        damaged = client.get('/api/v3/status/details', headers={'If-None-Match': healthy.headers['ETag']})
        assert damaged.status_code == 200, damaged.text
        assert any(p['code'] == 'history_invalid' for p in damaged.json()['problems']['current'])
        with psycopg.connect(dsn, autocommit=True) as other:
            other.execute(
                "UPDATE history_members SET outcome='pending' WHERE feed=%s AND item='invalid-item'", (feeds[0],)
            )
        repaired = client.get('/api/v3/status/details', headers={'If-None-Match': damaged.headers['ETag']})
        assert repaired.status_code == 200, repaired.text
        assert not any(p['code'] == 'history_invalid' for p in repaired.json()['problems']['current'])


def test_deferred_presence_invalidates_status_when_added_and_removed(tmp_path):
    import json

    feeds, items = library(tmp_path, [1])
    dsn = (tmp_path / '.test-database-url').read_text().strip()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        healthy = client.get('/api/v3/status/details')
        assert healthy.status_code == 200
        with psycopg.connect(dsn, autocommit=True) as other:
            other.execute(
                "INSERT INTO history_deferred_events(feed,item,run_id,base_outcome,transitions) VALUES (%s,%s,%s,'pending',%s::jsonb)",
                (feeds[0], items[0], 'conflict', json.dumps({'pending': 'loaded'})),
            )
        pending = client.get('/api/v3/status/details', headers={'If-None-Match': healthy.headers['ETag']})
        assert pending.status_code == 200, pending.text
        assert any(p['code'] == 'history_invalid' for p in pending.json()['problems']['current'])
        with psycopg.connect(dsn, autocommit=True) as other:
            other.execute('DELETE FROM history_deferred_events WHERE feed=%s', (feeds[0],))
        cleared = client.get('/api/v3/status/details', headers={'If-None-Match': pending.headers['ETag']})
        assert cleared.status_code == 200, cleared.text
        assert not any(p['code'] == 'history_invalid' for p in cleared.json()['problems']['current'])


def test_readding_deleted_feed_with_damaged_history_refuses_without_reset(tmp_path):
    feeds, _ = library(tmp_path, [1])
    app = traced_app(tmp_path)
    url = 'https://fixture.test/feed/0'
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        assert client.delete('/api/v3/feeds/' + feeds[0]).status_code == 200

        def damage_and_allow_check():
            store = app.state.host.require_store()
            with store.db:
                store.db.execute("UPDATE initial_history SET selection='{broken' WHERE feed=%s", (feeds[0],))
            app.state.application._feed_checks['synthetic'] = url

        client.portal.call(damage_and_allow_check)
        assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
        response = client.post(
            '/api/v3/feeds',
            json={
                'url': url,
                'verification': 'synthetic',
                'title': 'restored',
                'folder': 'Folder 0',
                'initial_history': {'mode': 'count', 'count': '20'},
            },
        )
        assert response.status_code == 400, response.text
        assert 'Повреждена сохранённая история' in response.json()['message']

        def saved():
            store = app.state.host.require_store()
            return store.db.execute(
                'SELECT f.deleted,h.selection FROM feeds f JOIN initial_history h ON h.feed=f.id WHERE f.id=%s',
                (feeds[0],),
            ).fetchone()

        deleted, selection = client.portal.call(saved)
        assert deleted and selection == '{broken'


def test_deferred_events_invalidate_status_on_visibility_change_without_get_replay(tmp_path):
    import json
    from tests.support.reader import Clock

    feeds, items = library(tmp_path, [1])
    clock = Clock()
    app = traced_app(tmp_path, **clock.options())
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        assert client.delete('/api/v3/feeds/' + feeds[0]).status_code == 200

        def seed():
            store = app.state.host.require_store()
            with store.db:
                store.db.execute(
                    "INSERT INTO history_deferred_events(feed,item,run_id,base_outcome,transitions) VALUES (%s,%s,'old','pending',%s::jsonb)",
                    (
                        feeds[0],
                        items[0],
                        json.dumps(
                            {
                                state: state
                                for state in ('pending', 'retrying', 'unavailable', 'loaded', 'incomplete', 'viewed')
                            }
                        ),
                    ),
                )

        client.portal.call(seed)
        initial = client.get('/api/v3/status/details')
        assert initial.status_code == 200
        clock.now += 5
        refreshed = client.get('/api/v3/status/details', headers={'If-None-Match': initial.headers['ETag']})
        assert refreshed.status_code == 304

        def reactivate():
            store = app.state.host.require_store()
            with store.db:
                store.db.execute('UPDATE feeds SET deleted=false WHERE id=%s', (feeds[0],))

        client.portal.call(reactivate)
        active = client.get('/api/v3/status/details', headers={'If-None-Match': refreshed.headers['ETag']})
        assert active.status_code == 200, active.text
        assert any(p['code'] == 'history_invalid' for p in active.json()['problems']['current'])
        clock.now += 10
        assert (
            client.get('/api/v3/status/details').json()['problems']['current'] == active.json()['problems']['current']
        )
        same = client.get('/api/v3/status/details', headers={'If-None-Match': active.headers['ETag']})
        assert same.status_code == 304
        assert (
            client.portal.call(
                lambda: (
                    app.state.host.require_store()
                    .db.execute('SELECT count(*) FROM history_deferred_events WHERE feed=%s', (feeds[0],))
                    .fetchone()[0]
                )
            )
            == 1
        )
