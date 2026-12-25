"""Revision lifecycle through the agreed reader API and external HTTP seam."""

from tests.support.publications import captions_state, body_text, subtitle_text, loading
from oko.collection.contracts import DiscoveryResult

from tests.support.presence import presence, close_presence
import time
import httpx
import pytest
from fastapi.testclient import TestClient
from tests.support.app import create_app
from tests.support.rss import rss, import_feed, wait_cards
from tests.support.reader import wait_for

HEADERS = {'Authorization': 'Bearer test-token'}
PNG = bytes.fromhex('89504e470d0a1a0a')


@pytest.mark.skip(reason='Ручная пересборка вместо автоматического обновления: задача #216')
def test_rss_edit_keeps_only_latest_media_and_explicit_replay_can_return_viewed(tmp_path):
    revision = [1]

    def reply(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        if request.url.path == '/article':
            return httpx.Response(200, text=f'<article><p>Версия {revision[0]}</p><img src="/image.png"></article>')
        return httpx.Response(200, content=PNG + str(revision[0]).encode(), headers={'Content-Type': 'image/png'})

    options = dict(token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(reply))
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'theses': False})
        import_feed(client)
        presence(client, 'test')
        item = wait_cards(client)[0]['id']
        revision[0] = 2
        client.post('/api/v3/collect')
        current = wait_for(
            client,
            lambda: (
                m
                if (m := client.get('/api/v3/publication/' + item).json()).get('text', '').endswith('Версия 2')
                and any(
                    a['kind'] == 'image' and client.get(a['url']).content == PNG + b'2'
                    for a in [media for media in m['media'] if media['url'] is not None]
                )
                else None
            ),
        )
        assert current['revision_id']
        assert 'previous_versions' not in current
        assert (
            client.get(
                next(
                    a['url']
                    for a in [media for media in current['media'] if media['url'] is not None]
                    if a['kind'] == 'image'
                )
            ).content
            == PNG + b'2'
        )
        client.post('/api/v3/collect')
        wait_for(client, lambda: client.get('/api/v3/status/details').json()['work'] == [{'phase': 'idle'}])
        assert 'previous_versions' not in client.get('/api/v3/publication/' + item).json()
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get('/api/v3/publication/' + item).json()['text'].endswith('Версия 2')
        presence(client, 'test')
        client.post('/api/v3/materials/' + item + '/viewed')
        assert (
            client.get(
                next(
                    a['url']
                    for a in [media for media in current['media'] if media['url'] is not None]
                    if a['kind'] == 'image'
                )
            ).status_code
            == 404
        )
        assert not (tmp_path / 'content' / item).exists()
        revision[0] = 3
        client.post('/api/v3/collect')
        time.sleep(0.15)
        # Repeated RSS windows may rediscover the removed record.


def test_confirmed_remote_deletion_keeps_local_copy_but_absence_is_not_deletion(tmp_path):
    removed = [False]

    def reply(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        if removed[0]:
            return httpx.Response(404)
        return httpx.Response(200, text='<article><p>Локальная копия</p></article>')

    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(reply)),
        headers=HEADERS,
    ) as client:
        import_feed(client)
        presence(client, 'test')
        item = wait_cards(client)[0]['id']
        removed[0] = True
        client.post('/api/v3/collect')
        wait_for(
            client, lambda: body_text(client.get('/api/v3/publication/' + item).json()).endswith('Локальная копия')
        )
        retained = client.get('/api/v3/publication/' + item).json()
        assert body_text(retained).endswith('Локальная копия')
        assert 'previous_versions' not in retained
        assert retained['status'] == 'ready'
        client.post('/api/v3/materials/' + item + '/viewed')
        assert 'Локальная копия' in body_text(client.get('/api/v3/publication/' + item).json())


