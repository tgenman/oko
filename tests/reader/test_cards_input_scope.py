import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from oko.storage.transaction import transaction
from tests.support.performance_seed import seed
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery
from tests.support.reading_measurements import ReadingMeasurements
from tests.support.storage import database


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


def test_linked_media_and_empty_children_do_not_create_n_plus_one(tmp_path):
    seed(tmp_path, 50)
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)

        def link_children():
            store = app.state.host.require_store()
            parents = [
                row['id']
                for row in store.db.execute(
                    'SELECT id FROM publications WHERE feed_id IS NOT NULL ORDER BY published_at DESC,id LIMIT 200'
                )
            ]
            child_rows, links = [], []
            child, media = str(uuid4()), str(uuid4())
            key = 'media/' + child + '/preview.png'
            path = tmp_path / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'synthetic-image')
            for index, parent in enumerate(parents):
                identity = child if index == 0 else str(uuid4())
                content = {
                    'blocks': [{'type': 'media', 'role': 'image', 'media_id': media}] if index == 0 else [],
                    'extra': {},
                }
                url = 'https://example.org/linked/' + identity
                child_rows.append((identity, url, url, json.dumps(content)))
                links.append((parent, identity))
            # Exercise the 400-ID split as well as empty media for most children.
            for _ in range(202):
                identity = str(uuid4())
                url = 'https://example.org/linked/' + identity
                child_rows.append((identity, url, url, json.dumps({'blocks': [], 'extra': {}})))
                links.append((parents[0], identity))
            with transaction(store.db):
                store.db.executemany(
                    """INSERT INTO publications(id,url,platform,external_id,feed_id,title,content,status)
                    VALUES (%s,%s,'other_web',%s,NULL,'Linked',%s::jsonb,'ready')""",
                    child_rows,
                )
                store.db.executemany(
                    'INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,%s)', links
                )
                store.db.execute(
                    """INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,mime_type,storage_key,status)
                    VALUES (%s,%s,'image','https://example.org/image','preview.png','image/png',%s,'ready')""",
                    (media, child, key),
                )
            return parents[0], child, media

        first, child, media = client.portal.call(link_children)
        tracing(client, app)
        costs = []
        for limit in (1, 40, 200):
            response = client.get('/api/v3/cards', params={'limit': limit})
            assert response.status_code == 200, response.text
            items = response.json()['items']
            assert len(items) == limit
            assert items[0]['id'] == first
            assert items[0]['preview_url'] == '/api/v3/materials/' + child + '/media/' + media
            costs.append(int(response.headers['X-Test-SQL']))
        assert max(costs) <= 11, costs
        assert max(costs) - min(costs) <= 1, costs
        tag = response.headers['ETag']

        def remove_preview():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute("UPDATE media_files SET status='unavailable' WHERE id=%s", (media,))
                store.db.execute('UPDATE publications SET content=content WHERE id=%s', (child,))

        client.portal.call(remove_preview)
        changed = client.get('/api/v3/cards', params={'limit': 200}, headers={'If-None-Match': tag})
        assert changed.status_code == 200
        assert changed.headers['ETag'] != tag
        assert changed.json()['items'][0]['preview_url'] is None
        assert (
            client.get(
                '/api/v3/cards', params={'limit': 200}, headers={'If-None-Match': changed.headers['ETag']}
            ).status_code
            == 304
        )


def test_selected_cost_does_not_move_to_files_or_json(tmp_path):
    results = []
    for others in [26, 100]:
        root = tmp_path / str(others)

        feeds, _ = library(root, [26, 1, 1, 1])
        # Only the number of foreign rows varies. Copy an accepted record in each
        # feed in one statement instead of running discovery for every extra row.
        with database(root) as db:
            db.execute(
                """INSERT INTO publications(id,platform,external_id,feed_id,url,title,content,status,discovered_at)
                SELECT p.id || '-' || n, p.platform, p.external_id || '-' || n, p.feed_id,
                       p.url || '-' || n, p.title, p.content, p.status, n
                FROM publications p CROSS JOIN generate_series(2,%s) AS n
                WHERE p.feed_id <> %s""",
                (others, feeds[0]),
            )
            assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 26 + 3 * others
        app = traced_app(root)
        with TestClient(app, headers=HEADERS) as client, ReadingMeasurements(client, app, root) as measure:
            response, cost = measure.request('selected', 'GET', '/api/v3/cards', params={'feed': feeds[0]})
            assert len(response.json()['items']) == 26
            assert cost['content_opens'] == 0
            assert len(measure.files) == 0
            results.append(cost)
    for key in ['sql', 'content_opens', 'content_stats', 'read_bytes', 'json_loads', 'json_input_bytes']:
        assert results[1][key] <= results[0][key] + 2, (key, results)
    output = Path(os.environ.get('OKO_TEST_ARTIFACT_DIR', tmp_path))
    output.mkdir(parents=True, exist_ok=True)
    (output / 'foreign-materials.json').write_text(json.dumps(results, indent=2))
    print('SCOPE_ACCEPTANCE', json.dumps(results))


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
