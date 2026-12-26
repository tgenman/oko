import time

import httpx
import pytest
from fastapi.testclient import TestClient

from oko.collection.youtube.source import LocalCaptions
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import allow_codex
from tests.support.models import summary_model
from tests.support.presence import presence
from tests.support.publications import captions_state, reasons, subtitle_text
from tests.support.youtube import PNG, VIDEO, feed_xml, subscribe

HEADERS = {'Authorization': 'Bearer test'}


def transport(calls):
    def reply(request):
        calls.append(str(request.url))
        if request.url.path == '/feeds/videos.xml':
            return httpx.Response(200, text=feed_xml())
        if request.url.host == 'i.ytimg.com':
            return httpx.Response(200, content=PNG, headers={'content-type': 'image/png'})
        raise AssertionError('Video/audio must never be downloaded: ' + str(request.url))

    return httpx.MockTransport(reply)


def wait(client, predicate, *, keep_alive=False):
    for _ in range(200):
        if keep_alive:
            assert presence(client, 'reader').status_code == 200
        cards = read_all_cards(client, '/api/v3/cards')
        if len(cards) == 1:
            material = client.get('/api/v3/publication/' + cards[0]['id']).json()
            if predicate(material):
                return material
        time.sleep(0.02)
    raise AssertionError(client.get('/api/v3/status').json())


class Captions:
    def __init__(self):
        self.calls = []

    async def fetch(self, video):
        self.calls.append(video)
        return 'Модель принимает только текст. Источники сохраняются точно.'