@pytest.mark.skip(reason='Ручная пересборка вместо автоматического обновления: задача #216')
def test_interrupted_version_publish_keeps_old_until_fresh_retry(tmp_path):
    import asyncio
    import threading
    from tests.support.source import publication
    from tests.support.synthetic_material import material as Material

    class Editable:
        changes = None
        text = 'Первая версия'
        hold = False
        retry_started = threading.Event()
        release_retry = threading.Event()

        async def discover(self, cursor):
            return DiscoveryResult(tuple([publication('https://source.test/one', time.time())]), 'one')

        async def fetch(self, publication):
            if self.hold:
                self.retry_started.set()
                while not self.release_retry.is_set():
                    await asyncio.sleep(0.01)
            return Material('Новость', self.text)

    source = Editable()
    interrupted = [False]

    def fault(point):
        if interrupted[0] and point == 'after_file_move':
            raise OSError('interrupted')

    options = dict(source=source, token='test-token')
    with TestClient(create_app(tmp_path, fault=fault, **options), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'retry_initial_seconds': 60, 'retry_max_seconds': 60})
        client.patch('/api/v3/settings/oko/global', json={})
        presence(client, 'test')
        item = wait_cards(client)[0]['id']
        source.text = 'Вторая версия'
        interrupted[0] = True
        client.post('/api/v3/collect')
        wait_for(
            client,
            lambda: any(
                p['code'] == 'material_save_failed'
                for p in client.get('/api/v3/status/details').json()['problems']['current']
            ),
        )
        assert client.get('/api/v3/publication/' + item).json()['text'] == 'Первая версия'
        assert 'previous_versions' not in client.get('/api/v3/publication/' + item).json()
    source.hold = True
    source.text = 'Третья версия после восстановления'
    try:
        with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
            # Restart may immediately retry. Hold that fetch until recovery is checked.
            assert source.retry_started.wait(10), 'retry did not start after restart'
            assert client.get('/api/v3/publication/' + item).json()['text'] == 'Первая версия'
            source.release_retry.set()
            current = wait_for(
                client,
                lambda: (
                    m if (m := client.get('/api/v3/publication/' + item).json()).get('text') == source.text else None
                ),
            )
            assert 'previous_versions' not in current
            client.post('/api/v3/materials/' + item + '/viewed')
            assert not (tmp_path / 'content' / item).exists()
            assert not (tmp_path / 'staging' / item).exists()
    finally:
        source.release_retry.set()


@pytest.mark.skip(reason='Ручная пересборка вместо автоматического обновления: задача #216')
def test_late_ai_response_cannot_publish_theses_for_superseded_version(tmp_path):
    import asyncio
    import json
    import threading
    from tests.support.source import publication
    from tests.support.synthetic_material import material as Material
    from tests.support.models import model_transport

    class Editable:
        changes = None
        text = 'Старое утверждение'

        async def discover(self, cursor):
            return DiscoveryResult(tuple([publication('https://source.test/one', time.time())]), 'one')

        async def fetch(self, publication):
            return Material('Новость', self.text)

    class Held(httpx.AsyncBaseTransport):
        started = threading.Event()
        release = threading.Event()
        native = model_transport([])

        async def handle_async_request(self, request):
            if request.url.path != '/v1/chat/completions':
                return self.native.handler(request)
            task = json.loads(json.loads(request.content)['messages'][1]['content'])
            text = task['sources'][0]['text']
            if text == 'Старое утверждение':
                self.started.set()
                while not self.release.is_set():
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        pass
            ref = task['sources'][0]
            result = dict(points=[dict(text=text, sources=[dict(id=ref['id'], url=ref['url'])])])
            return httpx.Response(
                200,
                json={
                    'choices': [
                        {'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': json.dumps(result)}}
                    ]
                },
            )

    source, held = Editable(), Held()
    with TestClient(
        create_app(tmp_path, source=source, token='test-token', ai_transport=held), headers=HEADERS
    ) as client:
        client.patch('/api/v3/settings/oko/global', json={'processor': 'llamacpp', 'theses': True})
        client.put(
            '/api/v3/processors/llamacpp',
            json={'endpoint': 'http://localhost:9931', 'model': 'local:latest', 'local_execution': True},
        )
        presence(client, 'test')
        item = wait_cards(client)[0]['id']
        try:
            assert held.started.wait(2)
            source.text = 'Новое утверждение'
            client.post('/api/v3/collect')
            current = wait_for(
                client,
                lambda: (
                    m if (m := client.get('/api/v3/publication/' + item).json()).get('text') == source.text else None
                ),
            )
            assert current['theses']['result'] is None
        finally:
            held.release.set()
        theses = wait_for(client, lambda: client.get('/api/v3/publication/' + item).json()['theses']['result'])
        assert theses['points'] == ['Новое утверждение']


def test_youtube_title_edit_is_visible_but_leaving_atom_window_is_not_deletion(tmp_path):
    from tests.support.youtube import feed_xml, subscribe, PNG as PREVIEW
    from tests.support.app import NoCaptions

    title, present = ['О границах модели'], [True]
    clock = [time.time()]

    def reply(request):
        if request.url.path == '/feeds/videos.xml':
            xml = (
                feed_xml().replace('О границах модели', title[0])
                if present[0]
                else '<feed xmlns="http://www.w3.org/2005/Atom"/>'
            )
            return httpx.Response(200, text=xml)
        return httpx.Response(200, content=PREVIEW, headers={'Content-Type': 'image/png'})

    with TestClient(
        create_app(
            tmp_path,
            token='test-token',
            rss_enabled=True,
            rss_transport=httpx.MockTransport(reply),
            youtube_captions=NoCaptions(),
            clock=lambda: clock[0],
            wall_clock=lambda: clock[0],
            lease=60,
        ),
        headers=HEADERS,
    ) as client:
        client.patch('/api/v3/settings/oko/global', json={})
        subscribe(client)
        presence(client, 'test')
        item = wait_cards(client)[0]['id']
        title[0] = 'Новое название видео'
        clock[0] += 11  # Manual refresh now retries captions, respecting the source interval.
        client.post('/api/v3/collect')
        material = wait_for(
            client,
            lambda: m if (m := client.get('/api/v3/publication/' + item).json()).get('title') == title[0] else None,
        )
        present[0] = False
        client.post('/api/v3/collect')
        time.sleep(0.1)
        retained = client.get('/api/v3/publication/' + item).json()
        assert retained['title'] == 'Новое название видео' and 'source_deleted' not in retained
        assert 'available Atom window' in client.get('/api/v3/status/details').json()['sources'][0]['changes']


