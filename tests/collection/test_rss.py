import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_publications_for_cards
from tests.support.presence import presence
from tests.support.publications import body_text, collected
from tests.support.reader import wait_for
from tests.support.rss import import_feed, rss, wait_cards
from tests.support.subscriptions import configured_sources

HEADERS = {'Authorization': 'Bearer test-token'}
PNG = bytes.fromhex('89504e470d0a1a0a') + b'local-image'


def test_source_disabled_switch_cannot_continue_collecting(tmp_path: Path):
    def response(request):
        return httpx.Response(200, text=rss() if request.url.path == '/feed' else '<article>Текст</article>')

    configured_sources(tmp_path, [('https://source.test/feed', 'Источник', 'Новости')])
    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response)),
        headers=HEADERS,
    ) as client:
        # RSS collection can be disabled independently of immutable Telegram access.
        feed = client.get('/api/v3/subscriptions').json()['feeds'][0]
        client.patch('/api/v3/feeds/' + feed['id'], json={'transport': 'rss'})
        presence(client, 'test')
        wait_cards(client)
        client.patch('/api/v3/feeds/' + feed['id'], json={'transport': None})
        client.post('/api/v3/collect')
        assert client.get('/api/v3/status/details').json()['total_sources'] == 0


def test_rss_saved_jobs_recover_after_failed_file_commit(tmp_path: Path):
    failed = False
    offset = [0.0]

    def fault(point):
        nonlocal failed
        if point == 'after_file_move' and not failed:
            failed = True
            raise OSError('simulated interruption')

    def response(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        if request.url.path == '/article':
            return httpx.Response(200, text='<article>Текст<img src="/image.png"></article>')
        return httpx.Response(200, content=PNG, headers={'Content-Type': 'image/png'})

    kwargs = dict(
        token='test-token',
        rss_enabled=True,
        rss_transport=httpx.MockTransport(response),
        clock=lambda: time.monotonic() + offset[0],
        wall_clock=lambda: time.time() + offset[0],
    )
    with TestClient(create_app(tmp_path, fault=fault, **kwargs), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'retry_initial_seconds': 60, 'retry_max_seconds': 60})
        import_feed(client)
        presence(client, 'test')
        for _ in range(100):
            if failed:
                break
            time.sleep(0.02)
        assert failed
    offset[0] += 61
    with TestClient(create_app(tmp_path, **kwargs), headers=HEADERS) as client:
        presence(client, 'test')
        cards = wait_for(
            client,
            lambda: (
                cards
                if len(cards := read_publications_for_cards(client, '/api/v3/cards')) == 1 and collected(cards[0])
                else None
            ),
        )
        assert len(cards) == 1
        assert (
            client.get(
                [
                    media['url']
                    for media in [media for media in cards[0]['media'] if media['url'] is not None]
                    if media['kind'] == 'image'
                ][0]
            ).content
            == PNG
        )
        client.post('/api/v3/materials/' + cards[0]['id'] + '/viewed')
        assert not [path for path in (tmp_path / 'staging').rglob('*') if path.is_file()]


def test_url_identity_normalizes_default_port_and_fragment_without_guid(tmp_path: Path):
    first = rss(url='https://source.test:443/article#one').replace('<guid>one</guid>', '')
    second = rss(url='https://source.test/article#two').replace('<guid>one</guid>', '')
    feed_xml = first.replace('</channel>', second.split('<channel>')[1].split('</channel>')[0] + '</channel>')

    def response(request):
        return httpx.Response(200, text=feed_xml if request.url.path == '/feed' else '<article>Текст</article>')

    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response)),
        headers=HEADERS,
    ) as client:
        import_feed(client)
        presence(client, 'test')
        assert len(wait_cards(client)) == 1


def test_atom_xhtml_keeps_text_images_and_xml_base(tmp_path: Path):
    date = datetime.now(timezone.utc).isoformat()
    atom = f'<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://source.test/news/"><entry><id>xhtml</id><title>XHTML</title><updated>{date}</updated><link href="article"/><content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Полный анонс</p><img src="/image.png"/></div></content></entry></feed>'

    def response(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=atom)
        if request.url.path == '/image.png':
            return httpx.Response(200, content=PNG, headers={'Content-Type': 'image/png'})
        return httpx.Response(404)

    with TestClient(
        create_app(tmp_path, token='test-token', rss_enabled=True, rss_transport=httpx.MockTransport(response)),
        headers=HEADERS,
    ) as client:
        import_feed(client)
        presence(client, 'test')
        card = wait_cards(client)[0]
        assert card['source_url'] == 'https://source.test/news/article'
        material = client.get('/api/v3/publication/' + card['id']).json()
        assert not collected(material)
        assert (
            len(
                [
                    media
                    for media in [media for media in material['media'] if media['url'] is not None]
                    if media['kind'] == 'image'
                ]
            )
            == 1
        )
        assert body_text(client.get('/api/v3/publication/' + card['id']).json()) == 'Полный анонс'
