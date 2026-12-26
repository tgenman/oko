"""A status ETag must not hide a concurrent history change."""

import pytest
from fastapi.testclient import TestClient

from oko.storage.feeds.history import History
from oko.storage.postgres_connection import PostgresConnection
from oko.subscriptions.history import InitialHistory
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, wait_for_recovery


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


def test_history_updates_invalidate_both_status_views(tmp_path):
    feeds, _ = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        paths = ['/api/v3/status', '/api/v3/status/details']
        tags = {path: client.get(path).headers['ETag'] for path in paths}

        def change(commit):
            store = app.state.host.require_store()
            with store.db:
                store.subscriptions.history.discovery_state(
                    feeds[0], {'warnings': ['waiting'], 'history_waiting': True}
                )
                if not commit:
                    raise ValueError('forced rollback')

        with pytest.raises(ValueError, match='forced rollback'):
            client.portal.call(change, False)
        for path in paths:
            assert client.get(path, headers={'If-None-Match': tags[path]}).status_code == 304
        client.portal.call(change, True)
        for path in paths:
            fresh = client.get(path, headers={'If-None-Match': tags[path]})
            assert fresh.status_code == 200
            assert fresh.headers['ETag'] != tags[path]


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
