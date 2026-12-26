import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from oko.domain.job import Job
from oko.execution import Execution
from oko.storage.transaction import transaction
from oko.workers.collection import CaptionAttempt, CaptionsDeferred
from tests.support.app import create_app
from tests.support.reader import HEADERS
from tests.support.storage import Store
from tests.support.youtube_action import youtube_action


def test_second_refusal_extends_the_same_youtube_pause(tmp_path, postgres_url):
    clock = [100.0]
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app, headers=HEADERS) as client:

        def block():
            store = app.state.host.require_store()
            youtube_action(store, 'blocked', clock[0], 900)
            app.state.host.execution.check_storage = None

        client.portal.call(block)
        first = client.get('/api/v3/status/details')
        assert first.status_code == 200
        found = [p for p in first.json()['problems']['current'] if p['code'] == 'youtube_rate_limited']
        assert len(found) == 1 and found[0]['retry_at']
        old = found[0]
        clock[0] = 500
        client.portal.call(block)
        extended = client.get('/api/v3/status/details', headers={'If-None-Match': first.headers['etag']})
        assert extended.status_code == 200
        new = next(p for p in extended.json()['problems']['current'] if p['code'] == 'youtube_rate_limited')
        assert new['id'] == old['id'] and new['retry_at'] != old['retry_at']
        # Second refusal doubles the minimum delay to half an hour.
        from datetime import datetime

        assert datetime.fromisoformat(new['retry_at']).timestamp() == clock[0] + 1800
        clock[0] = 1001
        assert (
            client.get('/api/v3/status/details', headers={'If-None-Match': extended.headers['etag']}).status_code == 304
        )
        clock[0] = 2301
        due = client.get('/api/v3/status/details', headers={'If-None-Match': extended.headers['etag']})
        assert due.status_code == 200, due.text
        assert not [p for p in due.json()['problems']['current'] if p['code'] == 'youtube_rate_limited']
        after = client.get('/api/v3/status/details', headers={'If-None-Match': due.headers['etag']})
        assert after.status_code == 304, after.text
        reread = client.get('/api/v3/status/details')
        assert reread.headers['etag'] == due.headers['etag']
        assert reread.json()['problems'] == due.json()['problems']


def test_http_etag_stays_stable_when_admission_and_subtitle_materialize(tmp_path, postgres_url):
    clock = [100.0]
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app, headers=HEADERS) as client:

        def setup():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute(
                    "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('f','f','F','default','youtube','rss','connected',ARRAY[]::text[])"
                )
                store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('p','youtube','p')")
                store.db.execute("UPDATE publications SET feed_id='f' WHERE id='p'")
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','x','f','pending_download')"
                )
                job = store.db.execute(
                    "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1) RETURNING id"
                ).fetchone()[0]
                youtube_action(store, 'blocked', 100, 20)
                store.queue.defer_captions(Job(job, 'download_media', 'm', 1), 100, 10, 'waiting')
            app.state.host.execution.check_storage = None

        client.portal.call(setup)
        clock[0] = 1001
        before = client.get('/api/v3/status/details')
        assert before.status_code == 200
        after = client.get('/api/v3/status/details')
        assert after.status_code == 200
        assert before.json() == after.json()
        assert before.headers['etag'] == after.headers['etag']


def test_event_owned_subtitle_etag_changes_exactly_at_deadline(tmp_path, postgres_url):
    clock = [100.0]
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app, headers=HEADERS) as client:

        def setup():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('p','youtube','p')")
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','x','f','pending_download')"
                )
                job = store.db.execute(
                    "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1) RETURNING id"
                ).fetchone()[0]
                youtube_action(store, 'start', 100)
                store.queue.defer_captions(Job(job, 'download_media', 'm', 1), 100, 10, 'waiting')
            app.state.host.execution.check_storage = None

        client.portal.call(setup)
        before = client.get('/api/v3/status/details')
        assert before.status_code == 200
        clock[0] = 109
        assert (
            client.get('/api/v3/status/details', headers={'If-None-Match': before.headers['etag']}).status_code == 304
        )
        clock[0] = 111
        after = client.get('/api/v3/status/details', headers={'If-None-Match': before.headers['etag']})
        assert after.status_code == 200
        assert len(after.json()['problems']['current']) > len(before.json()['problems']['current'])
        assert client.get('/api/v3/status/details', headers={'If-None-Match': after.headers['etag']}).status_code == 304


def test_caption_next_at_boundary_invalidates_status_etag(tmp_path, postgres_url):
    clock = [100.0]
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app, headers=HEADERS) as client:

        def setup():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute(
                    "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('f','f','F','default','rss','rss','connected',ARRAY[]::text[])"
                )
                raw = json.dumps({'blocks': [{'type': 'text', 'role': 'body', 'text': 'partial'}], 'extra': {}})
                store.db.execute(
                    "INSERT INTO publications(id,platform,external_id,content,status) VALUES ('p','youtube','p',%s,'pending_collection')",
                    (raw,),
                )
                store.db.execute("UPDATE publications SET feed_id='f' WHERE id='p'")
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','x','f','pending_download')"
                )
                store.db.execute(
                    "INSERT INTO jobs(kind,item,status,reason_message,reason_code) VALUES ('download_media','m','pending','failed',NULL)"
                )
                store.db.execute('UPDATE youtube_access SET next_at=200,blocked_until=0 WHERE id=1')
            app.state.host.execution.check_storage = None

        client.portal.call(setup)
        before = client.get('/api/v3/status/details')
        assert before.status_code == 200
        clock[0] = 199.0
        assert (
            client.get('/api/v3/status/details', headers={'If-None-Match': before.headers['etag']}).status_code == 304
        )
        clock[0] = 201.0
        after = client.get('/api/v3/status/details', headers={'If-None-Match': before.headers['etag']})
        uncached = client.get('/api/v3/status/details')
        assert uncached.status_code == 200
        assert uncached.json()['problems']['current'] != before.json()['problems']['current']
        assert after.status_code == 200
        assert client.get('/api/v3/status/details', headers={'If-None-Match': after.headers['etag']}).status_code == 304


