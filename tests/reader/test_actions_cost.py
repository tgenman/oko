import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from oko.storage.transaction import transaction
from tests.support.reader import HEADERS
from tests.support.reading_cost import traced_app, tracing, wait_for_recovery
from tests.support.source import StructuredSource
from tests.support.storage import database
from tests.support.synthetic_source import SyntheticSource
from tests.support.worker_library import collection_worker, worker_library, workers


def test_settings_patch_commits_once_and_rejected_edit_preserves_the_value(tmp_path):
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        tracing(client, app)
        path = '/api/v3/settings/oko/global'
        old = client.get(path).json()['effective']['theses']['value']
        saved = client.patch(path, json={'theses': not old})
        assert saved.status_code == 200, saved.text
        commits = [q for q in app.state.last_sql if q.strip().upper() == 'COMMIT']
        assert len(commits) == 1, app.state.last_sql
        before = client.get('/api/v3/status/details').json()['problems']
        failure = client.patch('/api/v3/settings/oko/global', json={'theses': 'wrong'})
        assert failure.status_code == 422
        status = client.get('/api/v3/status/details')
        assert status.status_code == 200
        assert status.json()['problems']['current'] == before['current']
        assert not any(q.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for q in app.state.last_sql)
        assert client.get(path).json()['effective']['theses']['value'] is not old


def test_stop_checks_pending_subtitles_in_batches(tmp_path, postgres_url):
    import json

    from tests.support.storage import Store

    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with transaction(store.db):
            for number in range(40):
                item = 'p' + str(number)
                media = 'm' + str(number)
                content = {
                    'blocks': [
                        {
                            'type': 'media',
                            'role': 'subtitles',
                            'media_id': media,
                            'source_url': None,
                            'publication_url': None,
                        }
                    ],
                    'extra': {'youtube': {}},
                }
                store.db.execute(
                    "INSERT INTO publications(id,platform,external_id,content,media_ids) VALUES (%s,'youtube',%s,%s::jsonb,%s)",
                    (item, item, json.dumps(content), json.dumps([media])),
                )
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES (%s,%s,'youtube:subtitles','opaque','captions','pending_download')",
                    (media, item),
                )
                store.db.execute(
                    "INSERT INTO jobs(kind,item,status,payload) VALUES ('theses',%s,'pending','{\"input_revision\":\"stale\"}')",
                    (item,),
                )
        queries = []
        store.db._trace = queries.append
        with transaction(store.db):
            store.jobs.invalidate_processing()
        store.db._trace = None
        assert not any('SELECT publication_id FROM media_files WHERE id=' in query for query in queries)
    finally:
        store.db._trace = None
        store.db.close()


def test_scoped_stop_checks_only_affected_publications(tmp_path, postgres_url, monkeypatch):
    from oko.storage.processing import processing_input
    from tests.support.storage import Store

    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    checked = []
    actual_revision = processing_input.ProcessingInputs.revision

    def record_revision(store, item):
        checked.append(item)
        return actual_revision(store, item)

    monkeypatch.setattr(processing_input.ProcessingInputs, 'revision', record_revision)
    try:
        with transaction(store.db):
            store.db.execute(
                "INSERT INTO feeds(id,platform,external_id) VALUES ('target','rss','target'),('other','rss','other')"
            )
            for number in range(40):
                item = 'p' + str(number)
                feed = 'target' if number == 0 else 'other'
                store.db.execute(
                    "INSERT INTO publications(id,platform,external_id,feed_id,content) VALUES (%s,'rss',%s,%s,%s::jsonb)",
                    (item, item, feed, '{"blocks":[],"extra":{}}'),
                )
                store.db.execute(
                    "INSERT INTO jobs(kind,item,status,payload) VALUES ('theses',%s,'pending','{\"input_revision\":\"stale\"}')",
                    (item,),
                )
            store.db.execute(
                "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES ('p1','p0')"
            )
        with transaction(store.db):
            store.jobs.invalidate_processing(set())
        assert checked == []
        with transaction(store.db):
            store.jobs.invalidate_processing({'target'})
        assert set(checked) == {'p0', 'p1'}
        rows = store.db.execute("SELECT item,generation FROM jobs WHERE kind='theses' ORDER BY item").fetchall()
        assert dict((row['item'], row['generation']) for row in rows) == {f'p{n}': int(n in (0, 1)) for n in range(40)}
    finally:
        store.db.close()


