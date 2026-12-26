from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.filters import FilterSource, filter_model, setup_filters
from tests.support.presence import presence
from tests.support.publications import filter_state
from tests.support.reader import HEADERS, wait_for
from tests.support.sources import LateSource
from tests.support.synthetic_source import SyntheticSource

FOLDER_HEADERS = {'Authorization': 'Bearer test-token'}


def test_new_arrivals_require_new_confirmation_and_old_retry_leaves_them(tmp_path):
    import httpx

    from tests.support.rss import import_feed, rss
    from tests.support.rss import wait_cards as rss_cards

    current = [rss()]

    def response(request):
        return httpx.Response(200, text=current[0] if request.url.path == '/feed' else '<article>Текст</article>')

    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response)),
        headers=FOLDER_HEADERS,
    ) as client:
        feed = import_feed(client)
        folder = feed['folder_id']
        presence(client, 'a')
        rss_cards(client, 1)
        preview = client.post(f'/api/v3/folders/{folder}/completion/preview').json()
        current[0] = rss(guid='two', url='https://source.test/two')
        client.post('/api/v3/collect')
        rss_cards(client, 2)
        changed = client.post(f'/api/v3/folders/{folder}/completion', json={'token': preview['token']})
        assert changed.status_code == 409
        assert changed.json()['details']['preview']['cards_count'] == 2
        assert len(read_all_cards(client, '/api/v3/cards')) == 2
        accepted = changed.json()['details']['preview']['token']
        assert client.post(f'/api/v3/folders/{folder}/completion', json={'token': accepted}).status_code == 200
        current[0] = rss(guid='three', url='https://source.test/three')
        client.post('/api/v3/collect')
        remaining = rss_cards(client, 1)
        assert client.post(f'/api/v3/folders/{folder}/completion', json={'token': accepted}).status_code == 200
        assert read_all_cards(client, '/api/v3/cards')[0]['id'] == remaining[0]['id']


def test_other_folder_and_wrong_folder_confirmation_are_untouched(tmp_path):
    import httpx

    from tests.support.rss import import_feed, rss
    from tests.support.rss import wait_cards as rss_cards

    def response(request):
        return httpx.Response(200, text=rss() if request.url.path == '/feed' else '<article>Другой материал</article>')

    with TestClient(
        create_app(
            tmp_path,
            source=SyntheticSource(),
            token='test-token',
            rss_enabled=True,
            rss_transport=httpx.MockTransport(response),
        ),
        headers=FOLDER_HEADERS,
    ) as client:
        import_feed(client)
        other = next(
            f['folder_id'] for f in client.get('/api/v3/subscriptions').json()['feeds'] if f['id'] != 'fixture'
        )
        presence(client, 'a')
        rss_cards(client, 4)
        preview = client.post('/api/v3/folders/fixture/completion/preview').json()
        assert preview['cards_count'] == 3
        assert client.post(f'/api/v3/folders/{other}/completion', json={'token': preview['token']}).status_code == 409
        assert len(read_all_cards(client, '/api/v3/cards')) == 4
        assert client.post('/api/v3/folders/fixture/completion', json={'token': preview['token']}).status_code == 200
        assert len(read_all_cards(client, '/api/v3/cards')) == 1
        assert len(read_all_cards(client, '/api/v3/cards?folder=' + other)) == 1


def test_feed_completion_includes_hidden_and_preserves_subscription(tmp_path):
    with TestClient(
        create_app(tmp_path, source=FilterSource(), token='test', codex_client=filter_model([])), headers=HEADERS
    ) as client:
        setup_filters(client)
        wait_for(
            client,
            lambda: (
                len(rows := read_all_cards(client, '/api/v3/cards?show_hidden=true')) == 3
                and all(filter_state(client.get('/api/v3/publication/' + r['id']).json()) == 'ready' for r in rows)
            ),
        )
        assert len(read_all_cards(client, '/api/v3/cards')) == 2
        preview = client.post('/api/v3/feeds/fixture/completion/preview').json()
        assert preview['publications_count'] == 3
        response = client.post(
            '/api/v3/feeds/fixture/completion',
            json={'token': preview['token']},
        )
        assert response.status_code == 200, response.text
        assert read_all_cards(client, '/api/v3/cards?show_hidden=true') == []
        assert client.get('/api/v3/subscriptions').json()['feeds'][0]['id'] == 'fixture'
        assert not client.get('/api/v3/reading-composition').json()['feeds'][0]['has_unviewed']
        assert client.post('/api/v3/feeds/fixture/completion', json={'token': preview['token']}).status_code == 200


def test_loading_publications_count_towards_feed_completion(tmp_path):
    with TestClient(create_app(tmp_path, source=LateSource(), token='test'), headers=HEADERS) as client:
        presence(client, 'a')
        client.patch('/api/v3/settings/oko/global', json={'theses': False})
        # Collection is already active without a browser.
        wait_for(client, lambda: len(read_all_cards(client, '/api/v3/cards')) == 3)
        assert all(card['loading'] for card in read_all_cards(client, '/api/v3/cards'))
        assert client.get('/api/v3/reading-composition').json()['count'] == 3
        assert client.get('/api/v3/reading-composition').json()['feeds'][0]['has_unviewed'] is True
        rows = read_all_cards(client, '/api/v3/cards')
        assert any(r['loading'] for r in rows)
        token = client.post('/api/v3/feeds/fixture/completion/preview').json()['token']
        assert client.post('/api/v3/feeds/fixture/completion', json={'token': token}).status_code == 200
        assert read_all_cards(client, '/api/v3/cards') == []
        assert not list((tmp_path / 'content').glob('*/*'))
