import httpx
import pytest

from tests.support.app import create_app
from tests.support.codex import CodexService, allow_codex, configure_codex
from tests.support.publications import body_text, collected, reasons
from tests.support.telegram import configure_fast_web, settled
from tests.support.telegram_web import page
from tests.support.v3 import TestClient


def test_telegram_links_stay_external_and_local_media_follow_feed_access(tmp_path):
    requests = []
    photo = '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/photo.jpg?signature=first\')"></a>'

    async def response(request):
        requests.append((str(request.url), request.headers.get('authorization'), request.headers.get('cookie')))
        if request.url.host == 'cdn.example':
            return httpx.Response(200, content=b'fixture-photo', headers={'content-type': 'image/jpeg'})
        return httpx.Response(
            200,
            text=page([(11, 'Hello<br>World <a href="https://example.org/article?a=1&amp;b=2">article</a>' + photo)]),
        )

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(response)),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        connected = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        assert connected.status_code == 200, connected.text
        card = settled(client)[0]
        material = client.get('/api/v3/publication/' + card['id']).json()
        assert all(url.startswith(('https://t.me/', 'https://cdn.example/')) for url, _, _ in requests)
        assert body_text(material) == 'Hello\nWorld [article](https://example.org/article?a=1&b=2)'
        assert collected(material)
        assert len([media for media in material['media'] if media['url'] is not None]) == 1
        attachment = [media for media in material['media'] if media['url'] is not None][0]
        assert attachment['kind'] == 'image'
        assert client.get(attachment['url']).content == b'fixture-photo'
        assert any(url.startswith('https://cdn.example/') for url, _, _ in requests)
        assert all(auth is None and cookie is None for _, auth, cookie in requests)
        url = attachment['url']
        assert client.post('/api/v3/cards/read', json={'ids': [card['id']]}).status_code == 204
        assert client.get(url).content == b'fixture-photo'
        assert client.delete('/api/v3/feeds/' + connected.json()['feed_id']).status_code == 200
        assert client.get(url).status_code == 404
    assert not list((tmp_path / 'staging').rglob('incoming-*'))


def test_media_redirect_cannot_reach_a_local_service(tmp_path):
    calls = []

    async def response(request):
        calls.append(request.url.host)
        if request.url.host == 'cdn.example':
            return httpx.Response(302, headers={'location': 'http://127.0.0.1:80/private'})
        assert request.url.host == 't.me'
        return httpx.Response(
            200,
            text=page(
                [
                    (
                        11,
                        'Photo<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/start\')"></a>',
                    )
                ]
            ),
        )

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(response)),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        material = client.get('/api/v3/publication/' + settled(client)[0]['id']).json()
        assert not collected(material)
        assert any('Небезопасный адрес' in reason for reason in reasons(material))
        assert not [media for media in material['media'] if media['url'] is not None]
        assert '127.0.0.1' not in calls


def test_dns_private_answer_is_rejected_before_connecting(tmp_path, monkeypatch):
    import socket

    import httpcore

    from oko.collection.telegram.media import PublicTransport

    connections = []

    def resolve(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', port))]

    async def connect(*args, **kwargs):
        connections.append(args)
        raise AssertionError('must not open a private socket')

    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(httpcore.AnyIOBackend, 'connect_tcp', connect)

    class FixtureTransport(httpx.AsyncBaseTransport):
        def __init__(self):
            self.public = PublicTransport()

        async def handle_async_request(self, request):
            if request.url.host != 't.me':
                return await self.public.handle_async_request(request)
            return httpx.Response(
                200,
                text=page(
                    [
                        (
                            11,
                            'Photo<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://private.example/photo\')"></a>',
                        )
                    ]
                ),
            )

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=FixtureTransport()),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        material = client.get('/api/v3/publication/' + settled(client)[0]['id']).json()
        assert not collected(material) and any('Небезопасный адрес' in reason for reason in reasons(material))
        assert not connections


