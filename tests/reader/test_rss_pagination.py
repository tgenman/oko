"""RSS history through the reader HTTP boundary and synthetic external pages."""

import time

import httpx
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.feed_url import HEADERS, add, verify
from tests.support.rss_history import page


def reader(root, reply):
    return TestClient(
        create_app(root, token='test', api_only=True, rss_enabled=True, rss_transport=httpx.MockTransport(reply)),
        headers=HEADERS,
    )


def wait_history(client, identity, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get('/api/v3/settings/feed/' + identity)
        assert response.status_code == 200, response.text
        history = response.json()['feed']['history']
        if history['state'] == 'complete':
            return history
        time.sleep(0.02)
    raise AssertionError(history)


def test_cycle_preserves_partial_history(tmp_path):
    def reply(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=page([3], '<atom:link rel="next" href="/older"/>'))
        if request.url.path == '/older':
            return httpx.Response(200, text=page([2], '<atom:link rel="next" href="/feed"/>'))
        return httpx.Response(200, text='<article>Full article</article>')

    with reader(tmp_path, reply) as client:
        feed = add(
            client, verify(client, 'https://source.test/feed'), initial_history={'mode': 'count', 'count': 3}
        ).json()['id']
        progress = wait_history(client, feed)['progress']
        assert progress['stop_reason'] == 'cycle'
        assert progress['loaded'] == 2


def test_cancel_rejects_late_page_and_requires_new_selection(tmp_path):
    import asyncio
    import threading

    started = threading.Event()

    async def reply(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=page([3], '<atom:link rel="next" href="/older"/>'))
        if request.url.path == '/older':
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return httpx.Response(200, text=page([2]))  # Deliberately ignore cancellation.
        return httpx.Response(200, text='<article>Full article</article>')

    with reader(tmp_path, reply) as client:
        feed = add(
            client, verify(client, 'https://source.test/feed'), initial_history={'mode': 'count', 'count': 2}
        ).json()['id']
        assert started.wait(5)
        assert client.delete('/api/v3/feeds/' + feed + '/history').status_code == 200
        time.sleep(0.1)
        history = client.get('/api/v3/settings/feed/' + feed).json()['feed']['history']
        assert history['state'] == 'cancelled'
        assert history['progress']['stop_reason'] == 'cancelled'
        assert history['progress']['available'] == 0  # No discoveries commit until cursor_before fixes the window.
        assert all(not c['source_url'].endswith('/2') for c in read_all_cards(client, '/api/v3/cards'))
