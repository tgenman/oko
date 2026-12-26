"""Viewing a publication preserves its readable contents."""

import pytest
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.codex import CodexService, allow_codex
from tests.support.presence import presence
from tests.support.processes import wait_cards
from tests.support.synthetic_source import SyntheticSource


def test_viewed_publication_remains_readable(tmp_path):
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test-token'),
        headers={'Authorization': 'Bearer test-token'},
    ) as client:
        client.patch('/api/v3/settings/oko/global', json={})
        presence(client, 'a')
        card = wait_cards(client, 3)[0]
        url = '/api/v3/publication/' + card['id']
        before = client.get(url)
        assert before.status_code == 200
        assert client.post('/api/v3/cards/read', json={'ids': [card['id']]}).status_code == 204
        assert card['id'] not in [item['id'] for item in client.get('/api/v3/cards').json()['items']]
        after = client.get(url)
        assert after.status_code == 200
        assert after.json()['content'] == before.json()['content']
        assert after.json()['title'] == before.json()['title']
        shown = client.get('/api/v3/cards?show_read=true')
        assert shown.status_code == 200
        viewed = next(item for item in shown.json()['items'] if item['id'] == card['id'])
        assert viewed['viewed'] is True
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test-token'),
        headers={'Authorization': 'Bearer test-token'},
    ) as client:
        presence(client, 'b')
        shown = client.get('/api/v3/cards?show_read=true').json()['items']
        assert any(item['id'] == card['id'] and item['viewed'] for item in shown)
        assert client.get(url).status_code == 200
        assert client.post('/api/v3/cards/unread', json={'ids': [card['id']]}).status_code == 204
        assert card['id'] in [item['id'] for item in client.get('/api/v3/cards').json()['items']]


def test_unlinked_article_is_preserved_and_readable_when_linked_again(tmp_path):
    import httpx

    from tests.support.reader import wait_for
    from tests.support.telegram import configure_fast_web, settled
    from tests.support.telegram_web import page

    link, offline = ['First'], [False]

    def response(request):
        if request.url.host == 'api.telegra.ph':
            if request.url.path.endswith('/First') and offline[0]:
                return httpx.Response(503)
            text = 'Preserved first article' if request.url.path.endswith('/First') else 'Second article'
            return httpx.Response(
                200, json={'ok': True, 'result': {'title': link[0], 'content': [{'tag': 'p', 'children': [text]}]}}
            )
        return httpx.Response(200, text=page([(11, 'Post https://telegra.ph/' + link[0])]))

    app = create_app(tmp_path, token='test-token', api_only=True, rss_transport=httpx.MockTransport(response))
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        configure_fast_web(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
        client.post('/api/v3/telegram/connect', json={'source_locator': '@fixture', 'folder': 'Inbox'})
        item = settled(client, timeout=15)[0]['id']
        url = '/api/v3/publication/' + item
        wait_for(client, lambda: 'Preserved first article' in str(client.get(url).json()), timeout=15)
        link[0] = 'Second'
        assert client.post('/api/v3/materials/' + item + '/rebuild').status_code == 200
        wait_for(client, lambda: 'Second article' in str(client.get(url).json()), timeout=15)
        offline[0] = True
        link[0] = 'First'
        assert client.post('/api/v3/materials/' + item + '/rebuild').status_code == 200
        wait_for(client, lambda: 'Preserved first article' in str(client.get(url).json()), timeout=15)


def test_failed_collection_remains_visible_after_viewing(tmp_path):
    import httpx

    from tests.support.reader import wait_for
    from tests.support.rss import import_feed, rss

    def response(request):
        return httpx.Response(200, text=rss()) if request.url.path == '/feed' else httpx.Response(503)

    app = create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response))
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        feed = import_feed(client)
        presence(client, 'a')
        item = wait_for(client, lambda: next(iter(client.get('/api/v3/cards').json()['items']), None))['id']

        def problem():
            return next(
                (
                    value
                    for value in client.get('/api/v3/status/details').json()['problems']['current']
                    if any(ref.get('material_id') == item for ref in value['affected'])
                ),
                None,
            )

        wait_for(client, problem)
        assert client.post('/api/v3/cards/read', json={'ids': [item]}).status_code == 204
        assert problem() is not None
        assert client.delete('/api/v3/feeds/' + feed['id']).status_code == 200
        assert problem() is None
        restored = import_feed(client)
        assert restored['id'] == feed['id']
        assert wait_for(client, problem)


