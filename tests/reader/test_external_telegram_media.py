"""External Telegram media are readable saved publications, not download errors."""

import httpx

from tests.support.app import create_app
from tests.support.telegram import configure_fast_web, settled
from tests.support.telegram_web import AUDIO
from tests.support.telegram_web import external_page as page
from tests.support.v3 import TestClient


def test_external_audio_is_saved_without_errors_and_is_typed_for_reader(tmp_path):
    def response(request):
        return httpx.Response(
            200, text=page([(11, 'Own text' + AUDIO)], before=int(request.url.params.get('before', '0')))
        )

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_transport=httpx.MockTransport(response)),
        headers={'Authorization': 'Bearer test'},
    ) as client:
        configure_fast_web(client)
        result = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        assert result.status_code == 200, result.text
        cards = settled(client)
        content = client.get('/api/v3/publication/' + cards[0]['id']).json()
        assert client.get('/api/v3/status/details').json()['problems']['count'] == 0
        media = next(block for block in content['content']['blocks'] if block['type'] == 'external_media')
        assert (
            media['kind'] == 'audio' and media['title'] == 'A recorded lesson' and media['author'] == 'Fixture author'
        )
        assert media['url'] == 'https://t.me/fixture/11' and media['reason'] == 'public_preview_unavailable'
        assert cards[0]['external_attachment_kinds'] == ['audio']


def test_external_document_metadata_text_and_restart(tmp_path):
    from tests.support.telegram_web import DOCUMENT

    requests = []

    def response(request):
        requests.append(str(request.url))
        return httpx.Response(
            200,
            text=page(
                [
                    (13, 'Own caption' + DOCUMENT),
                    (14, DOCUMENT.replace('Бесы.txt', '').replace('36.2 KB', '')),
                    (
                        15,
                        '<a class="tgme_widget_message_reply" href="https://t.me/fixture/1"><span class="tgme_widget_message_author_name">Author</span><div class="js-message_reply_text">Reply context</div></a>'
                        + DOCUMENT,
                    ),
                ],
                before=int(request.url.params.get('before', '0')),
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
        cards = settled(client, count=3)
        assert any(c['title'] == 'Бесы.txt' for c in cards)
        card = next(c for c in cards if c['title'] == 'Own caption')
        url = '/api/v3/materials/' + card['id']
        content = client.get(url.replace('/api/v3/materials/', '/api/v3/publication/')).json()
        from tests.support.publications import body_text

        assert body_text(content) == 'Own caption'
        assert card['external_attachment_kinds'] == ['document']
        media = next(block for block in content['content']['blocks'] if block['type'] == 'external_media')
        assert media['title'] == 'Бесы.txt' and media['size_label'] == '36.2 KB'
        assert media.get('author') is None and media['url'] == 'https://t.me/fixture/13'
        empty = next(c for c in cards if c['title'] == 'Файл доступен в Telegram')
        empty_content = client.get('/api/v3/publication/' + empty['id']).json()
        assert body_text(empty_content) == ''
        assert (
            next(block for block in empty_content['content']['blocks'] if block['type'] == 'external_media').get(
                'size_label'
            )
            is None
        )
        assert client.get('/api/v3/status/details').json()['problems']['count'] == 0
        assert all('/s/' in request for request in requests)
    with TestClient(create_app(tmp_path, **options), headers=headers) as client:
        configure_fast_web(client)
        assert (
            next(
                block
                for block in client.get(url.replace('/api/v3/materials/', '/api/v3/publication/')).json()['content'][
                    'blocks'
                ]
                if block['type'] == 'external_media'
            )
            == media
        )
        assert client.get('/api/v3/status/details').json()['problems']['count'] == 0