def test_malformed_web_record_does_not_discard_valid_neighbor_and_is_diagnosed(tmp_path):
    from tests.support.publication_pipeline import publication_root

    tmp_path = publication_root(tmp_path)
    html = page([(11, 'Valid text'), (12, 'Broken identity')]).replace('data-post="fixture/12"', 'data-post="broken"')
    with TestClient(
        create_app(
            tmp_path,
            token='test',
            api_only=True,
            rss_transport=httpx.MockTransport(lambda request: httpx.Response(200, text=html)),
        ),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        result = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        assert result.status_code == 200, result.text
        card = settled(client)[0]
        assert body_text(client.get('/api/v3/publication/' + card['id']).json()) == 'Valid text'
        state = client.get('/api/v3/status/details').json()
        assert any(history['history']['progress']['warnings'] for history in state['initial_histories'])


def test_web_parsing_does_not_hold_up_an_unrelated_async_callback(monkeypatch):
    import asyncio
    import threading

    from oko.collection.telegram import web

    async def check():
        loop = asyncio.get_running_loop()
        release, callbacks = threading.Event(), []
        original = web.parse_page

        def parsing(*args, **kwargs):
            loop.call_soon_threadsafe(callbacks.append, True)
            loop.call_soon_threadsafe(release.set)
            fallback = threading.Timer(2, release.set)
            fallback.start()
            try:
                assert release.wait(3)
                assert callbacks, 'Unrelated callback could not run while parsing was held'
                return original(*args, **kwargs)
            finally:
                fallback.cancel()
                fallback.join()

        monkeypatch.setattr(web, 'parse_page', parsing)
        result, _ = await web.load(
            'fixture', 0, httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Text')])))
        )
        assert len(result.posts) == 1

    asyncio.run(check())


def quote(publication):
    return next(block for block in publication['content']['blocks'] if block['type'] == 'quote')


@pytest.mark.parametrize('href', ['/fixture/10', '10', 'https://t.me/fixture/10'])
def test_reply_is_separate_from_own_text_and_survives_restart(tmp_path, href):
    reply = """<a class="tgme_widget_message_reply" href="/fixture/10">
<div class="tgme_widget_message_author"><span class="tgme_widget_message_author_name">Reply author</span></div>
<div class="tgme_widget_message_text js-message_reply_text">Quoted<br> context <img alt="🙂"> …</div></a>"""

    async def response(request):
        return httpx.Response(
            200,
            text=page(
                [
                    (
                        11,
                        reply.replace('href="/fixture/10"', 'href="' + href + '"')
                        + 'Own first line<br><br>Own paragraph',
                    )
                ]
            ),
        )

    options = dict(token='test', api_only=True, rss_transport=httpx.MockTransport(response))
    headers = {'Authorization': 'Bearer test'}
    with TestClient(create_app(tmp_path, **options), headers=headers) as client:
        configure_fast_web(client)
        assert (
            client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox')).status_code
            == 200
        )
        card = settled(client)[0]
        assert card['title'] == 'Own first line'
        material = client.get('/api/v3/publication/' + card['id']).json()
        assert (
            '\n\n'.join(b['text'] for b in material['content']['blocks'] if b['type'] == 'text' and b['role'] == 'body')
            == 'Own first line\n\nOwn paragraph'
        )
        assert quote(material) == dict(
            type='quote', author='Reply author', text='Quoted context 🙂 …', source_url='https://t.me/fixture/10'
        )
        frame = client.get('/api/v3/publication/' + card['id']).json()
        entity = frame
        assert quote(entity) == quote(material)
        assert entity['title'] == card['title']
        assert material['status'] == 'ready'
    import json

    from tests.support.storage import database

    with database(tmp_path) as db:
        row = db.execute('SELECT content FROM publications WHERE id=%s', (card['id'],)).fetchone()
        content = row[0]
        assert '_reader' not in content['extra']
        content['extra']['_reader'] = {'reply_preview': dict(quote(material), text='Legacy displayed context')}
        db.execute('UPDATE publications SET content=%s WHERE id=%s', (json.dumps(content), card['id']))
    with TestClient(create_app(tmp_path, **options), headers=headers) as client:
        configure_fast_web(client)
        saved = client.get('/api/v3/publication/' + card['id']).json()
        assert quote(saved) == quote(material)
    with database(tmp_path) as db:
        content = db.execute('SELECT content FROM publications WHERE id=%s', (card['id'],)).fetchone()[0]
        assert 'manifest' not in content['extra']['telegram']
        assert content['extra']['_reader']['reply_preview']['text'] == 'Legacy displayed context'


def test_both_ai_operations_receive_reply_and_reply_changes_invalidate_results(tmp_path):
    from tests.support.presence import presence
    from tests.support.reader import wait_for

    calls = []
    phase = ['CONTEXT_ONE']

    def model(request):
        task = request
        calls.append(task)
        source = task['sources'][0]
        if task['operation'] == 'filter':
            result = dict(
                hidden=source.get('reply_preview', {}).get('text') == 'HIDE_CONTEXT',
                reason='Context evaluated',
                removed=[],
            )
        else:
            result = dict(points=[dict(text='Summary ' + phase[0], sources=[dict(id=source['id'], url=source['url'])])])
        return result

    async def response(request):
        reply = (
            '<a class="tgme_widget_message_reply" href="https://t.me/fixture/10"><span class="tgme_widget_message_author_name">Other author</span><div class="js-message_reply_text">'
            + phase[0]
            + '</div></a>'
        )
        return httpx.Response(200, text=page([(11, reply + 'Own text marker')]))

    with TestClient(
        create_app(
            tmp_path,
            token='test',
            api_only=True,
            rss_transport=httpx.MockTransport(response),
            codex_client=CodexService(model),
        ),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        configure_codex(client)
        client.patch(
            '/api/v3/settings/oko/global',
            json=dict(theses=True, prompt_filters='Evaluate everything'),
        )
        presence(client, 'reader')
        connected = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        allow_codex(client, connected.json()['feed_id'])
        card = settled(client)[0]
        url = '/api/v3/materials/' + card['id']
        first = wait_for(
            client,
            lambda: (
                m
                if (m := client.get(url.replace('/api/v3/materials/', '/api/v3/publication/')).json())[
                    'summarized_content'
                ].get('points')
                else None
            ),
        )
        assert {c['operation'] for c in calls} == {'filter', 'theses'}
        assert all(
            c['sources'][0]['reply_preview']['text'] == 'CONTEXT_ONE' and 'Own text marker' in c['sources'][0]['text']
            for c in calls
        )
        assert all(
            c['sources'][0]['reply_preview']['author'] == 'Other author'
            and c['sources'][0]['reply_preview']['source_url'] == 'https://t.me/fixture/10'
            for c in calls
        )
        count = len(calls)
        phase[0] = 'CONTEXT_TWO'
        assert client.post(url + '/retry').status_code == 200
        second = client.get(url.replace('/api/v3/materials/', '/api/v3/publication/')).json()
        assert quote(second) == quote(first)
        assert second['summarized_content'] == first['summarized_content']
        assert second['content'] == first['content']
        assert len(calls) == count
        assert 'previous_versions' not in second
