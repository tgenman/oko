import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from oko.storage.transaction import transaction
from tests.support.app import create_app
from tests.support.storage import Store, database
from tests.support.subscriptions import configured_sources

HEADERS = {'Authorization': 'Bearer test-token'}
PATH = '/api/v3/folders/{folder}'


def bundled():
    return json.loads((Path(__file__).resolve().parents[2] / 'oko/reader/generated/openapi.json').read_text())


def validate_reply(spec, path, method, response):
    schema = spec['paths'][path][method]['responses'][str(response.status_code)]['content']['application/json'][
        'schema'
    ]
    Draft202012Validator(dict(schema, components=spec['components'])).validate(response.json())


@pytest.mark.parametrize('connection', ['needs_connection', 'unavailable'])
def test_nonempty_folder_blocks_deletion_even_without_visible_items(tmp_path, connection):
    configured_sources(tmp_path, [('https://source.test/feed', 'Alpha', 'Folder')])
    with database(tmp_path) as db:
        db.execute('UPDATE feeds SET connection = %s', (connection,))
    with TestClient(create_app(tmp_path, token='test-token'), headers=HEADERS) as client:
        catalog = client.get('/api/v3/subscriptions').json()
        folder = catalog['folders'][0]['id']
        before = client.get('/api/v3/status/details').json()['problems']['current']
        response = client.delete('/api/v3/folders/' + folder)
        assert response.status_code == 409, response.text
        assert response.json()['code'] == 'folder_not_empty'
        validate_reply(bundled(), PATH, 'delete', response)
        assert client.get('/api/v3/subscriptions').json() == catalog
        assert client.get('/api/v3/status/details').json()['problems']['current'] == before


def test_empty_folder_deletion_cleans_settings_and_rechecks_new_members(tmp_path):
    configured_sources(tmp_path, [('https://a.test/feed', 'A', 'Empty'), ('https://b.test/feed', 'B', 'Other')])
    with TestClient(create_app(tmp_path, token='test-token'), headers=HEADERS) as client:
        catalog = client.get('/api/v3/subscriptions').json()
        empty, other = (
            next(f for f in catalog['folders'] if f['title'] == title)['id'] for title in ['Empty', 'Other']
        )
        feed = next(f for f in catalog['feeds'] if f['folder_id'] == empty)['id']
        assert client.patch('/api/v3/settings/folder/' + empty, json={'theses': True}).status_code == 200
        assert client.patch('/api/v3/feeds/' + feed, json={'folder_id': other}).status_code == 200
        # A feed arrives after the client has observed the empty folder.
        assert client.patch('/api/v3/feeds/' + feed, json={'folder_id': empty}).status_code == 200
        assert client.delete('/api/v3/folders/' + empty).status_code == 409
        assert client.patch('/api/v3/feeds/' + feed, json={'folder_id': other}).status_code == 200
        response = client.delete('/api/v3/folders/' + empty)
        assert response.status_code == 200, response.text
        validate_reply(bundled(), PATH, 'delete', response)
        result = client.get('/api/v3/subscriptions').json()
        assert [f['id'] for f in result['folders']] == [other]
        assert len(result['feeds']) == 2
        assert client.get('/api/v3/settings/folder/' + empty).status_code == 404
        assert client.delete('/api/v3/folders/' + empty).status_code == 404


def test_folder_creation_and_move_are_atomic_and_survive_restart(tmp_path):
    configured_sources(tmp_path, [('https://a.test/feed', 'Alpha', 'Old'), ('https://b.test/feed', 'Beta', 'Other')])
    with TestClient(create_app(tmp_path, token='test-token'), headers=HEADERS) as client:
        before = client.get('/api/v3/subscriptions').json()
        alpha, beta = before['feeds']
        feed = alpha
        for body, status in [
            ({'new_folder': ''}, 422),
            ({'new_folder': '   '}, 422),
            ({'new_folder': None}, 422),
            ({'new_folder': 'x' * 201}, 422),
            ({'new_folder': ' Old '}, 400),
            ({'new_folder': 'New', 'folder_id': feed['folder_id']}, 400),
        ]:
            response = client.patch('/api/v3/feeds/' + feed['id'], json=body)
            assert response.status_code == status, response.text
            assert client.get('/api/v3/subscriptions').json() == before
        assert client.patch('/api/v3/feeds/missing', json={'new_folder': 'Ghost'}).status_code == 404
        assert client.get('/api/v3/subscriptions').json() == before
        client.patch('/api/v3/settings/feed/' + alpha['id'], json={'prompt_filters': 'Keep this'})
        response = client.patch('/api/v3/feeds/' + alpha['id'], json={'new_folder': '  Cosmos  '})
        assert response.status_code == 200, response.text
        spec = json.loads((Path(__file__).resolve().parents[2] / 'oko/reader/generated/openapi.json').read_text())
        schema = spec['paths']['/api/v3/feeds/{identity}']['patch']['responses']['200']['content']['application/json'][
            'schema'
        ]
        Draft202012Validator(dict(schema, components=spec['components'])).validate(response.json())
        after = client.get('/api/v3/subscriptions').json()
        new = next(f for f in after['folders'] if f['title'] == 'Cosmos')
        assert response.json() == dict(alpha, folder_id=new['id'])
        assert next(f for f in after['feeds'] if f['id'] == beta['id']) == beta
        assert all(f in after['folders'] for f in before['folders'])
        assert client.get('/api/v3/settings/feed/' + alpha['id']).json()['overrides']['prompt_filters'] == 'Keep this'
        assert client.patch('/api/v3/feeds/' + alpha['id'], json={'new_folder': 'Cosmos'}).status_code == 400
        assert client.get('/api/v3/subscriptions').json() == after
    with TestClient(create_app(tmp_path, token='test-token'), headers=HEADERS) as client:
        assert client.get('/api/v3/subscriptions').json() == after


def test_feed_removal_rolls_back_with_reader_transaction(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with transaction(store.db):
            store.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('f','f','Feed','default','rss','rss','connected',ARRAY[]::text[])"
            )
            store.db.execute("INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('p','rss','p','f')")
        with pytest.raises(ValueError, match='rollback'):
            with transaction(store.db):
                store.subscriptions.remove_feed('f')
                assert store.db.execute("SELECT deleted FROM feeds WHERE id='f'").fetchone()[0]
                raise ValueError('rollback')
        assert not store.db.execute("SELECT deleted FROM feeds WHERE id='f'").fetchone()[0]
        with transaction(store.db):
            store.subscriptions.remove_feed('f')
        assert store.db.execute("SELECT deleted FROM feeds WHERE id='f'").fetchone()[0]
        assert store.db.execute("SELECT feed_id FROM publications WHERE id='p'").fetchone()[0] == 'f'
    finally:
        store.db.close()
