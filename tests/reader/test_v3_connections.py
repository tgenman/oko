from concurrent.futures import ThreadPoolExecutor

import httpx

from tests.support.app import create_app
from tests.support.feed_url import HEADERS, RSS, add, client_for, verify
from tests.support.presence import presence
from tests.support.v3 import TestClient


def test_single_feed_default_and_strict_history(tmp_path):
    with TestClient(
        create_app(
            tmp_path,
            token='test',
            api_only=True,
            rss_transport=httpx.MockTransport(lambda r: httpx.Response(200, text=RSS)),
        ),
        headers=HEADERS,
    ) as client:
        checked = client.post('/api/v3/feeds/verify', json={'url': 'https://source.test/feed'})
        assert checked.status_code == 200, checked.text
        value = checked.json()
        assert value['state'] == 'new'
        body = dict(
            url=value['candidate']['url'], title=value['candidate']['title'], verification=value['verification']
        )
        for history in [
            None,
            {},
            {'mode': 'count'},
            {'mode': 'count', 'count': 20},
            {'mode': 'count', 'count': '0'},
            {'mode': 'count', 'count': '01'},
            {'mode': 'count', 'count': '-1'},
            {'mode': 'count', 'count': '1e3'},
            {'mode': 'count', 'count': '20', 'timezone': 'UTC'},
            {'mode': 'date', 'date': '2025-02-30', 'timezone': 'UTC'},
            {'mode': 'date', 'date': '2025-01-01', 'timezone': 'invalid'},
        ]:
            response = client.post('/api/v3/feeds', json=dict(body, initial_history=history))
            assert response.status_code == 422, response.text
            assert client.get('/api/v3/subscriptions').json()['feeds'] == []
        response = client.post('/api/v3/feeds', json=body)
        assert response.status_code == 200, response.text
        assert response.json()['history']['selection'] == {'mode': 'count', 'count': '20'}
        assert client.post('/api/v3/feeds/verify', json={'url': body['url']}).json()['state'] == 'existing'


def test_connection_errors_and_history_conflicts_have_typed_codes(tmp_path):
    from tests.support.subscriptions import configured_sources

    configured_sources(tmp_path, [('https://source.test/old', 'Old', 'Saved')], history=False)
    with TestClient(create_app(tmp_path, token='test', api_only=True), headers=HEADERS) as client:
        feed = client.get('/api/v3/subscriptions').json()['feeds'][0]
        assert feed['history'] == {'state': 'absent'}
        response = client.delete('/api/v3/feeds/' + feed['id'] + '/history')
        assert response.status_code == 409, response.text
        assert response.json()['code'] == 'history_conflict'
        assert client.get('/api/v3/subscriptions').json()['feeds'][0]['history'] == feed['history']
        assert client.delete('/api/v3/feeds/missing/history').status_code == 404
        assert client.post('/api/v3/feeds/missing/history', json={'mode': 'count', 'count': '20'}).status_code == 404
        started = client.post(
            '/api/v3/feeds/' + feed['id'] + '/history',
            json={'mode': 'count', 'count': '20'},
        )
        assert started.status_code == 200, started.text
        result = client.post(
            '/api/v3/feeds', json={'url': 'https://source.test/new', 'title': 'New', 'verification': 'expired'}
        )
        assert result.status_code == 409 and result.json()['code'] == 'verification_expired'
        assert client.post('/api/v3/feeds/verify', json={'url': 'https://t.me/example_channel'}).status_code == 400
        assert client.post('/api/v3/feeds/verify', json={'url': 'https://offline.test/feed'}).status_code == 503
        for path in ['/api/v3/import', '/api/v3/import/preview']:
            assert client.post(path, json={'opml': '<opml><body/></opml>'}).status_code in (404, 405)


def test_feed_verification_is_url_bound_and_only_add_persists(tmp_path):
    with client_for(tmp_path) as client:
        presence(client, 'reader')
        assert (
            client.post('/api/v3/feeds', json={'url': 'https://example.org/feed.xml', 'title': 'X'}).status_code == 422
        )
        checked = verify(client)
        assert add(client, checked, url='https://example.org/other').status_code == 409
        assert checked['candidate']['title'] == 'Новости & книги'
        assert client.get('/api/v3/subscriptions').json() == {'folders': [], 'feeds': []}
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: add(client, checked, title='Моё название'), range(2)))
        assert all(response.status_code == 200 for response in responses)
        feed = responses[0].json()
        assert responses[1].json()['id'] == feed['id']
        assert feed['title'] == 'Моё название'
        assert feed['kind'] == feed['transport'] == 'rss'
        assert client.get('/api/v3/subscriptions').json()['feeds'] == [feed]
        client.patch('/api/v3/feeds/' + feed['id'], json={'importance': 'high'})
        repeated = add(client, checked, title='Другое', folder='Другая').json()
        assert repeated['id'] == feed['id']
        assert repeated['title'] == feed['title']
        assert repeated['folder_id'] == feed['folder_id']
        assert repeated['importance'] == 'high'
        checked_again = verify(client)
        assert checked_again['existing_feed']['id'] == feed['id']
        assert len(client.get('/api/v3/subscriptions').json()['folders']) == 1
    with client_for(tmp_path) as client:
        assert client.get('/api/v3/subscriptions').json()['feeds'] == [repeated]
