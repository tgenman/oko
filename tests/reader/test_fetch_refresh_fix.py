import pytest
from oko.services.feed_refresh import FeedRefresh
from tests.support.storage import Store
from oko.storage.transaction import transaction


def test_refresh_failed_fetch_clears_its_explicit_problem(tmp_path, postgres_url):
    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES ('feed','feed','Feed','default','rss','rss','connected',ARRAY[]::text[])"
            )
            store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('item','rss','item')")
            store.db.execute("UPDATE publications SET feed_id='feed' WHERE id='item'")
            job = store.db.execute(
                "INSERT INTO jobs(kind,item,status,reason_message,reason_code,problem_since) VALUES ('fetch','item','failed','failure','fetch-failed',100) RETURNING id"
            ).fetchone()[0]
        (before,) = store.problems.current(1)
        assert before['next_step'] == 'Повторите загрузку вручную.'
        with pytest.raises(ValueError, match='abort refresh'):
            with transaction(store.db):
                FeedRefresh(store.media, store.subscriptions, store.jobs).refresh('feed')
                raise ValueError('abort refresh')
        assert store.db.execute('SELECT status FROM jobs WHERE id=%s', (job,)).fetchone()[0] == 'failed'
        assert store.problems.current(1) == [before]
        with transaction(store.db):
            FeedRefresh(store.media, store.subscriptions, store.jobs).refresh('feed')
        assert store.problems.current(1) == []
        current = store.db.execute(
            'SELECT status,reason_code,reason_message,problem_since FROM jobs WHERE id=%s', (job,)
        ).fetchone()
        assert tuple(current) == ('pending', None, None, None)
    finally:
        store.db.close()