def test_normal_feed_waits_for_mode_and_missing_captions_never_reach_ai(tmp_path):
    from oko.collection.contracts import SourceError

    class Missing(Captions):
        outcome = 'missing'

        async def fetch(self, video):
            self.calls.append(video)
            if self.outcome == 'error':
                raise SourceError('Ограничение частоты')
            return None if self.outcome == 'missing' else 'Проверенные субтитры.'

    captions, ai = Missing(), []
    wall, tick = [time.time()], [100.0]
    with TestClient(
        create_app(
            tmp_path,
            token='test',
            rss_enabled=True,
            rss_transport=transport([]),
            youtube_captions=captions,
            codex_client=summary_model(ai),
            wall_clock=lambda: wall[0],
            clock=lambda: tick[0],
            lease=600,
        ),
        headers=HEADERS,
    ) as client:
        # Connecting starts collection; disable unrelated processing beforehand.
        assert client.patch('/api/v3/settings/oko/global', json={'theses': False}).status_code == 200
        feed = subscribe(client)
        client.patch('/api/v3/settings/feed/' + feed, json={'theses': False})
        presence(client, 'reader')
        material = wait(client, lambda m: captions_state(m) == 'not_requested')
        assert not captions.calls and not ai
        assert captions_state(material) == 'not_requested'
        import psycopg

        from tests.support.storage import database_url

        with psycopg.connect(database_url(tmp_path)) as db:
            state = db.execute(
                "SELECT m.status,j.id FROM media_files m LEFT JOIN jobs j ON j.kind='download_media' AND j.item=m.id WHERE m.publication_id=%s AND m.resource_key='youtube:subtitles'",
                (material['id'],),
            ).fetchone()
        assert state == ('pending_download', None)
        client.patch('/api/v3/settings/feed/' + feed, json={'theses': True})
        allow_codex(client, feed)
        material = wait(
            client, lambda m: captions_state(m) == 'unavailable' and m['summarized_content'].get('points') is not None
        )
        assert (
            any('Субтитры недоступны' in reason for reason in reasons(material))
            and subtitle_text(client, material) == ''
        )
        assert material['summarized_content']['points'] == [] and not ai
        with psycopg.connect(database_url(tmp_path)) as db:
            reason = db.execute(
                "SELECT j.reason_code, j.reason_message FROM jobs j JOIN media_files m ON m.id=j.item WHERE j.kind='download_media' AND m.publication_id=%s AND m.resource_key='youtube:subtitles'",
                (material['id'],),
            ).fetchone()
        assert reason == ('subtitles_absent', 'Субтитры недоступны')
        source = next(s for s in client.get('/api/v3/collection-status').json()['sources'] if s['feed_id'] == feed)
        assert source['error_count'] == 0
        assert not any(
            op['state'] == 'error' for op in client.get('/api/v3/collection-status/' + feed).json()['operations']
        )
        with psycopg.connect(database_url(tmp_path), autocommit=True) as db:
            db.execute(
                "UPDATE jobs SET reason_message='Confirmed no captions' WHERE kind='download_media' AND item=(SELECT id FROM media_files WHERE publication_id=%s AND resource_key='youtube:subtitles')",
                (material['id'],),
            )
        assert 'Confirmed no captions' in reasons(client.get('/api/v3/publication/' + material['id']).json())
        with psycopg.connect(database_url(tmp_path), autocommit=True) as db:
            db.execute(
                "UPDATE jobs SET wait_scope='youtube:captions',retry_at=%s,next=%s WHERE kind='download_media' AND item=(SELECT id FROM media_files WHERE publication_id=%s AND resource_key='youtube:subtitles')",
                (wall[0] + 100, tick[0] + 100, material['id']),
            )
        captions.outcome = 'error'
        # Advance both admission clocks; never wait for real rate-limit time.
        client.post('/api/v3/materials/' + material['id'] + '/retry')
        with psycopg.connect(database_url(tmp_path)) as db:
            pending = db.execute(
                "SELECT m.status,j.status,p.content #>> '{extra,youtube,captions}' FROM media_files m JOIN jobs j ON j.item=m.id AND j.kind='download_media' JOIN publications p ON p.id=m.publication_id WHERE m.publication_id=%s AND m.resource_key='youtube:subtitles'",
                (material['id'],),
            ).fetchone()
        assert pending == ('pending_download', 'pending', None)
        assert captions_state(client.get('/api/v3/publication/' + material['id']).json()) == 'pending'
        with psycopg.connect(database_url(tmp_path), autocommit=True) as db:
            db.execute(
                "UPDATE jobs SET status='running' WHERE kind='download_media' AND item=(SELECT id FROM media_files WHERE publication_id=%s AND resource_key='youtube:subtitles')",
                (material['id'],),
            )
        assert captions_state(client.get('/api/v3/publication/' + material['id']).json()) == 'running'
        with psycopg.connect(database_url(tmp_path), autocommit=True) as db:
            db.execute(
                "UPDATE jobs SET status='failed',reason_code='network',reason_message='Network error' WHERE kind='download_media' AND item=(SELECT id FROM media_files WHERE publication_id=%s AND resource_key='youtube:subtitles')",
                (material['id'],),
            )
        assert captions_state(client.get('/api/v3/publication/' + material['id']).json()) == 'error'
        with psycopg.connect(database_url(tmp_path), autocommit=True) as db:
            db.execute(
                "UPDATE jobs SET status='pending',reason_code=NULL,reason_message=NULL WHERE kind='download_media' AND item=(SELECT id FROM media_files WHERE publication_id=%s AND resource_key='youtube:subtitles')",
                (material['id'],),
            )
        wall[0] += 110
        tick[0] += 110
        material = wait(
            client, lambda m: captions_state(m) == 'pending' and any('Ограничение' in reason for reason in reasons(m))
        )
        assert any('Ограничение' in reason for reason in reasons(material)) and not ai
        captions.outcome = 'ok'
        # Advance both admission clocks; never wait for real rate-limit time.
        wall[0] += 10
        tick[0] += 10
        client.post('/api/v3/materials/' + material['id'] + '/retry')
        wait(client, lambda m: captions_state(m) == 'available')
        tick[0] += 1
        material = wait(client, lambda m: m['summarized_content'].get('points'))
        assert subtitle_text(client, material) == 'Проверенные субтитры.'


