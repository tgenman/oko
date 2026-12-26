"""Telegraph enrichment through public Telegram web collection."""

import httpx

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.publications import body_text, reasons
from tests.support.telegram import configure_fast_web, settled
from tests.support.telegram_web import page
from tests.support.v3 import TestClient


def test_article_completion_and_retry_keep_previous_copy_without_false_edit(tmp_path):
    import time

    post = 'Original https://telegra.ph/One'
    phase = [0]

    async def response(request):
        if request.url.host == 'api.telegra.ph':
            if phase[0] == 0:
                return httpx.Response(200, json={'ok': False, 'error': 'PAGE_NOT_FOUND'})
            if phase[0] == 2:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    'ok': True,
                    'result': {
                        'title': 'Article',
                        'content': [
                            {'tag': 'p', 'children': ['Version two' if phase[0] == 3 else 'Version one']},
                            {'tag': 'img', 'attrs': {'src': 'https://cdn.example/image?signature=' + str(phase[0])}},
                        ],
                    },
                },
            )
        if request.url.host == 'cdn.example':
            return httpx.Response(200, content=b'known-article-image')
        return httpx.Response(200, text=page([(11, post)]))

    options = dict(token='test', api_only=True, rss_transport=httpx.MockTransport(response))
    with TestClient(create_app(tmp_path, **options), headers={'Authorization': 'Bearer test'}) as client:
        configure_fast_web(client)
        body = dict(source_locator='@fixture', folder='Inbox')
        client.post('/api/v3/telegram/connect', json=body)
        deadline = time.monotonic() + 15
        pending = None
        while time.monotonic() < deadline:
            cards = read_all_cards(client, '/api/v3/cards')
            if cards:
                pending = client.get('/api/v3/publication/' + cards[0]['id']).json()
                if any('Статья Telegraph недоступна' in reason for reason in reasons(pending)):
                    break
            time.sleep(0.02)
        assert pending and any('Статья Telegraph недоступна' in reason for reason in reasons(pending))
        identity = pending['id']
        phase[0] = 1
        client.post('/api/v3/materials/' + identity + '/retry')
        settled(client)
        from tests.support.reader import wait_for

        loaded = wait_for(
            client,
            lambda: (
                value
                if 'Version one' in body_text(value := client.get('/api/v3/publication/' + identity).json())
                and all(media['status'] == 'ready' for media in value['media'])
                else None
            ),
        )
        assert all(media['status'] == 'ready' for media in loaded['media']) and 'previous_versions' not in loaded
        assert 'Version one' in body_text(loaded)
        assert loaded['linked_publications'] != pending['linked_publications']
        image = [media for media in loaded['media'] if media['url'] is not None][0]['url']
        phase[0] = 2
        client.post('/api/v3/materials/' + identity + '/retry')
        settled(client)
        retained = client.get('/api/v3/publication/' + identity).json()
        assert body_text(retained) == body_text(loaded) and all(
            media['status'] == 'ready' for media in retained['media']
        )
        assert (
            'previous_versions' not in retained
            and retained['content'] == loaded['content']
            and retained['linked_publications'] == loaded['linked_publications']
        )
        assert client.get(image).content == b'known-article-image'
        phase[0] = 3
        client.post('/api/v3/materials/' + identity + '/retry')
        settled(client)
        changed = client.get('/api/v3/publication/' + identity).json()
        assert 'Version one' in body_text(changed) and 'previous_versions' not in changed


def test_late_article_after_feed_deletion_finishes_and_is_retained(tmp_path):
    import asyncio
    import threading
    import time

    started, cancelled, release = threading.Event(), threading.Event(), threading.Event()
    assets = []

    async def response(request):
        if request.url.host == 'api.telegra.ph':
            started.set()
            try:
                while not release.is_set():
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                cancelled.set()
                while not release.is_set():
                    await asyncio.sleep(0.01)
            return httpx.Response(
                200,
                json={
                    'ok': True,
                    'result': {
                        'title': 'Late',
                        'content': [{'tag': 'img', 'attrs': {'src': 'https://cdn.example/late.jpg'}}],
                    },
                },
            )
        if request.url.host == 'cdn.example':
            assets.append(str(request.url))
            return httpx.Response(200, content=b'late')
        return httpx.Response(200, text=page([(11, 'Original https://telegra.ph/Late')]))

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(response)),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        result = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        assert started.wait(10)
        try:
            assert client.delete('/api/v3/feeds/' + result.json()['feed_id']).status_code == 200
            assert not cancelled.is_set()
            release.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not assets:
                time.sleep(0.02)
            assert assets
            assert not read_all_cards(client, '/api/v3/cards')
            restored = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
            assert restored.status_code == 200 and restored.json()['feed_id'] == result.json()['feed_id']
        finally:
            release.set()
    assert not list((tmp_path / 'staging').rglob('incoming-*'))
