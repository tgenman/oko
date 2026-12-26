"""Revision lifecycle through the agreed reader API and external HTTP seam."""

import time

import httpx
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.presence import presence
from tests.support.publications import body_text, captions_state, loading, subtitle_text
from tests.support.reader import wait_for
from tests.support.rss import import_feed, rss, wait_cards

HEADERS = {'Authorization': 'Bearer test-token'}
PNG = bytes.fromhex('89504e470d0a1a0a')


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


def test_youtube_title_edit_is_visible_but_leaving_atom_window_is_not_deletion(tmp_path):
    from tests.support.app import NoCaptions
    from tests.support.youtube import PNG as PREVIEW
    from tests.support.youtube import feed_xml, subscribe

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


def test_disabling_youtube_theses_keeps_existing_captions_without_refetch(tmp_path):
    from tests.support.youtube import PNG as PREVIEW
    from tests.support.youtube import feed_xml, subscribe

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
