import asyncio
import threading

import httpx
import pytest

from oko.reader.media_response import OpenMediaResponse
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.publication_pipeline import publication_root
from tests.support.publications import body_text
from tests.support.reader import wait_for
from tests.support.telegram import configure_fast_web, settled
from tests.support.telegram_web import page
from tests.support.v3 import TestClient

HEADERS = {'Authorization': 'Bearer test'}


@pytest.mark.parametrize('bulk', [False, True], ids=['material', 'cards'])
def test_viewed_media_job_saves_its_late_file(tmp_path, bulk):
    root = publication_root(tmp_path)
    started, release = threading.Event(), threading.Event()

    async def response(request):
        if request.url.host == 'cdn.example':
            started.set()
            while not release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass
            return httpx.Response(200, content=b'late-private-photo', headers={'content-type': 'image/jpeg'})
        photo = '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/late.jpg\')"></a>'
        return httpx.Response(200, text=page([(11, 'Saved text' + photo)]))

    with TestClient(
        create_app(root, token='test', api_only=True, rss_transport=httpx.MockTransport(response)), headers=HEADERS
    ) as client:
        try:
            configure_fast_web(client)
            assert (
                client.post(
                    '/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox')
                ).status_code
                == 200
            )
            assert started.wait(3)
            cards = read_all_cards(client, '/api/v3/cards')
            assert len(cards) == 1
            item = cards[0]['id']
            assert client.get('/api/v3/status/details').status_code == 200
            if bulk:
                assert client.post('/api/v3/cards/read', json={'ids': [item]}).status_code == 204
            else:
                assert client.post('/api/v3/materials/' + item + '/viewed').status_code == 200
            release.set()
            wait_for(client, lambda: client.get('/api/v3/status/details').json()['work'] == [{'phase': 'idle'}])
            retained = client.get('/api/v3/publication/' + item).json()
            media = next(m['url'] for m in retained['media'] if m['url'])
            assert client.get(media).content == b'late-private-photo'
        finally:
            release.set()


@pytest.mark.parametrize(
    'point,committed', [('after_media_move', False), ('before_media_commit', False), ('after_media_commit', True)]
)
def test_process_death_at_media_acceptance_never_exposes_uncommitted_bytes(tmp_path, point, committed):
    from tests.support.processes import cleanup, connect, launch
    from tests.support.storage import database

    root = publication_root(tmp_path)
    started = threading.Event()

    async def held(request):
        if request.url.host == 'cdn.example':
            started.set()
            await asyncio.Event().wait()
        photo = '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/photo.jpg\')"></a>'
        return httpx.Response(200, text=page([(11, 'Process text' + photo)]))

    with TestClient(
        create_app(root, token='test', api_only=True, rss_transport=httpx.MockTransport(held)), headers=HEADERS
    ) as client:
        configure_fast_web(client)
        client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
        assert started.wait(3)
        item = read_all_cards(client, '/api/v3/cards')[0]['id']
    with database(root) as db:
        media_id = db.execute('SELECT id FROM media_files WHERE publication_id = %s', (item,)).fetchone()[0]
    url = '/api/v3/materials/' + item + '/media/' + media_id
    process = launch(root, point, api_only=True, web_media=True)
    try:
        try:
            with connect(root, process) as client:
                try:
                    client.post('/api/v3/materials/' + item + '/retry')
                except httpx.TransportError:
                    pass
        except AssertionError:
            # Current pending media can resume and reach the fault before readiness.
            assert process.wait(timeout=5) == 79
        assert process.wait(timeout=5) == 79
    finally:
        cleanup(process)
    if committed:
        with database(root) as db:
            attempt = db.execute(
                "SELECT collection_attempt FROM jobs WHERE kind='download_media' AND item=%s", (media_id,)
            ).fetchone()
            assert attempt is None

    def available(request):
        if request.url.host == 'cdn.example':
            return httpx.Response(200, content=b'process-media', headers={'content-type': 'image/jpeg'})
        photo = '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/photo.jpg\')"></a>'
        return httpx.Response(200, text=page([(11, 'Process text' + photo)]))

    with TestClient(
        create_app(root, token='test', api_only=True, rss_transport=httpx.MockTransport(available)), headers=HEADERS
    ) as client:
        assert client.get(url).status_code == (200 if committed else 404)
        if not committed:
            client.post('/api/v3/materials/' + item + '/retry')
        ready = wait_for(
            client,
            lambda: (
                m
                if (m := client.get('/api/v3/publication/' + item).json())
                and any(media['url'] is not None for media in m['media'])
                else None
            ),
        )
        assert (
            client.get([media for media in ready['media'] if media['url'] is not None][0]['url']).content
            == b'process-media'
        )


