import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.presence import presence
from tests.support.reader import setup_reader
from tests.support.synthetic_source import SyntheticSource

HEADERS = {'Authorization': 'Bearer test'}


def test_disabled_oko_rejects_every_external_command_but_keeps_local_settings(tmp_path):
    with TestClient(create_app(tmp_path, token='test', source=SyntheticSource()), headers=HEADERS) as client:
        item = setup_reader(client, theses=False)
        config = {
            'filter': {'model': 'fixture', 'reasoning_effort': 'low'},
            'theses': {'model': 'fixture', 'reasoning_effort': 'low'},
        }
        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
        commands = [
            ('POST', '/api/v3/collect', None),
            ('POST', '/api/v3/collect', {'scope': 'feed', 'feed_id': 'fixture'}),
            ('POST', f'/api/v3/materials/{item}/retry', None),
            ('POST', f'/api/v3/materials/{item}/theses/retry', None),
            ('POST', f'/api/v3/materials/{item}/filter/retry', None),
            ('POST', f'/api/v3/materials/{item}/regenerate', None),
            ('POST', '/api/v3/feeds/verify', {'url': 'https://synthetic.test/rss'}),
            (
                'POST',
                '/api/v3/feeds',
                {'url': 'https://synthetic.test/rss', 'verification': 'old', 'title': 'Feed', 'folder': 'News'},
            ),
            ('GET', '/api/v3/processors/codex/models', None),
            ('PUT', '/api/v3/processors/codex', config),
            ('POST', '/api/v3/processors/codex/check', None),
            (
                'POST',
                '/api/v3/telegram/connect',
                {'source_locator': '@fixture', 'access': {'kind': 'web'}, 'folder': 'News'},
            ),
            ('POST', '/api/v3/feeds/fixture/history', {'mode': 'count', 'count': '10'}),
        ]
        for method, path, body in commands:
            response = client.request(method, path, **({'json': body} if body is not None else {}))
            assert response.status_code == 409, (path, response.text)
            assert response.json()['code'] == 'runtime_disabled', (path, response.text)
        assert client.patch('/api/v3/settings/oko/global', json={'theses': True}).status_code == 200


def test_power_rejects_late_download_and_resumes_interrupted_material(tmp_path):
    import asyncio
    import threading
    import time

    from oko.collection.contracts import DiscoveryResult
    from tests.support.presence import presence
    from tests.support.reader import wait_for
    from tests.support.source import publication
    from tests.support.synthetic_material import material as Material

    started, release = threading.Event(), threading.Event()

    class Source:
        changes = None
        attempts = 0

        async def discover(self, cursor):
            return DiscoveryResult((publication('https://synthetic.test/article', time.time()),), 'done')

        async def fetch(self, publication):
            self.attempts += 1
            if self.attempts == 1:
                started.set()
                while not release.is_set():
                    try:
                        await asyncio.sleep(0.005)
                    except asyncio.CancelledError:
                        continue
                return Material('Late result', 'Must never be accepted')
            return Material('Fresh result', 'Resumed successfully')

    source = Source()
    with TestClient(create_app(tmp_path, token='test', source=source), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
        presence(client, 'reader')
        try:
            assert started.wait(2)
            started_at = time.monotonic()
            assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
            assert time.monotonic() - started_at < 1
        finally:
            release.set()
        time.sleep(0.08)
        cards = read_all_cards(client, '/api/v3/cards')
        assert source.attempts == 1
        assert all('blocks' not in client.get('/api/v3/publication/' + card['id']).json()['content'] for card in cards)
        assert 'Must never be accepted' not in client.get('/api/v3/publication/' + cards[0]['id']).text
        assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
        client.post('/api/v3/collect')  # Explicit retry advances the interrupted fetch deadline.
        # Card and publication are separate HTTP snapshots: the fetch may finish
        # between them. Assert title and readiness from the same publication.
        ready = wait_for(
            client,
            lambda: [
                publication
                for c in read_all_cards(client, '/api/v3/cards')
                if 'blocks' in (publication := client.get('/api/v3/publication/' + c['id']).json())['content']
            ],
        )
        assert ready[0]['title'] == 'Fresh result'
        from tests.support.publications import body_text

        assert body_text(ready[0]) == 'Resumed successfully'


def test_web_connection_does_not_start_preview_when_power_is_off(tmp_path):
    import httpx

    previews = []

    def preview(request):
        previews.append(str(request.url))
        return httpx.Response(503)

    app = create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(preview))
    with TestClient(app, headers=HEADERS) as client:
        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
        result = client.post('/api/v3/telegram/connect', json={'source_locator': '@fixture', 'folder': 'News'})
        assert result.status_code == 409
        assert previews == []
        assert client.get('/api/v3/subscriptions').json()['feeds'] == []


def test_v3_explicit_status_security_and_query_validation_preserve_runtime(tmp_path):
    with TestClient(create_app(tmp_path, token='test', api_only=True)) as client:
        assert client.get('/api/v3/status').json()['code'] == 'session_required'
        assert (
            client.get('/api/v3/status', headers={**HEADERS, 'Origin': 'http://foreign.test'}).json()['code']
            == 'origin_not_allowed'
        )
        state = client.get('/api/v3/status', headers=HEADERS)
        assert state.status_code == 200, state.text
        assert state.json()['lifetime'] == {'kind': 'explicit'}
        response = client.post('/api/v3/stop?extra=secret%20value', headers=HEADERS)
        assert response.status_code == 422
        assert 'secret value' not in response.text
        assert client.get('/api/v3/status', headers=HEADERS).json()['runtime_state'] == 'running'
        response = client.post('/api/v3/stop', headers=HEADERS)
        assert response.status_code == 200
        assert response.json() == {'ok': True}
        assert client.get('/api/v3/status', headers=HEADERS).json()['runtime_state'] == 'stopped'
        for owner in ('feeds', 'folders'):
            response = client.post(f'/api/v3/{owner}/fixture/completion', headers=HEADERS, json={'token': 'late'})
            assert (response.status_code, response.json()['code']) == (409, 'runtime_stopped')


def test_stop_does_not_wait_for_connect_and_rejects_late_metadata(tmp_path: Path):
    import httpx

    from tests.support.telegram_web import page

    connecting, release = threading.Event(), threading.Event()

    async def preview(request):
        connecting.set()
        while not release.is_set():
            try:
                await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                continue
        return httpx.Response(200, text=page([(11, 'Public post')]))

    kwargs = dict(token='test', rss_transport=httpx.MockTransport(preview))
    with TestClient(create_app(tmp_path, **kwargs), headers=HEADERS) as client:
        presence(client, 'a')
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                client.post, '/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Новости')
            )
            try:
                assert connecting.wait(2)
                started = time.monotonic()
                assert client.post('/api/v3/stop').status_code == 200
                assert time.monotonic() - started < 0.8
            finally:
                release.set()
            assert pending.result(timeout=2).status_code != 200
    with TestClient(create_app(tmp_path, **kwargs), headers=HEADERS) as client:
        assert client.get('/api/v3/subscriptions').json()['feeds'] == []
