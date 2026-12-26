from tests.support.job_claim import claim_job, retry_job
import json
from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.storage import Store


def test_manual_fetch_retry_clears_reason_but_preserves_source_wait(tmp_path, postgres_url):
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
            store.jobs.enqueue_fetch('article')
            row = store.db.execute(
                'SELECT status,generation,wait_scope,retry_at,reason_code,reason_message FROM jobs WHERE id=%s', (job,)
            ).fetchone()
            assert tuple(row) == ('pending', 5, 'source', deadline, None, None)
    finally:
        store.db.close()


def test_cancelling_history_does_not_mark_failed_fetch_successful(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('feed','feed','Feed','default','rss','rss','connected',ARRAY[]::text[])"
            )
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('article','other_web','article','feed')"
            )
            store.db.execute("INSERT INTO history_members(feed,item,outcome) VALUES ('feed','article','pending')")
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('saved','other_web','saved','feed')"
            )
            store.db.execute("INSERT INTO history_members(feed,item,outcome) VALUES ('feed','saved','saved')")
            store.db.execute("INSERT INTO jobs(kind,item,status,generation) VALUES ('fetch','saved','done',1)")
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation,reason_code,reason_message) VALUES ('fetch','article','failed',1,'fetch-failed','Unavailable') RETURNING id"
            ).fetchone()[0]
            store.jobs.cancel_history('feed')
            row = store.db.execute(
                'SELECT status,generation,reason_code,reason_message FROM jobs WHERE id=%s', (job,)
            ).fetchone()
            assert tuple(row) == ('cancelled', 2, None, None)
            assert tuple(
                store.db.execute("SELECT status,generation FROM jobs WHERE kind='fetch' AND item='saved'").fetchone()
            ) == ('done', 1)
    finally:
        store.db.close()
