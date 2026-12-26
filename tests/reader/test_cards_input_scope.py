from fastapi.testclient import TestClient

from oko.storage.transaction import transaction
from tests.support.performance_seed import seed
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery


def test_cards_have_bounded_cost_and_preserve_read_and_hidden_filters(tmp_path):
    seed(tmp_path, 50)
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        empty = client.get('/api/v3/cards', params={'feed': 'missing'})
        assert empty.status_code == 200 and empty.json()['items'] == []
        assert int(empty.headers['X-Test-SQL']) <= 4
        for limit in (1, 40, 200):
            response = client.get('/api/v3/cards', params={'limit': limit})
            assert response.status_code == 200, response.text
            cards = response.json()['items']
            assert len(cards) == limit
            assert int(response.headers['X-Test-SQL']) <= 9
            unchanged = client.get(
                '/api/v3/cards', params={'limit': limit}, headers={'If-None-Match': response.headers['ETag']}
            )
            assert unchanged.status_code == 304
            assert int(unchanged.headers['X-Test-SQL']) <= 5
        assert len({card['feed_id'] for card in cards}) == 4
        viewed, hidden = cards[0]['id'], cards[1]['id']
        assert client.post('/api/v3/cards/read', json={'ids': [viewed]}).status_code == 204

        def hide():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute("UPDATE publications SET status='filter_out' WHERE id=%s", (hidden,))

        client.portal.call(hide)

        def identities(**params):
            result = client.get('/api/v3/cards', params={'limit': 200, **params})
            assert result.status_code == 200, result.text
            return {card['id'] for card in result.json()['items']}

        assert viewed not in identities() and hidden not in identities()
        assert viewed in identities(show_read='true')
        assert hidden in identities(show_hidden='true')


def test_publication_and_conditional_read_skip_history_but_hide_deleted_feed(tmp_path):
    feeds, items = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)

        first = client.get('/api/v3/publication/' + items[0])
        assert first.status_code == 200, first.text
        assert first.json()['id'] == items[0]
        queries = list(app.state.last_sql)
        assert not any('initial_history' in query.lower() or 'history_members' in query.lower() for query in queries)
        assert len(queries) <= 12, queries

        unchanged = client.get('/api/v3/publication/' + items[0], headers={'If-None-Match': first.headers['ETag']})
        assert unchanged.status_code == 304, unchanged.text
        queries = list(app.state.last_sql)
        assert not any('initial_history' in query.lower() or 'history_members' in query.lower() for query in queries)
        assert len(queries) <= 12, queries

        assert client.delete('/api/v3/feeds/' + feeds[0]).status_code == 200
        hidden = client.get('/api/v3/publication/' + items[0], headers={'If-None-Match': first.headers['ETag']})
        assert hidden.status_code == 404, hidden.text