def test_viewing_does_not_cancel_running_or_queued_fetch(tmp_path):
    import asyncio
    from threading import Event

    from tests.support.reader import wait_for
    from tests.support.synthetic_source import SyntheticAdapter

    started, release = Event(), Event()
    active_url = []

    class DelayedAdapter(SyntheticAdapter):
        async def fetch(self, publication):
            active_url.append(publication.url)
            started.set()
            await asyncio.to_thread(release.wait, 30)
            return await super().fetch(publication)

    class DelayedSource(SyntheticSource):
        def publication_adapter(self):
            return DelayedAdapter()

    with TestClient(
        create_app(tmp_path, source=DelayedSource(), token='test-token'), headers={'Authorization': 'Bearer test-token'}
    ) as client:
        try:
            presence(client, 'a')
            assert started.wait(5)
            cards = wait_for(
                client, lambda: rows if len(rows := client.get('/api/v3/cards').json()['items']) >= 2 else None
            )
            active = next(card for card in cards if card['source_url'] == active_url[0])
            queued = next(card for card in cards if card['source_url'] != active_url[0])
            for card in (active, queued):
                assert client.post('/api/v3/cards/read', json={'ids': [card['id']]}).status_code == 204
            release.set()
            for card in (active, queued):
                url = '/api/v3/publication/' + card['id']
                wait_for(client, lambda: bool(client.get(url).json()['content'].get('blocks')))
                assert client.get(url).json()['content']['blocks']
        finally:
            release.set()


def test_readding_deleted_feed_restores_saved_publication(tmp_path):
    import httpx

    from tests.support.reader import wait_for
    from tests.support.rss import import_feed, rss
    from tests.support.rss import wait_cards as wait_rss_cards
    from tests.support.subscriptions import add_source

    def response(request):
        return httpx.Response(200, text=rss() if request.url.path == '/feed' else '<article>Saved text</article>')

    app = create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response))
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        feed = import_feed(client)
        presence(client, 'a')
        card = wait_rss_cards(client)[0]
        assert client.post('/api/v3/cards/read', json={'ids': [card['id']]}).status_code == 204
        assert client.delete('/api/v3/feeds/' + feed['id']).status_code == 200
        assert feed['id'] not in [item['id'] for item in client.get('/api/v3/subscriptions').json()['feeds']]
        assert feed['id'] not in [item['feed_id'] for item in client.get('/api/v3/status/details').json()['sources']]
        assert client.get('/api/v3/settings/feed/' + feed['id']).status_code == 404
        assert client.patch('/api/v3/settings/feed/' + feed['id'], json={'theses': True}).status_code == 404
        assert client.patch('/api/v3/feeds/' + feed['id'], json={'title': 'Changed'}).status_code == 404
        assert client.get('/api/v3/publication/' + card['id']).status_code == 404
        for action in ('viewed', 'retry', 'filter/retry', 'theses/retry', 'regenerate'):
            assert client.post('/api/v3/materials/' + card['id'] + '/' + action).status_code == 404
        assert client.delete('/api/v3/folders/' + feed['folder_id']).status_code == 200
        restored = add_source(client, 'https://source.test/feed', 'Источник', 'Другая папка')
        assert restored['id'] == feed['id']
        assert client.get('/api/v3/publication/' + card['id']).status_code == 200
        wait_for(
            client,
            lambda: any(
                item['id'] == card['id'] and not item['viewed'] for item in client.get('/api/v3/cards').json()['items']
            ),
        )