@pytest.mark.skip(reason='Ручная пересборка вместо автоматического обновления: задача #216')
def test_revision_waits_for_public_ai_permission_instead_of_reusing_old_theses(tmp_path):
    from tests.support.source import publication
    from tests.support.synthetic_material import material as Material
    from tests.support.models import model_transport

    class Editable:
        changes = None
        text = 'Первая версия'

        async def discover(self, cursor):
            return DiscoveryResult(tuple([publication('https://source.test/one', time.time())]), 'one')

        async def fetch(self, publication):
            return Material('Новость', self.text)

    source, calls = Editable(), []
    with TestClient(
        create_app(tmp_path, source=source, token='test-token', ai_transport=model_transport(calls)), headers=HEADERS
    ) as client:
        client.put(
            '/api/v3/processors/llamacpp',
            json={'endpoint': 'https://remote.test', 'model': 'local:latest', 'local_execution': False},
        )
        client.patch('/api/v3/settings/oko/global', json={'processor': 'llamacpp', 'theses': True})
        feed = 'fixture'
        client.patch('/api/v3/feeds/' + feed, json={'public_ai': True})
        presence(client, 'test')
        item = wait_cards(client)[0]['id']
        wait_for(client, lambda: client.get('/api/v3/publication/' + item).json()['theses']['result'])
        client.patch('/api/v3/feeds/' + feed, json={'public_ai': False})
        count = sum(r.url.path == '/v1/chat/completions' for r in calls)
        source.text = 'Правка с закрытым доступом AI'
        client.post('/api/v3/collect')
        material = wait_for(
            client,
            lambda: m if (m := client.get('/api/v3/publication/' + item).json()).get('text') == source.text else None,
        )
        assert material['theses']['result'] is None
        time.sleep(0.1)
        assert sum(r.url.path == '/v1/chat/completions' for r in calls) == count
        wait_for(
            client,
            lambda: any(
                w.get('reason') == 'public_ai_not_allowed' for w in client.get('/api/v3/status/details').json()['work']
            ),
        )
        wait_for(
            client,
            lambda: (
                'Запрещена публичная' in (client.get('/api/v3/publication/' + item).json()['theses']['error'] or '')
            ),
        )


def test_disabling_youtube_theses_keeps_existing_captions_without_refetch(tmp_path):
    from tests.support.youtube import feed_xml, subscribe, PNG as PREVIEW

    class Captions:
        calls = 0

        async def fetch(self, video):
            self.calls += 1
            return 'Уже сохранённые субтитры'

    captions = Captions()

    def reply(request):
        if request.url.path == '/feeds/videos.xml':
            return httpx.Response(200, text=feed_xml())
        return httpx.Response(200, content=PREVIEW, headers={'Content-Type': 'image/png'})

    with TestClient(
        create_app(
            tmp_path,
            token='test-token',
            rss_enabled=True,
            rss_transport=httpx.MockTransport(reply),
            youtube_captions=captions,
        ),
        headers=HEADERS,
    ) as client:
        client.patch('/api/v3/settings/oko/global', json={})
        feed = subscribe(client)
        client.patch('/api/v3/settings/feed/' + feed, json={'theses': True})
        presence(client, 'test')
        card = wait_cards(client)[0]
        item = card['id']
        original = client.get('/api/v3/publication/' + item).json()
        assert captions_state(original) == 'available'
        count = captions.calls
        client.patch('/api/v3/settings/feed/' + feed, json={'theses': False})
        client.post('/api/v3/collect')
        wait_for(
            client,
            lambda: (
                not loading(client.get('/api/v3/publication/' + item).json())
                and client.get('/api/v3/status/details').json()['ready_sources'] == 1
            ),
        )
        retained = client.get('/api/v3/publication/' + item).json()
        assert subtitle_text(client, retained) == 'Уже сохранённые субтитры'
        assert captions_state(retained) == 'available'
        assert retained['content'] == original['content'] and retained['media_ids'] == original['media_ids']
        assert 'changed' not in retained and 'previous_versions' not in retained
        assert captions.calls == count
