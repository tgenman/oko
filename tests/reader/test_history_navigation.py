"""HTTP navigation uses only feed facts."""

from fastapi.testclient import TestClient

from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery


def test_navigation_avoids_history_and_preserves_full_subscription_history(tmp_path):
    feeds, _ = library(tmp_path, [2, 1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        response = client.get('/api/v3/navigation')
        assert response.status_code == 200
        queries = list(app.state.last_sql)
        assert not any('initial_history' in query.lower() or 'history_members' in query.lower() for query in queries)
        unchanged = client.get('/api/v3/navigation', headers={'If-None-Match': response.headers['ETag']})
        assert unchanged.status_code == 304
        assert not any(
            'initial_history' in query.lower() or 'history_members' in query.lower() for query in app.state.last_sql
        )
        composition = client.get('/api/v3/reading-composition')
        assert composition.status_code == 200
        histories = {entry['feed']['id']: entry['feed']['history']['state'] for entry in composition.json()['feeds']}
        assert set(histories) == set(feeds)
        assert all(state != 'absent' for state in histories.values())
        subscriptions = client.get('/api/v3/subscriptions')
        assert subscriptions.status_code == 200
        assert all(feed['history']['state'] != 'absent' for feed in subscriptions.json()['feeds'])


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