def test_deleting_feed_during_discovery_keeps_late_publications(tmp_path):
    import asyncio
    from threading import Event

    import httpx

    from tests.support.reader import wait_for
    from tests.support.rss import rss
    from tests.support.subscriptions import add_source

    started, release = Event(), Event()
    block = [False]

    async def response(request):
        if request.url.path == '/feed':
            if block[0]:
                block[0] = False
                started.set()
                await asyncio.to_thread(release.wait, 30)
            return httpx.Response(200, text=rss())
        return httpx.Response(200, text='<article>Late saved article</article>')

    app = create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response))
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        try:
            presence(client, 'a')
            checked = client.post('/api/v3/feeds/verify', json={'url': 'https://source.test/feed'}).json()
            block[0] = True
            added = client.post(
                '/api/v3/feeds',
                json={
                    'url': checked['candidate']['url'],
                    'verification': checked['verification'],
                    'title': 'Source',
                    'folder': 'Folder',
                    'initial_history': {'mode': 'count', 'count': '1'},
                },
            )
            assert added.status_code == 200, added.text
            identity = added.json()['id']
            assert started.wait(5)
            assert client.delete('/api/v3/feeds/' + identity).status_code == 200
            hidden_status = client.get('/api/v3/status/details').json()
            assert all(work.get('feed_id') != identity for work in hidden_status['work'])
            restored = add_source(client, 'https://source.test/feed', 'Source', 'Folder', count=1)
            assert restored['id'] == identity
            release.set()
            card = wait_for(client, lambda: next(iter(client.get('/api/v3/cards').json()['items']), None))
            value = wait_for(
                client,
                lambda: (
                    data
                    if 'Late saved article' in str((data := client.get('/api/v3/publication/' + card['id']).json()))
                    else None
                ),
            )
            assert 'Late saved article' in str(value)
            wait_for(
                client,
                lambda: next(
                    (
                        feed
                        for feed in client.get('/api/v3/subscriptions').json()['feeds']
                        if feed['id'] == identity and feed['history']['state'] == 'complete'
                    ),
                    None,
                ),
            )
        finally:
            release.set()


@pytest.mark.parametrize('restore', [False, True])
def test_deleted_feed_keeps_retry_after_and_resumes_started_discovery(tmp_path, restore):
    import time
    from datetime import datetime

    import httpx

    from tests.support.reader import Clock, wait_for
    from tests.support.rss import rss

    clock = Clock()
    clock.now = time.time()
    calls, limited_calls, limited = [], [], [False]

    def response(request):
        if request.url.path == '/feed':
            calls.append(clock.now)
            if limited[0]:
                limited_calls.append(clock.now)
            return (
                httpx.Response(429, headers={'Retry-After': '120'}) if limited[0] else httpx.Response(200, text=rss())
            )
        return httpx.Response(200, text='<article>Article</article>')

    app = create_app(
        tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response), **clock.options()
    )
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        presence(client, 'a')
        verified = client.post('/api/v3/feeds/verify', json={'url': 'https://source.test/feed'}).json()
        body = {
            'url': verified['candidate']['url'],
            'verification': verified['verification'],
            'title': 'Source',
            'folder': 'Folder',
            'initial_history': {'mode': 'count', 'count': '1'},
        }
        limited[0] = True
        feed = client.post('/api/v3/feeds', json=body).json()['id']
        waiting = wait_for(
            client,
            lambda: next(
                (
                    work
                    for work in client.get('/api/v3/status/details').json()['work']
                    if limited_calls and work['phase'] == 'waiting' and work['retry_at']
                ),
                None,
            ),
        )
        deadline = datetime.fromisoformat(waiting['retry_at'].replace('Z', '+00:00')).timestamp()
        assert deadline >= clock.now + 120
        before = len(calls)
        assert client.delete('/api/v3/feeds/' + feed).status_code == 200
        if restore:
            result = client.post('/api/v3/feeds', json=body)
            assert result.status_code == 200 and result.json()['id'] == feed
        clock.now = deadline - 1
        time.sleep(0.15)
        assert len(calls) == before
        clock.now = deadline + 1
        wait_for(client, lambda: len(calls) > before)


