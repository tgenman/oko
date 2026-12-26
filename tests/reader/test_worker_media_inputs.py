import asyncio
from dataclasses import replace

import pytest

from oko.collection.adapters import AdapterErrorKind, AdapterException, AdapterIssue
from oko.domain.job import Job
from tests.support.collection_acceptance import apply_simulated_collection, running_collection_job
from tests.support.job_claim import claim_job
from tests.support.source import Image, StructuredSource, SyntheticMaterial
from tests.support.storage import Store
from tests.support.worker_library import collection_worker, worker_library


def image_material(source, store, item, text='Useful text'):
    return source.describe(
        store.publication(item), SyntheticMaterial('Title', text, images=(Image('image-1.png', b'old'),))
    )


def accept_material(store, item, material):
    with store.queue.transaction(lambda: True):
        job_for_collection = running_collection_job(store, 'fetch', item)
        error, effects = store.collected_publication.accept_content(item, material)
        assert error is None
        apply_simulated_collection(store, effects, job=job_for_collection)


@pytest.mark.parametrize('failed', [False, True])
def test_old_download_success_or_error_cannot_replace_a_refreshed_locator(tmp_path, failed):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class Held(StructuredSource):
            async def download_media(self, publication, media, output):
                entered.set()
                await release.wait()
                if failed:
                    raise AdapterException(
                        AdapterIssue('old-locator', 'Old locator failed', AdapterErrorKind.temporary)
                    )
                output.write(b'old')
                return media

        store, item, execution, tasks = worker_library(tmp_path)
        source = Held(None)
        worker = collection_worker(tmp_path, store, source)
        material = image_material(source, store, item)
        accept_material(store, item, material)
        job = claim_job(store, store.clock(), feeds=['fixture'], media_only=True)
        assert job
        task = asyncio.create_task(worker._execute(job))
        await asyncio.wait_for(entered.wait(), 2)
        old = material.media[0]
        changed = replace(material, media=(replace(old, locator='new-locator', name='new-file.png'),))
        accept_material(store, item, changed)
        assert store.queue.valid(job)
        release.set()
        await task
        row = store.db.execute('SELECT * FROM media_files WHERE id = %s', (job.item,)).fetchone()
        assert row['source_locator'] == 'new-locator' and row['name'] == 'new-file.png'
        assert row['status'] == 'pending_download' and row['storage_key'] is None
        replacement = store.db.execute(
            'SELECT status , generation , reason_message FROM jobs WHERE id = %s', (job.id,)
        ).fetchone()
        assert (
            replacement['status'] == 'pending'
            and replacement['generation'] > job.generation
            and replacement['reason_message'] is None
        )
        assert not list((tmp_path / 'staging' / '_media').iterdir())
        store.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['absolute', 'parent', 'symlink', 'internal'])
def test_media_key_cannot_read_outside_library(tmp_path, kind):
    store, item, execution, tasks = worker_library(tmp_path / 'library')
    try:
        source = StructuredSource(None)
        accept_material(store, item, image_material(source, store, item))
        job = claim_job(store, store.clock(), feeds=['fixture'], media_only=True)
        external = tmp_path / 'outside.txt'
        external.write_text('private')
        if kind == 'absolute':
            key = str(external)
        elif kind == 'parent':
            key = '../outside.txt'
        elif kind == 'symlink':
            (store.root / 'media' / 'escape').symlink_to(tmp_path, target_is_directory=True)
            key = 'media/escape/outside.txt'
        else:
            external = store.root / 'private.txt'
            external.write_text('private')
            key = 'private.txt'
        with store.queue.transaction(lambda: True):
            store.db.execute("UPDATE media_files SET status='ready',storage_key=%s WHERE id=%s", (key, job.item))
        assert store.media.file(item, job.item) is None
        assert external.read_text() == 'private'
    finally:
        store.db.close()
    if kind == 'absolute':
        from tests.support.app import create_app
        from tests.support.reader import HEADERS
        from tests.support.v3 import TestClient

        root = tmp_path / 'library'
        with TestClient(create_app(root, token='test', api_only=True), headers=HEADERS) as client:
            response = client.get('/api/v3/materials/' + item + '/media/' + job.item)
            assert response.status_code == 404
            assert 'private' not in response.text
            assert client.get('/api/v3/publication/' + item).status_code == 200


def test_failed_media_attempt_and_diagnostic_roll_back_together(tmp_path, monkeypatch):
    class Failing(StructuredSource):
        async def download_media(self, publication, media, output):
            raise AdapterException(AdapterIssue('synthetic-failure', 'Synthetic failure', AdapterErrorKind.temporary))

    store, item, execution, tasks = worker_library(tmp_path)
    try:
        source = Failing(None)
        worker = collection_worker(tmp_path, store, source)
        accept_material(store, item, image_material(source, store, item))
        job = claim_job(store, store.clock(), feeds=['fixture'], media_only=True)

        def fail_diagnostic(*args, **kwargs):
            raise RuntimeError('diagnostic failure')

        monkeypatch.setattr(worker, '_finish_collection', fail_diagnostic)
        with pytest.raises(RuntimeError, match='diagnostic failure'):
            asyncio.run(worker._execute(job))
        row = store.db.execute('SELECT status,reason_message FROM jobs WHERE id=%s', (job.id,)).fetchone()
        assert row[:] == ('running', None)
        media = store.db.execute('SELECT status FROM media_files WHERE id=%s', (job.item,)).fetchone()
        assert media[:] == ('pending_download',)
    finally:
        store.db.close()


