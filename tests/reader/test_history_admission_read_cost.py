"""Read marks update status without touching the history tables."""

from fastapi.testclient import TestClient

from oko.storage.transaction import transaction
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery
from tests.support.storage import Store


def test_viewing_history_member_updates_progress_without_writing_history(tmp_path):
    feeds, items = library(tmp_path, [1])
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            store.db.execute("UPDATE publications SET content='{}' WHERE id=ANY(%s)", (items,))
            store.subscriptions.history.enroll(feeds[0], items, True)
    finally:
        store.db.close()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        status_path = '/api/v3/status/details'
        tag = client.get(status_path).headers['ETag']
        response = client.post('/api/v3/cards/read', json={'ids': items})
        assert response.status_code == 204, response.text
        statements = list(app.state.last_sql)
        assert not any('history_members' in q.lower() or 'initial_history' in q.lower() for q in statements)

        def progress():
            return app.state.host.require_store().subscriptions.history.status(feeds[0])

        assert client.portal.call(progress)['viewed'] == 1
        fresh = client.get(status_path, headers={'If-None-Match': tag})
        assert fresh.status_code == 200 and fresh.headers['ETag'] != tag
        assert fresh.json()['initial_histories'][0]['history']['progress']['viewed'] == 1

        def undo():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.mutations.unviewed_set(items)

        client.portal.call(undo)
        undone = client.get(status_path, headers={'If-None-Match': fresh.headers['ETag']})
        assert undone.status_code == 200
        assert undone.json()['initial_histories'][0]['history']['progress']['viewed'] == 0