@pytest.mark.parametrize(
    'reason, skipped',
    [
        ('This live event will begin in 7 days.', True),
        ('This video is not available in your country.', False),
    ],
)
def test_future_live_is_discarded_but_other_unplayable_errors_remain(tmp_path, monkeypatch, reason, skipped):
    import os

    package = tmp_path / 'sdk' / 'youtube_transcript_api'
    package.mkdir(parents=True)
    calls = tmp_path / 'caption-calls'
    (package / '_errors.py').write_text("""
class TranscriptsDisabled(Exception): pass
class NoTranscriptFound(Exception): pass
class VideoUnplayable(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)
""")
    (package / '__init__.py').write_text(f"""
from pathlib import Path
from ._errors import VideoUnplayable
class YouTubeTranscriptApi:
    def __init__(self, http_client): pass
    def list(self, video):
        with Path({str(calls)!r}).open('a') as log:
            log.write(video + '\\n')
        raise VideoUnplayable({reason!r})
""")
    monkeypatch.setenv('PYTHONPATH', str(package.parent) + os.pathsep + os.environ.get('PYTHONPATH', ''))
    data = tmp_path / 'data'
    kwargs = dict(token='test', rss_enabled=True, rss_transport=transport([]), youtube_captions=LocalCaptions())
    with TestClient(create_app(data, **kwargs), headers=HEADERS) as client:
        # Keep the real worker admitted throughout subscription setup. Default
        # theses requests captions; changing importance can cancel that attempt.
        presence(client, 'reader')
        subscribe(client)
        if not skipped:
            wait(client, lambda m: captions_state(m) == 'pending' and bool(reasons(m)), keep_alive=True)
            assert any(g['error_type'] == 'VideoUnplayable' for g in client.get('/api/v3/diagnostics').json()['groups'])
            return
        for _ in range(200):
            # A live browser renews its lease while an SDK worker is pending.
            assert presence(client, 'reader').status_code == 200
            if calls.exists() and read_all_cards(client, '/api/v3/cards') == []:
                break
            time.sleep(0.02)
        else:
            raise AssertionError('Future live card was not discarded')
        assert client.get('/api/v3/diagnostics').json()['groups'] == []
        assert calls.read_text().splitlines() == [VIDEO]


def test_description_uses_common_content_block():
    import asyncio

    from oko.collection.youtube.adapter import YouTubeAdapter
    from tests.support.youtube import CHANNEL, NoCaptions, feed_xml

    raw = feed_xml().replace('</media:group>', '<media:description>Description</media:description></media:group>')
    adapter = YouTubeAdapter(NoCaptions(), httpx.MockTransport(lambda _: httpx.Response(200, text=raw)))

    async def check():
        feed = await adapter.resolve_feed('https://www.youtube.com/feeds/videos.xml?channel_id=' + CHANNEL)
        page = await adapter.discover(feed.reference, feed.latest_cursor, 10)
        (value,) = page.publications
        descriptions = [
            block['text']
            for block in value.content['blocks']
            if block['type'] == 'text' and block['role'] == 'description'
        ]
        assert descriptions == ['Description']

    asyncio.run(check())


def test_power_off_cancels_captions_and_rejects_late_file(tmp_path):
    import asyncio
    from threading import Event
    from tests.support.storage import database

    started, cancelled, release, finished = (Event() for _ in range(4))

    class SlowCaptions:
        async def fetch(self, video):
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: finished.set())
            started.set()
            while not release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    cancelled.set()
            return 'Late captions'

    app = create_app(
        tmp_path, token='test', rss_enabled=True, rss_transport=transport([]), youtube_captions=SlowCaptions()
    )
    with TestClient(app, headers=HEADERS) as client:
        try:
            subscribe(client)
            assert started.wait(3)
            assert not cancelled.is_set()
            assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
            assert cancelled.wait(3)
        finally:
            release.set()
        assert finished.wait(3)
        with database(tmp_path) as db:
            row = db.execute(
                "SELECT status,storage_key FROM media_files WHERE resource_key='youtube:subtitles'"
            ).fetchone()
            assert row and row['status'] != 'ready' and row['storage_key'] is None
        assert not any(b'Late captions' in p.read_bytes() for p in (tmp_path / 'media').rglob('*') if p.is_file())