def test_changed_media_waits_for_new_metadata_with_explanation(tmp_path):
    class Changed(StructuredSource):
        async def download_media(self, publication, media, output):
            raise AdapterException(AdapterIssue('changed', 'Media locator changed', AdapterErrorKind.media_changed))

    store, item, execution, tasks = worker_library(tmp_path)
    try:
        source = Changed(None)
        worker = collection_worker(tmp_path, store, source)
        accept_material(store, item, image_material(source, store, item))
        job = claim_job(store, store.clock(), feeds=['fixture'], media_only=True)
        asyncio.run(worker._execute(job))
        row = store.db.execute(
            "SELECT m.status,j.status,j.reason_code,j.reason_message FROM media_files m JOIN jobs j ON j.item=m.id AND j.kind='download_media' WHERE m.id=%s",
            (job.item,),
        ).fetchone()
        assert row[:] == ('unavailable', 'unavailable', 'media-metadata-changed', 'Media locator changed')
        assert (
            store.db.execute("SELECT status FROM jobs WHERE kind='fetch' AND item=%s", (item,)).fetchone()[0]
            == 'pending'
        )
    finally:
        store.db.close()


def test_cancelled_caption_attempt_cannot_block_or_release_new_owner(tmp_path):
    from oko.collection.youtube.access import CaptionsDeferred
    from oko.domain.job import Job
    from oko.workers.collection import CaptionAttempt

    async def scenario():
        store, item, execution, tasks = worker_library(tmp_path)
        try:
            calls = []

            class Captions:
                async def fetch(self, video):
                    calls.append(video)
                    return 'Synthetic captions'

            worker = collection_worker(tmp_path, store, StructuredSource(None))
            clock = [1800000000.0]
            worker._wall_clock = lambda: clock[0]
            worker._clock = lambda: clock[0]
            store.wall_clock = lambda: clock[0]
            worker._youtube_captions = Captions()
            with store.db:
                for identity in ('caption-one', 'caption-two', 'caption-three'):
                    store.db.execute(
                        "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES (%s,%s,%s,'synthetic','caption.txt','pending_download')",
                        (identity, item, identity),
                    )
                    store.db.execute(
                        "INSERT INTO jobs(kind,item,status) VALUES ('download_media',%s,'running')", (identity,)
                    )

            def job(identity):
                row = store.db.execute(
                    "SELECT id,kind,item,generation FROM jobs WHERE kind='download_media' AND item=%s", (identity,)
                ).fetchone()
                return Job(row['id'], row['kind'], row['item'], row['generation'])

            old_job = job('caption-one')
            old = CaptionAttempt(worker, store.queue, old_job)
            assert await old.fetch('old') == 'Synthetic captions'
            with store.queue.transaction(lambda: True):
                store.jobs.cancel(old_job)
            clock[0] += 11
            new = CaptionAttempt(worker, store.queue, job('caption-two'))
            assert await new.fetch('new') == 'Synthetic captions'
            old.release()
            clock[0] += 11
            third = CaptionAttempt(worker, store.queue, job('caption-three'))
            with pytest.raises(CaptionsDeferred):
                await third.fetch('third')
            assert calls == ['old', 'new']
            new.release()
        finally:
            store.db.close()

    asyncio.run(scenario())


def test_media_job_reason_tracks_failure_and_success(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id) VALUES ('article','other_web','article')"
            )
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('file','article','image:1','https://example.test/file','file','pending_download')"
            )
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','file','running',1) RETURNING id"
            ).fetchone()[0]
            store.collection_jobs.fail_media(
                Job(job, 'download_media', 'file', 1),
                AdapterIssue('media-too-large', 'Too large', AdapterErrorKind.permanent),
            )
            row = store.db.execute('SELECT reason_code,reason_message FROM jobs WHERE id=%s', (job,)).fetchone()
            assert tuple(row) == ('media-too-large', 'Too large')
            store.db.execute("UPDATE jobs SET status='running',generation=2 WHERE id=%s", (job,))
            store.jobs.finish(Job(job, 'download_media', 'file', 2))
            row = store.db.execute('SELECT reason_code,reason_message FROM jobs WHERE id=%s', (job,)).fetchone()
            assert row is None
    finally:
        store.db.close()


def test_retry_article_and_media_clears_reasons_but_preserves_source_wait(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id) VALUES ('article','other_web','article')"
            )
            deadline = store.wall_clock() + 3600
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation,reason_code,reason_message,wait_scope,retry_at,next) VALUES ('fetch','article','unavailable',4,'source-wait','old','source',%s,123) RETURNING id",
                (deadline,),
            ).fetchone()[0]
            store.queue.enqueue_fetch('article')
            row = store.db.execute(
                'SELECT status,generation,wait_scope,retry_at,reason_code,reason_message FROM jobs WHERE id=%s', (job,)
            ).fetchone()
            assert tuple(row) == ('pending', 5, 'source', deadline, None, None)
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('file','article','image:1','https://example.test/file','file','unavailable')"
            )
            deadline = store.wall_clock() + 3600
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation,wait_scope,retry_at,next,reason_code,reason_message) VALUES ('download_media','file','unavailable',1,'source',%s,123,'access','Restricted') RETURNING id",
                (deadline,),
            ).fetchone()[0]
            store.jobs.retry_media('article')
            row = store.db.execute(
                'SELECT status,generation,wait_scope,retry_at,reason_code,reason_message FROM jobs WHERE id=%s', (job,)
            ).fetchone()
            assert tuple(row) == ('pending', 2, 'source', deadline, None, None)
            assert (
                store.db.execute("SELECT status FROM media_files WHERE id='file'").fetchone()[0] == 'pending_download'
            )
    finally:
        store.db.close()