@pytest.mark.parametrize('next_at, blocked_until', [(float('nan'), 0), (0, float('nan'))], ids=['next', 'blocked'])
def test_nan_deadline_prevents_caption_download(tmp_path, postgres_url, monkeypatch, next_at, blocked_until):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url, wall_clock=lambda: 100, clock=lambda: 10)
    monkeypatch.setattr(store.media, 'owner', lambda _: 'p')
    calls = []

    class Client:
        async def fetch(self, video):
            calls.append(video)
            return 'synthetic'

    try:
        with transaction(store.db):
            store.db.execute("INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1)")
            jid = store.db.execute("SELECT id FROM jobs WHERE item='m' AND kind='download_media'").fetchone()[0]
            store.db.execute(
                'UPDATE youtube_access SET next_at=%s,blocked_until=%s WHERE id=1', (next_at, blocked_until)
            )

        async def run():
            execution = Execution()
            execution._store = store
            worker = SimpleNamespace(
                execution=execution,
                _live=lambda: True,
                _clock=lambda: 10,
                _wall_clock=lambda: 100,
                _captions_active=None,
                _youtube_captions=Client(),
            )
            with pytest.raises(CaptionsDeferred):
                await CaptionAttempt(worker, store.queue, Job(jid, 'download_media', 'm', 1)).fetch('video')

        asyncio.run(run())
        assert not calls
    finally:
        store.db.close()


@pytest.mark.parametrize('deadline', [None, float('inf'), 1e300])
def test_invalid_caption_deadline_defers_without_network_or_public_retry_time(tmp_path, postgres_url, deadline):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url, wall_clock=lambda: 100, clock=lambda: 10)
    try:
        with transaction(store.db):
            store.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('f','f','F','default','rss','rss','connected',ARRAY[]::text[])"
            )
            raw = json.dumps({'blocks': [], 'extra': {}})
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,content,status) VALUES ('p','youtube','p',%s,'pending_collection')",
                (raw,),
            )
            store.db.execute("UPDATE publications SET feed_id='f' WHERE id='p'")
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','x','file','pending_download')"
            )
            jid = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1) RETURNING id"
            ).fetchone()[0]
            store.db.execute('UPDATE youtube_access SET next_at=%s WHERE id=1', (deadline,))

        async def run():
            execution = Execution()
            execution._store = store
            worker = SimpleNamespace(
                execution=execution,
                _live=lambda: True,
                _clock=lambda: 10,
                _wall_clock=lambda: 100,
                _captions_active=None,
            )
            attempt = CaptionAttempt(worker, store.queue, Job(jid, 'download_media', 'm', 1))
            with pytest.raises(CaptionsDeferred):
                await attempt.fetch('synthetic-video')
            assert not attempt.attempted

        asyncio.run(run())
        row = store.db.execute('SELECT status,next FROM jobs WHERE id=%s', (jid,)).fetchone()
        assert row['status'] == 'pending' and row['next'] > 1e299
        assert store.db.execute('SELECT next_at FROM youtube_access WHERE id=1').fetchone()[0] == deadline
        assert store.facts.work_summary()[0].retry_at is None
    finally:
        store.db.close()


def test_http_status_after_null_next_deferral_has_no_infinite_timestamp(tmp_path, postgres_url):
    app = create_app(
        tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: 100, clock=lambda: 10
    )
    with TestClient(app, headers=HEADERS) as client:

        def setup():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute(
                    "INSERT INTO publications(id,platform,external_id,content) VALUES ('p','youtube','p','{}')"
                )
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','x','file','pending_download')"
                )
                jid = store.db.execute(
                    "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1) RETURNING id"
                ).fetchone()[0]
                store.db.execute('UPDATE youtube_access SET next_at=NULL WHERE id=1')
            return jid

        jid = client.portal.call(setup)

        async def defer():
            store = app.state.host.require_store()
            execution = Execution()
            execution._store = store
            worker = SimpleNamespace(
                execution=execution,
                _live=lambda: True,
                _clock=lambda: 10,
                _wall_clock=lambda: 100,
                _captions_active=None,
            )
            with pytest.raises(CaptionsDeferred):
                await CaptionAttempt(worker, store.queue, Job(jid, 'download_media', 'm', 1)).fetch('synthetic-video')

        client.portal.call(defer)
        response = client.get('/api/v3/status/details')
        assert response.status_code == 200, response.text
        assert response.json()['youtube']['admission'] == 'waiting' and response.json()['youtube']['retry_at'] is None