def seed(root, count):
    # Insert after startup so background discovery never owns these synthetic feeds.
    (root / 'media' / 'photo').touch()
    with database(root) as db:
        db.execute("""INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls)
            SELECT 'f'||i,'https://fixture.test/'||i,'Feed','default','rss','rss','connected',ARRAY[]::text[]
            FROM generate_series(1,8) i""")
        db.execute(
            """INSERT INTO publications(id,platform,external_id,feed_id)
            SELECT 'p'||i,'rss','e'||i,'f'||(1+mod(i,8)) FROM generate_series(1,%s) i""",
            (count,),
        )
        db.execute("""INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status,storage_key)
            SELECT 'm'||id,id,'photo','','photo','ready','media/photo' FROM publications""")
        db.execute("""INSERT INTO jobs(kind,item,status,reason_message)
            SELECT 'fetch',id,'failed','failure' FROM publications""")


def test_collect_queries_depend_on_feeds_only(tmp_path):
    counts = []
    for size in (8, 800):
        root = tmp_path / str(size)
        app = traced_app(root)
        with TestClient(app, headers=HEADERS) as client:
            wait_for_recovery(app)
            seed(root, size)
            tracing(client, app)
            result = client.post('/api/v3/collect', json={'scope': 'all'})
            assert result.json() == {'ok': True}
            counts.append(int(result.headers['X-Test-SQL']))
            with database(root) as db:
                assert (
                    db.execute("SELECT count(*) FROM jobs WHERE kind='fetch' AND status='pending'").fetchone()[0]
                    == size
                )
                assert not db.execute("SELECT 1 FROM jobs WHERE kind='download_media'").fetchone()
    assert counts[0] == counts[1] <= 8 * 10 + 2


@pytest.mark.parametrize('disable', [False, True])
def test_read_while_collect_checks_files(tmp_path, monkeypatch, disable):
    app = traced_app(tmp_path)
    entered, release = Event(), Event()
    original = Path.is_file

    def slow_file(path):
        if path == tmp_path / 'media' / 'photo':
            entered.set()
            assert release.wait(5)
        return original(path)

    with TestClient(app, headers=HEADERS) as client, ThreadPoolExecutor() as pool:
        wait_for_recovery(app)
        seed(tmp_path, 8)
        monkeypatch.setattr(Path, 'is_file', slow_file)
        refresh = pool.submit(client.post, '/api/v3/collect', json={'scope': 'all'})
        try:
            assert entered.wait(5)
            read = pool.submit(client.get, '/api/v3/navigation')
            assert read.result(timeout=3).status_code == 200
            assert not refresh.done()
            if disable:
                assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
            (tmp_path / 'media' / 'photo').unlink()
        finally:
            release.set()
        if disable:
            assert refresh.result().status_code == 409
            with database(tmp_path) as db:
                assert not db.execute("SELECT 1 FROM jobs WHERE status='pending'").fetchone()
            return
        assert refresh.result().json() == {'ok': True}
        with database(tmp_path) as db:
            assert (
                db.execute("SELECT count(*) FROM jobs WHERE kind='download_media' AND status='pending'").fetchone()[0]
                == 8
            )


def test_idle_collection_and_processing_do_not_open_write_transactions(tmp_path):
    store, _, execution, tasks = worker_library(tmp_path)
    try:
        with transaction(store.db):
            store.db.execute('DELETE FROM jobs')
        collection = collection_worker(tmp_path, store, StructuredSource(SyntheticSource()))
        collection._started = True
        collection._source_revision = store.subscriptions.source_revision()
        collection._collection_interval = 10**9
        collection._last_collection = collection._clock()
        collection._last_media_cleanup = collection._clock()
        store.processing.background = True
        processing = workers(execution, tasks)[0]
        queries = []
        store.db.trace = queries.append
        asyncio.run(collection.tick())
        collection._sources.clear()
        asyncio.run(collection.tick())
        asyncio.run(processing.tick())
        store.db.trace = None
        assert not [query for query in queries if query.upper().startswith(('BEGIN', 'COMMIT'))], queries
    finally:
        store.db.trace = None
        store.db.close()
