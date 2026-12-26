import httpx
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import configure_codex
from tests.support.models import summary_model
from tests.support.presence import presence
from tests.support.publications import captions_state, loading, subtitle_text, summary
from tests.support.reader import HEADERS, wait_for
from tests.support.rss import wait_cards
from tests.support.youtube import PNG, VIDEO, feed_xml, subscribe


def wait(client, predicate):
    def ready():
        cards = read_all_cards(client, '/api/v3/cards')
        if len(cards) == 1:
            material = client.get('/api/v3/publication/' + cards[0]['id']).json()
            if predicate(material):
                return material
        return None

    return wait_for(client, ready)


def transport():
    def reply(request):
        if request.url.path == '/feeds/videos.xml':
            return httpx.Response(200, text=feed_xml())
        assert request.url.host == 'i.ytimg.com'
        return httpx.Response(200, content=PNG, headers={'content-type': 'image/png'})

    return httpx.MockTransport(reply)


def test_changed_caption_text_requires_new_theses(tmp_path):
    class SavedCaptions:
        text = 'First saved transcript'

        async def fetch(self, video):
            assert video == VIDEO
            return self.text

    captions, calls = SavedCaptions(), []
    with TestClient(
        create_app(
            tmp_path,
            token='test',
            rss_enabled=True,
            rss_transport=transport(),
            youtube_captions=captions,
            codex_client=summary_model(calls),
        ),
        headers=HEADERS,
    ) as client:
        configure_codex(client)
        subscribe(client)
        presence(client, 'reader')
        original = wait(client, lambda m: summary(m) and not loading(m))
        old_hash = original['processing_metadata']['summary']['input_hash']
        captions.text = 'Changed saved transcript'
        response = client.post('/api/v3/materials/' + original['id'] + '/rebuild')
        assert response.status_code == 200, response.text
        updated = wait(
            client,
            lambda m: summary(m) and not loading(m) and m['processing_metadata']['summary']['input_hash'] != old_hash,
        )
        requests = [r for r in calls]
        assert [r['sources'][0]['text'] for r in requests] == ['First saved transcript', captions.text]
        assert requests[0]['sources'][0]['version'] != requests[1]['sources'][0]['version']
        assert subtitle_text(client, updated) == captions.text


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
            token='test',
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
