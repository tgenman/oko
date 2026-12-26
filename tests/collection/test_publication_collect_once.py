"""Completed source content is collected once; discovery remains repeatable."""

import httpx
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.presence import presence
from tests.support.reader import wait_for
from tests.support.rss import import_feed, rss, wait_cards


def test_collect_does_not_refetch_a_successfully_saved_article_or_file(tmp_path):
    calls = []
    version = [1]

    def source(request):
        calls.append(request.url.path)
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        if request.url.path == '/article':
            return httpx.Response(200, text=f'<article><p>Version {version[0]}</p><img src="/image.png"></article>')
        return httpx.Response(200, content=f'image-{version[0]}'.encode(), headers={'content-type': 'image/png'})

    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(source)),
        headers={'Authorization': 'Bearer test-token'},
    ) as client:
        client.patch('/api/v3/settings/oko/global', json={'theses': False})
        import_feed(client)
        presence(client, 'reader')
        item = wait_cards(client)[0]['id']
        original = wait_for(
            client,
            lambda: (
                value
                if (value := client.get('/api/v3/publication/' + item).json())
                and any(file['url'] for file in value['media'])
                else None
            ),
        )
        saved_url = next(file['url'] for file in original['media'] if file['url'])
        assert client.get(saved_url).content == b'image-1'
        wait_for(client, lambda: client.get('/api/v3/status/details').json()['work'] == [{'phase': 'idle'}])
        counts = (calls.count('/article'), calls.count('/image.png'))
        assert counts == (1, 1), calls
        version[0] = 2
        assert client.post('/api/v3/collect').status_code == 200
        wait_for(client, lambda: client.get('/api/v3/status/details').json()['work'] == [{'phase': 'idle'}])
        current = client.get('/api/v3/publication/' + item).json()
        assert 'source_deleted' not in current and 'changed' not in current
        from tests.support.storage import database

        with database(tmp_path) as db:
            rows = db.execute(
                'SELECT content FROM publications WHERE id=%s OR id IN (SELECT target_publication_id FROM publication_links WHERE source_publication_id=%s)',
                (item, item),
            ).fetchall()
        assert all(
            '_input_hash' not in row[0].get('extra', {}) and '_collection_revision' not in row[0].get('extra', {})
            for row in rows
        )
        assert 'changed' not in client.get('/api/v3/cards').json()['items'][0]
        assert (calls.count('/article'), calls.count('/image.png')) == counts
        assert any('Version 1' in str(article['content']) for article in current['linked_publications'])
        assert client.get(saved_url).content == b'image-1'


def test_article_then_media_retry_without_refetching_saved_content(tmp_path):
    import time

    calls = []
    offset = [0.0]

    def source(request):
        calls.append(request.url.path)
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        if request.url.path == '/article':
            if calls.count('/article') == 1:
                return httpx.Response(503)
            return httpx.Response(200, text='<article><p>Recovered article</p><img src="/image.png"></article>')
        if calls.count('/image.png') == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=b'image', headers={'content-type': 'image/png'})

    options = dict(
        token='test-token',
        rss_enabled=True,
        rss_transport=httpx.MockTransport(source),
        clock=lambda: time.monotonic() + offset[0],
        wall_clock=lambda: time.time() + offset[0],
    )
    with TestClient(create_app(tmp_path, **options), headers={'Authorization': 'Bearer test-token'}) as client:
        client.patch(
            '/api/v3/settings/oko/global', json={'theses': False, 'retry_initial_seconds': 60, 'retry_max_seconds': 120}
        )
        import_feed(client)
        presence(client, 'reader')
        item = wait_cards(client, idle=False)[0]['id']
        wait_for(
            client,
            lambda: any(
                job['operation'] == 'fetch' and job['reason_message']
                for job in client.get('/api/v3/publication/' + item).json()['jobs']
            ),
        )
        offset[0] += 61
        value = wait_for(
            client,
            lambda: (
                v
                if (v := client.get('/api/v3/publication/' + item).json())
                and any('Recovered article' in str(article['content']) for article in v['linked_publications'])
                else None
            ),
        )
        assert calls.count('/article') == 2
        assert value['linked_publications'][0]['status'] == 'ready'
        wait_for(
            client,
            lambda: any(
                job['operation'] == 'download_media' and job['reason_message']
                for job in client.get('/api/v3/publication/' + item).json()['jobs']
            ),
        )
        offset[0] += 61
        wait_for(
            client,
            lambda: any(
                file['status'] == 'ready' and file['url']
                for file in client.get('/api/v3/publication/' + item).json()['media']
            ),
        )
        assert calls.count('/image.png') == 2
        assert calls.count('/article') == 2


def test_retry_rejects_late_response_from_previous_fetch_generation(tmp_path):
    import asyncio
    import threading

    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    attempts = [0]

    async def source(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        attempts[0] += 1
        if attempts[0] == 1:
            started.set()
            while not release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass
            finished.set()
            return httpx.Response(200, text='<article><p>Old late response</p></article>')
        return httpx.Response(200, text='<article><p>Current response</p></article>')

    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(source)),
        headers={'Authorization': 'Bearer test-token'},
    ) as client:
        try:
            client.patch('/api/v3/settings/oko/global', json={'theses': False})
            import_feed(client)
            presence(client, 'reader')
            item = wait_cards(client, idle=False)[0]['id']
            assert started.wait(10)
            assert client.post('/api/v3/materials/' + item + '/retry').status_code == 200
            current = wait_for(
                client,
                lambda: (
                    v
                    if (v := client.get('/api/v3/publication/' + item).json())
                    and any('Current response' in str(article['content']) for article in v['linked_publications'])
                    else None
                ),
            )
            release.set()
            assert finished.wait(10)
            wait_for(client, lambda: client.get('/api/v3/status/details').json()['work'] == [{'phase': 'idle'}])
            latest = client.get('/api/v3/publication/' + item).json()
            assert latest['linked_publications'][0]['content'] == current['linked_publications'][0]['content']
            assert 'Old late response' not in str(latest['linked_publications'])
        finally:
            release.set()
