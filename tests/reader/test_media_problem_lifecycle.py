import json

from oko.collection.adapters import AdapterErrorKind, AdapterIssue
from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.collection_acceptance import apply_simulated_collection, running_collection_job
from tests.support.storage import Store, ensure_fixture


def test_real_material_replacement_rolls_back_file_job_and_problem(tmp_path, postgres_url):
    import pytest

    from tests.support.source import StructuredSource, publication_packet
    from tests.support.source import publication as make_publication
    from tests.support.synthetic_material import material as Material

    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        ensure_fixture(store.db)
        publication = make_publication('https://example.test/p', 1)
        with transaction(store.db):
            job_for_collection = running_collection_job(store, 'discover', 'fixture')
            effects = store.discovery.accept([publication_packet(publication)], '{}', 'fixture')
            apply_simulated_collection(store, effects, job=job_for_collection)
        item = store.db.execute("SELECT id FROM publications WHERE url='https://example.test/p'").fetchone()[0]
        file = '00000000-0000-4000-8000-000000000001'
        with store.db:
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES (%s,%s,'image:1','https://example.test/file','file','unavailable')",
                (file, item),
            )
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,reason_message,reason_code) VALUES ('download_media',%s,'failed','failure','media-too-large') RETURNING id",
                (file,),
            ).fetchone()[0]
        before = store.problems.current(1)
        assert before
        with pytest.raises(ValueError, match='rollback'):
            with transaction(store.db):
                job_for_collection = running_collection_job(store, 'fetch', item)
                _, effects = store.collected_publication.accept_content(
                    item, StructuredSource(None).describe(publication, Material('New', 'New text'))
                )
                apply_simulated_collection(store, effects, job=job_for_collection)
                assert store.db.execute('SELECT 1 FROM media_files WHERE id=%s', (file,)).fetchone() is None
                raise ValueError('rollback')
        assert store.db.execute('SELECT 1 FROM media_files WHERE id=%s', (file,)).fetchone()
        assert store.db.execute('SELECT status FROM jobs WHERE id=%s', (job,)).fetchone()[0] == 'failed'
        assert store.problems.current(1) == before
    finally:
        store.db.close()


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
            assert tuple(row) == (None, None)
    finally:
        store.db.close()


def test_retry_unavailable_media_clears_reason_but_preserves_source_wait(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id) VALUES ('article','other_web','article')"
            )
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('file','article','image:1','https://example.test/file','file','unavailable')"
            )
            deadline = store.wall_clock() + 3600
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation,wait_scope,retry_at,next,reason_code,reason_message) VALUES ('download_media','file','unavailable',1,'source',%s,123,'access','Restricted') RETURNING id",
                (deadline,),
            ).fetchone()[0]
            store.jobs.retry_media('article', revalidate_ready=False)
            row = store.db.execute(
                'SELECT status,generation,wait_scope,retry_at,reason_code,reason_message FROM jobs WHERE id=%s', (job,)
            ).fetchone()
            assert tuple(row) == ('pending', 2, 'source', deadline, None, None)
            assert (
                store.db.execute("SELECT status FROM media_files WHERE id='file'").fetchone()[0] == 'pending_download'
            )
    finally:
        store.db.close()


def test_caption_defer_records_current_reason_on_job(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('video','youtube','video')")
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('sub','video','youtube:subtitles','','subtitles','pending_download')"
            )
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','sub','running',1) RETURNING id"
            ).fetchone()[0]
            store.queue.defer_captions(Job(job, 'download_media', 'sub', 1), store.clock(), 60, 'Source asks to wait')
            row = store.db.execute('SELECT status,reason_code,reason_message FROM jobs WHERE id=%s', (job,)).fetchone()
            assert tuple(row) == ('pending', None, 'Source asks to wait')
    finally:
        store.db.close()


def test_source_change_records_media_reason_in_job_and_revokes_old_attempt(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO feeds(id,platform,external_id,url,kind,folder_id) VALUES ('feed','telegram','feed','https://t.me/feed','telegram','default')"
            )
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('article','telegram','article','feed')"
            )
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('file','article','image:1','https://example.test/file','file','pending_download')"
            )
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','file','running',4) RETURNING id"
            ).fetchone()[0]
            store.subscriptions.changed_adapter('feed')
            row = store.db.execute('SELECT status,generation,reason_message FROM jobs WHERE id=%s', (job,)).fetchone()
            assert tuple(row) == ('unavailable', 5, 'Обновляется описание вложения после смены доступа')
            file = store.db.execute("SELECT status FROM media_files WHERE id='file'").fetchone()
            assert tuple(file) == ('unavailable',)
            store.db.execute("UPDATE media_files SET status='pending_download' WHERE id='file'")
            store.collection_jobs.schedule_media('article')
            row = store.db.execute(
                'SELECT status,generation,reason_code,reason_message FROM jobs WHERE id=%s', (job,)
            ).fetchone()
            assert tuple(row) == ('pending', 6, None, None)
    finally:
        store.db.close()


def test_retired_job_cleanup_rejects_new_generation_or_restored_target(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with transaction(store.db):
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id) VALUES ('article','other_web','article')"
            )
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('file','article','image:1','','image','pending_download')"
            )
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation,payload) VALUES ('download_media','file','cancelled',2,%s::jsonb) RETURNING id",
                (json.dumps({'retired_media_key': 'media/article/file'}),),
            ).fetchone()[0]
            store.collection_jobs.finish_retired_media_cleanup(
                Job(job, 'download_media', 'file', 2), 'media/article/file'
            )
            assert store.db.execute('SELECT id FROM jobs WHERE id=%s', (job,)).fetchone()
            store.db.execute("DELETE FROM media_files WHERE id='file'")
            store.db.execute('UPDATE jobs SET generation=3 WHERE id=%s', (job,))
            store.collection_jobs.finish_retired_media_cleanup(
                Job(job, 'download_media', 'file', 2), 'media/article/file'
            )
            assert store.db.execute('SELECT id FROM jobs WHERE id=%s', (job,)).fetchone()
            store.collection_jobs.finish_retired_media_cleanup(
                Job(job, 'download_media', 'file', 3), 'media/article/file'
            )
            assert store.db.execute('SELECT id FROM jobs WHERE id=%s', (job,)).fetchone() is None
    finally:
        store.db.close()
