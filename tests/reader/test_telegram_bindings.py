import base64

import httpx
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.reader import HEADERS
from tests.support.telegram_web import page
from tests.support.v3 import TestClient as SchemaClient


def test_web_binding_needs_no_account_and_duplicates_are_normalized(tmp_path):
    from tests.support.telegram import settled

    raw = page([(392, 'Public post')]).replace('fixture', 'telegram').encode()
    calls = []

    def reply(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=raw)

    with SchemaClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(reply)), headers=HEADERS
    ) as client:
        response = client.post(
            '/api/v3/telegram/connect', json={'source_locator': 'https://t.me/s/Telegram/392', 'folder': 'Web'}
        )
        assert response.status_code == 200, response.text
        feed = response.json()['feed_id']
        assert (
            client.post(
                '/api/v3/telegram/connect',
                json={'feed_id': feed, 'source_locator': 'https://t.me/s/Telegram/392', 'folder': 'Web'},
            ).status_code
            == 422
        )
        assert response.json()['access'] == {
            'kind': 'web',
            'username': 'telegram',
            'preview_url': 'https://t.me/s/telegram',
        }
        card = settled(client)[0]
        material = client.get('/api/v3/publication/' + card['id']).json()
        assert material['content']['extra']['telegram']['members'] == [392]
        assert 'source' not in material
        collected_calls = len(calls)
        assert collected_calls >= 1
        assert (
            client.post('/api/v3/telegram/connect', json={'source_locator': '@TELEGRAM', 'folder': 'Other'}).status_code
            == 409
        )
        assert len(calls) == collected_calls
        state = client.get('/api/v3/subscriptions').json()['feeds'][0]
        assert state['id'] == feed


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR9sAAAAASUVORK5CYII=')


def test_web_avatar_is_saved_locally_without_browser_cdn_access(tmp_path):
    requests = []

    def reply(request):
        requests.append(str(request.url))
        if request.url.host == 'cdn.example.org':
            return httpx.Response(200, content=PNG, headers={'Content-Type': 'image/png'})
        return httpx.Response(
            200,
            text='<i class="tgme_page_photo_image bgcolor4"><img src="https://cdn.example.org/avatar.jpg"></i>'
            + page([(11, 'Public post')]),
        )

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(reply)), headers=HEADERS
    ) as client:
        result = client.post(
            '/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Web', access={'kind': 'web'})
        )
        assert result.status_code == 200, result.text
        feed = client.get('/api/v3/subscriptions').json()['feeds'][0]
        assert client.get(feed['avatar_url']).content == PNG
        assert any('cdn.example.org' in url for url in requests)
        assert client.get('/api/v3/status').json()['diagnostic_count'] == 0