def test_cleanup_preserves_active_rebuild_staging(tmp_path, postgres_url):
    from tests.support.storage import Store

    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        staging = tmp_path / 'staging' / 'publication' / 'rebuild-1-1'
        staging.mkdir(parents=True)
        (staging / 'partial').write_bytes(b'partial')
        store.media.active_paths.add(staging)
        store.media.cleanup()
        assert (staging / 'partial').exists()
        store.media.active_paths.remove(staging)
        store.media.cleanup()
        assert not staging.exists()
    finally:
        store.db.close()


@pytest.mark.parametrize('fail_send', [False, True])
def test_open_media_survives_unlink_and_closes_on_send_failure(tmp_path, fail_send):
    path = tmp_path / 'media.bin'
    content = b'media' * 30000
    path.write_bytes(content)
    file = path.open('rb')
    response = OpenMediaResponse(file, 'application/octet-stream')
    path.unlink()  # A viewed publication can disappear before ASGI sends its body.
    chunks = []

    async def receive():
        raise AssertionError('ASGI 2.4 does not need a disconnect monitor')

    async def send(message):
        if message['type'] == 'http.response.body':
            if fail_send:
                raise RuntimeError('synthetic send failure')
            chunks.append(message.get('body', b''))

    async def run():
        await response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, receive, send)

    if fail_send:
        with pytest.raises(RuntimeError, match='synthetic send failure'):
            asyncio.run(run())
    else:
        asyncio.run(run())
        assert b''.join(chunks) == content
    assert file.closed


def test_partial_text_is_readable_while_new_photo_download_is_held(tmp_path):
    root = publication_root(tmp_path)
    phase = [0]
    import time
    from tests.support.storage import database

    offset = [0.0]
    started, release = threading.Event(), threading.Event()

    async def response(request):
        if request.url.host == 'cdn.example':
            if phase[0]:
                started.set()
                while not release.is_set():
                    await asyncio.sleep(0.01)
            return httpx.Response(
                200, content=b'old-photo' if phase[0] == 0 else b'new-photo', headers={'content-type': 'image/jpeg'}
            )
        photo = (
            '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/image-'
            + str(phase[0])
            + '.jpg\')"></a>'
        )
        return httpx.Response(200, text=page([(11, ('Initial text' if phase[0] == 0 else 'Edited text') + photo)]))

    with TestClient(
        create_app(
            root,
            token='test',
            api_only=True,
            rss_transport=httpx.MockTransport(response),
            clock=lambda: time.monotonic() + offset[0],
            wall_clock=lambda: time.time() + offset[0],
        ),
        headers=HEADERS,
    ) as client:
        try:
            configure_fast_web(client)
            client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
            item = settled(client)[0]['id']
            old = client.get('/api/v3/publication/' + item).json()
            assert (
                client.get([media for media in old['media'] if media['url'] is not None][0]['url']).content
                == b'old-photo'
            )
            with database(root) as db:
                previous = db.execute(
                    "SELECT m.id,m.storage_key FROM media_files m WHERE m.publication_id=%s AND m.status='ready'",
                    (item,),
                ).fetchone()
                assert previous
                previous_media, previous_key = previous['id'], previous['storage_key']
            phase[0] = 1
            with database(root) as db:
                db.execute("UPDATE publications SET status='pending_collection' WHERE id=%s", (item,))
            client.post('/api/v3/materials/' + item + '/retry')
            assert started.wait(3)
            updated = wait_for(
                client,
                lambda: (
                    m if body_text(m := client.get('/api/v3/publication/' + item).json()) == 'Edited text' else None
                ),
            )
            assert any(media['status'] == 'pending_download' and media['url'] is None for media in updated['media'])
            assert [media for media in updated['media'] if media['url'] is not None] == []
            assert any(job['operation'] == 'download_media' and job['status'] == 'running' for job in updated['jobs'])
            release.set()
            complete = wait_for(
                client,
                lambda: (
                    m
                    if (m := client.get('/api/v3/publication/' + item).json())
                    and any(media['url'] is not None for media in m['media'])
                    else None
                ),
            )
            assert (
                client.get([media for media in complete['media'] if media['url'] is not None][0]['url']).content
                == b'new-photo'
            )
            assert all(media['status'] == 'ready' for media in complete['media'])
            assert [media for media in complete['media'] if media['url'] is not None][0]['url'] != [
                media for media in old['media'] if media['url'] is not None
            ][0]['url']
            assert (
                client.get([media for media in old['media'] if media['url'] is not None][0]['url']).status_code == 404
            )
            assert 'previous_versions' not in complete
            with database(root) as db:
                assert (
                    db.execute(
                        "SELECT id FROM jobs WHERE kind='download_media' AND item=%s", (previous_media,)
                    ).fetchone()
                    is None
                )
            assert (root / previous_key).exists()
            offset[0] += 3601

            wait_for(client, lambda: not (root / previous_key).exists())
            assert not (root / previous_key).exists()
        finally:
            release.set()
