"""Feed configuration participates in its caller's transaction."""

import pytest

from oko.domain.job import Job
from oko.storage.transaction import transaction
from oko.subscriptions.subscriptions import FeedPatch, Overrides
from tests.support.storage import Store
from tests.support.subscriptions import configured_sources


def test_feed_configuration_is_rolled_back_with_caller(tmp_path):
    configured_sources(tmp_path, [('https://example.test/feed', 'Feed', 'Folder')])
    store = Store(tmp_path, lambda _: None)
    try:
        feed = store.subscriptions.feeds()[0]['id']
        with transaction(store.db):
            store.db.execute('UPDATE feeds SET url = %s WHERE id = %s', ('stale', feed))

        with pytest.raises(RuntimeError, match='owning transaction'):
            store.subscriptions.sync_feeds([feed])

        with pytest.raises(ValueError, match='abort action'):
            with transaction(store.db):
                store.subscriptions.sync_feeds([feed])
                assert (
                    store.db.execute('SELECT url FROM feeds WHERE id = %s', (feed,)).fetchone()[0]
                    == 'https://example.test/feed'
                )
                raise ValueError('abort action')
        assert store.db.execute('SELECT url FROM feeds WHERE id = %s', (feed,)).fetchone()[0] == 'stale'

        with transaction(store.db):
            store.subscriptions.sync_feeds([feed])
        assert (
            store.db.execute('SELECT url FROM feeds WHERE id = %s', (feed,)).fetchone()[0]
            == 'https://example.test/feed'
        )
    finally:
        store.db.close()


def test_collection_attempt_joins_caller_transaction(tmp_path):
    configured_sources(tmp_path, [('https://example.test/feed', 'Feed', 'Folder')])
    store = Store(tmp_path, lambda _: None)
    try:
        feed = store.subscriptions.feeds()[0]['id']
        with transaction(store.db):
            identity = store.db.execute(
                "INSERT INTO jobs(kind,item,status,generation) VALUES ('discover',%s,'running',1) RETURNING id", (feed,)
            ).fetchone()[0]
        job = Job(identity, 'discover', feed, 1)
        with pytest.raises(RuntimeError, match='owning transaction'):
            store.collection_status.start(job, feed)
        with pytest.raises(ValueError, match='abort action'):
            with transaction(store.db):
                store.collection_status.start(job, feed)
                assert store.db.execute('SELECT collection_attempt FROM jobs WHERE id=%s', (identity,)).fetchone()[0]
                raise ValueError('abort action')
        assert store.db.execute('SELECT collection_attempt FROM jobs WHERE id=%s', (identity,)).fetchone()[0] is None
        with transaction(store.db):
            attempt = store.collection_status.start(job, feed)
        with pytest.raises(ValueError, match='abort result'):
            with transaction(store.db):
                store.db.execute("UPDATE jobs SET status='done' WHERE id=%s", (identity,))
                store.collection_status.finish(
                    job, feed, attempt, 1.0, {'error': None, 'requests': [], 'request_count': 0}
                )
                raise ValueError('abort result')
        row = store.db.execute('SELECT status,collection_attempt FROM jobs WHERE id=%s', (identity,)).fetchone()
        assert row['status'] == 'running' and row['collection_attempt']['finished_at'] is None
    finally:
        store.db.close()


def test_discovery_scheduling_rolls_back_with_caller(tmp_path):
    configured_sources(tmp_path, [('https://example.test/feed', 'Feed', 'Folder')])
    store = Store(tmp_path, lambda _: None)
    try:
        feed = store.subscriptions.feeds()[0]['id']
        with pytest.raises(RuntimeError, match='owning transaction'):
            store.collection_jobs.enqueue_discovery(feed)
        with pytest.raises(ValueError, match='abort scheduling'):
            with transaction(store.db):
                store.collection_jobs.enqueue_discovery(feed)
                assert store.db.execute("SELECT id FROM jobs WHERE kind='discover' AND item=%s", (feed,)).fetchone()
                raise ValueError('abort scheduling')
        assert store.db.execute("SELECT id FROM jobs WHERE kind='discover' AND item=%s", (feed,)).fetchone() is None
    finally:
        store.db.close()


def test_mark_viewed_rolls_back_with_owning_action(tmp_path):
    configured_sources(tmp_path, [('https://example.test/feed', 'Feed', 'Folder')])
    events = []
    store = Store(tmp_path, events.append)
    try:
        feed = store.subscriptions.feeds()[0]['id']
        with transaction(store.db):
            store.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id) VALUES ('p','rss','p',%s)", (feed,)
            )
        events.clear()
        with pytest.raises(ValueError, match='abort viewed'):
            with transaction(store.db):
                assert store.mutations.viewed_set(['p'])
                raise ValueError('abort viewed')
        assert store.db.execute("SELECT feed_id FROM publications WHERE id='p'").fetchone()[0] == feed
        assert 'after_viewed_commit' not in events
    finally:
        store.db.close()


def test_feed_and_settings_changes_roll_back_together(tmp_path):
    configured_sources(tmp_path, [('https://example.test/feed', 'Feed', 'Folder')])
    store = Store(tmp_path, lambda _: None)
    try:
        feed = store.subscriptions.feeds()[0]['id']
        with pytest.raises(RuntimeError, match='owning transaction'):
            store.subscriptions.update_feed(feed, FeedPatch(title='New title'))
        with pytest.raises(ValueError, match='abort settings'):
            with transaction(store.db):
                store.subscriptions.update_feed(feed, FeedPatch(title='New title'))
                store.subscriptions.update_settings('feed', feed, Overrides(theses=True))
                raise ValueError('abort settings')
        assert store.subscriptions.feeds()[0]['title'] == 'Feed'
        assert 'theses' not in store.subscriptions._settings('feed', feed)
    finally:
        store.db.close()
