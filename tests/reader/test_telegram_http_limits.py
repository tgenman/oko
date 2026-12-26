import time

import httpx
import pytest

from tests.support.app import create_app
from tests.support.synthetic_source import SyntheticSource
from tests.support.telegram_web import page
from tests.support.v3 import TestClient

HEADERS = {'Authorization': 'Bearer test'}


@pytest.mark.parametrize('configured', [False, True], ids=['retry-after', 'settings'])
def test_telegram_backoff_uses_configured_delay_without_shortening_existing_wait(tmp_path, configured):
    import json

    from tests.support.storage import database

    calls = []
    wall = [1800000000.0]

    def response(request):
        calls.append(str(request.url))
        return httpx.Response(429, headers={'Retry-After': '120'})

    options = dict(token='test', api_only=True, rss_transport=httpx.MockTransport(response), wall_clock=lambda: wall[0])
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        if configured:
            assert (
                client.patch(
                    '/api/v3/settings/oko/global', json={'retry_initial_seconds': 600, 'retry_max_seconds': 1200}
                ).status_code
                == 200
            )
        assert (
            client.post(
                '/api/v3/telegram/connect', json={'source_locator': '@firstchannel', 'folder': 'Inbox'}
            ).status_code
            == 503
        )
        if configured:
            with database(tmp_path) as db:
                state = json.loads(db.execute("SELECT value FROM state WHERE key='telegram-http:html'").fetchone()[0])
            assert state['until'] == wall[0] + 600
            assert client.patch('/api/v3/settings/oko/global', json={'retry_initial_seconds': 60}).status_code == 200
        assert (
            client.post(
                '/api/v3/telegram/connect', json={'source_locator': '@secondchannel', 'folder': 'Inbox'}
            ).status_code
            == 503
        )
        assert len(calls) == 1
        assert client.get('/api/v3/subscriptions').status_code == 200
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert (
            client.post(
                '/api/v3/telegram/connect', json={'source_locator': '@thirdchannel', 'folder': 'Inbox'}
            ).status_code
            == 503
        )
        assert len(calls) == 1
        wall[0] += 601 if configured else 121
        client.post('/api/v3/telegram/connect', json={'source_locator': '@thirdchannel', 'folder': 'Inbox'})
        assert len(calls) == 2


def test_feed_refresh_cannot_override_429_deadline_and_rss_keeps_working(tmp_path):
    from tests.support.telegram import settled

    calls = []
    wall = [1800000000.0]
    blocked = [False]

    def response(request):
        if request.url.host == 'example.org':
            return httpx.Response(
                200,
                text='<rss version="2.0"><channel><title>RSS</title><item><guid>one</guid><link>https://example.org/one</link><title>One</title><description>RSS text</description></item></channel></rss>',
            )
        calls.append(str(request.url))
        if blocked[0]:
            return httpx.Response(429, headers={'Retry-After': '120'})
        return httpx.Response(200, text=page([(11, 'Original')]))

    options = dict(
        token='test',
        api_only=True,
        rss_enabled=True,
        rss_transport=httpx.MockTransport(response),
        wall_clock=lambda: wall[0],
    )
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        feed = client.post('/api/v3/telegram/connect', json={'source_locator': '@fixture', 'folder': 'Inbox'}).json()[
            'feed_id'
        ]
        settled(client)
        blocked[0] = True
        count = len(calls)  # The worker may perform the request before POST returns.
        reply = client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': feed})
        assert reply.status_code == 200, reply.text
        deadline = time.monotonic() + 3
        while len(calls) == count and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(calls) == count + 1
        for _ in range(3):
            client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': feed})
            time.sleep(0.05)
        assert len(calls) == count + 1
        verified = client.post('/api/v3/feeds/verify', json={'url': 'https://example.org/feed'}).json()
        result = client.post(
            '/api/v3/feeds',
            json={
                'url': verified['candidate']['url'],
                'title': 'RSS',
                'verification': verified['verification'],
                'folder': 'Inbox',
            },
        )
        assert result.status_code == 200, result.text
        settled(client, 2)
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        client.post('/api/v3/collect')
        time.sleep(0.2)
        assert len(calls) == count + 1


READ = '/api/v3/settings/telegram-http'
WRITE = '/api/v3/settings/oko/global'


def test_rate_setting_defaults_validates_scope_persists_and_resets(tmp_path):
    options = dict(token='test', api_only=True, source=SyntheticSource())
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get(READ).json() == {'value': 2, 'origin': {'scope': 'default'}}
        for invalid in [0, -0.1, 10.1, 0.09, True, '2', [], {}]:
            assert client.patch(WRITE, json={'telegram_http_rps': invalid}).status_code == 422
        original = client.get(WRITE).json()
        assert client.patch(WRITE, json={'telegram_http_rps': 0.5}).status_code == 200
        assert client.get(READ).json() == {'value': 0.5, 'origin': {'scope': 'oko', 'owner': 'global'}}
        assert client.get(WRITE).json() == original
        feed = client.get('/api/v3/subscriptions').json()['feeds'][0]
        for target in ('folder/' + feed['folder_id'], 'feed/' + feed['id']):
            for value in (1, None):
                assert (
                    client.patch(
                        '/api/v3/settings/' + target, json={'telegram_http_rps': value, 'originals': False}
                    ).status_code
                    == 400
                )
            assert client.get('/api/v3/settings/' + target).json()['overrides'] == {}
        assert client.get(READ).json()['value'] == 0.5
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get(READ).json()['value'] == 0.5
        assert client.patch(WRITE, json={'telegram_http_rps': None}).status_code == 200
        assert client.get(READ).json() == {'value': 2, 'origin': {'scope': 'default'}}


def test_live_setting_changes_spacing_but_cannot_clear_a_429_pause(tmp_path):
    calls, limited = [], [False]

    def response(request):
        calls.append(time.monotonic())
        return httpx.Response(429, headers={'Retry-After': '120'}) if limited[0] else httpx.Response(200, text=page([]))

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(response)), headers=HEADERS
    ) as client:
        assert client.patch(WRITE, json={'telegram_http_rps': 10}).status_code == 200
        for name in ('firstchannel', 'secondchannel'):
            assert (
                client.post(
                    '/api/v3/telegram/connect', json={'source_locator': '@' + name, 'folder': 'Inbox'}
                ).status_code
                == 200
            )
        assert len(calls) >= 2
        assert 0.08 <= calls[1] - calls[0]
        limited[0] = True
        client.post('/api/v3/telegram/connect', json={'source_locator': '@thirdchannel', 'folder': 'Inbox'})
        count = len(calls)
        assert client.patch(WRITE, json={'telegram_http_rps': 1}).status_code == 200
        client.post('/api/v3/telegram/connect', json={'source_locator': '@fourthchannel', 'folder': 'Inbox'})
        assert len(calls) == count
        assert client.patch(WRITE, json={'telegram_http_rps': None}).status_code == 200
        client.post('/api/v3/telegram/connect', json={'source_locator': '@fifthchannel', 'folder': 'Inbox'})
        assert len(calls) == count