def test_started_theses_are_saved_after_viewing(tmp_path):
    import asyncio
    import json
    from threading import Event

    from tests.support.codex import CodexService, configure_codex
    from tests.support.reader import wait_for

    started, release = Event(), Event()
    items = []

    class HeldCodex(CodexService):
        async def complete(self, prompt, schema, directory, choice):
            source = json.loads(prompt.split('\n', 1)[1])['sources'][0]
            items.append(source['id'])
            started.set()
            await asyncio.to_thread(release.wait, 30)
            return json.dumps(
                {'points': [{'text': 'Synthetic result', 'sources': [{'id': source['id'], 'url': source['url']}]}]}
            )

    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test-token', codex_client=HeldCodex()),
        headers={'Authorization': 'Bearer test-token'},
    ) as client:
        try:
            presence(client, 'a')
            wait_cards(client, 3)
            configure_codex(client)
            assert client.patch('/api/v3/feeds/fixture', json={'public_ai': True}).status_code == 200
            assert client.patch('/api/v3/settings/oko/global', json={'theses': True}).status_code == 200
            assert started.wait(5)
            item = items[0]
            assert client.post('/api/v3/cards/read', json={'ids': [item]}).status_code == 204
            release.set()
            result = wait_for(
                client, lambda: client.get('/api/v3/publication/' + item).json()['summarized_content'].get('points')
            )
            assert result[0]['text'] == 'Synthetic result'
        finally:
            release.set()


def test_viewed_hidden_publication_keeps_stale_filter_until_refiltered(tmp_path):
    import asyncio
    from threading import Event

    import httpx

    from tests.support.filters import filter_model
    from tests.support.reader import wait_for
    from tests.support.rss import import_feed, rss
    from tests.support.rss import wait_cards as wait_rss_cards

    excerpt = ['Реклама: original']
    calls = []
    holding, started, release = [False], Event(), Event()

    def response(request):
        return httpx.Response(
            200,
            text=rss().replace('Анонс статьи', excerpt[0])
            if request.url.path == '/feed'
            else '<article>Body text</article>',
        )

    model = filter_model(calls)

    async def model_response(request):
        if holding[0]:
            started.set()
            await asyncio.to_thread(release.wait, 30)
        return model.handler(request)

    app = create_app(
        tmp_path,
        token='test-token',
        rss_enabled=True,
        rss_transport=httpx.MockTransport(response),
        codex_client=CodexService(model_response),
    )
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        feed = import_feed(client)
        presence(client, 'a')
        item = wait_rss_cards(client)[0]['id']
        allow_codex(client, feed['id'])
        assert (
            client.patch(
                '/api/v3/settings/oko/global',
                json={'filter_enabled': True, 'prompt_filters': 'Filter advertisements'},
            ).status_code
            == 200
        )
        url = '/api/v3/publication/' + item
        wait_for(client, lambda: value if (value := client.get(url).json())['filtered_content'].get('hidden') else None)
        assert client.post('/api/v3/cards/read', json={'ids': [item]}).status_code == 204
        assert (
            client.patch('/api/v3/settings/oko/global', json={'prompt_filters': 'New filter instruction'}).status_code
            == 200
        )
        changed = client.get(url).json()
        assert changed['filtered_content']['hidden'] is True
        assert changed['processing_metadata']['filter']['stale'] is True
        assert client.get('/api/v3/cards?show_read=true').json()['items'] == []
        assert [card['id'] for card in client.get('/api/v3/cards?show_read=true&show_hidden=true').json()['items']] == [
            item
        ]
        holding[0] = True
        try:
            assert client.post('/api/v3/cards/unread', json={'ids': [item]}).status_code == 204
            assert started.wait(5)
            assert client.get(url).json()['filtered_content']['hidden'] is True
            assert client.get('/api/v3/cards').json()['items'] == []
        finally:
            release.set()
        refiltered = wait_for(
            client,
            lambda: (
                value
                if (value := client.get(url).json())['filtered_content'].get('hidden') is True
                and not value['processing_metadata']['filter']['stale']
                else None
            ),
        )
        assert refiltered['filtered_content']['hidden'] is True
