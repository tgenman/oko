"""Progress follows current publication state, read marks and jobs."""

from oko.storage.transaction import transaction
from tests.support.reading_cost import library
from tests.support.storage import Store


def test_progress_follows_publications_fetch_jobs_and_reversible_read_marks(tmp_path):
    feeds, _ = library(tmp_path, [5])
    store = Store(tmp_path, lambda _: None)
    feed = feeds[0]
    try:
        with transaction(store.db):
            ids = [r[0] for r in store.db.execute('SELECT id FROM publications WHERE feed_id=%s ORDER BY id', (feed,))]
            assert len(ids) == 5
            saved, partial, early, delayed, missing = ids
            store.db.execute("UPDATE publications SET content='{}' WHERE id=ANY(%s)", ([early, delayed, missing],))
            store.db.execute("DELETE FROM jobs WHERE kind='fetch' AND item=ANY(%s)", (ids,))
            store.db.execute(
                """INSERT INTO jobs(kind,item,status,reason_message)
                VALUES ('fetch',%s,'pending','recovering'),('fetch',%s,'failed','removed')""",
                (delayed, missing),
            )
            store.db.execute(
                """INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status)
                VALUES ('attachment',%s,'image','image','image','pending_download')""",
                (partial,),
            )
            store.subscriptions.history.enroll(feed, ids, True)
            assert store.viewed_set([saved, early, delayed, missing])
            marked = store.subscriptions.history.status(feed)
            assert marked['loaded'] == 2 and marked['incomplete'] == 1
            assert marked['viewed'] == 2 and marked['unavailable'] == 1
            assert marked['retrying'] == 0
            assert marked['errors'] == [dict(item=missing, message='removed')]
            store.unviewed_set([saved, early, delayed, missing])
        progress = store.subscriptions.history.status(feed)
        assert progress['state'] == 'loading'
        assert progress['loaded'] == 2 and progress['incomplete'] == 1 and progress['viewed'] == 0
        assert progress['retrying'] == progress['unavailable'] == 1
        assert {(error['item'], error['message']) for error in progress['errors']} == {
            (delayed, 'recovering'),
            (missing, 'removed'),
        }
        with transaction(store.db):
            store.db.execute(
                "UPDATE jobs SET status='done',reason_message=NULL WHERE kind='fetch' AND item=%s", (delayed,)
            )
            store.db.execute("""UPDATE publications SET content='{"blocks":[]}' WHERE id=%s""", (delayed,))
            store.db.execute("UPDATE media_files SET status='ready',storage_key='media/fixture' WHERE id='attachment'")
        progress = store.subscriptions.history.status(feed)
        assert progress['state'] == 'loading'
        assert progress['viewed'] == 0
        with transaction(store.db):
            assert store.viewed(early)
        progress = store.subscriptions.history.status(feed)
        assert progress['state'] == 'done'
        assert progress['loaded'] == 3 and progress['incomplete'] == 0 and progress['viewed'] == 1
        assert progress['retrying'] == 0 and progress['unavailable'] == 1
        assert progress['errors'] == [dict(item=missing, message='removed')]
    finally:
        store.db.close()


def test_two_feeds_share_one_member_and_its_linked_article_without_double_counting(tmp_path):
    feeds, items = library(tmp_path, [1, 1])
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            store.db.execute("DELETE FROM jobs WHERE kind='fetch' AND item=ANY(%s)", (items,))
            for feed in feeds:
                store.subscriptions.history.enroll(feed, [items[0]], True)
            store.db.execute(
                """INSERT INTO publication_links(source_publication_id,target_publication_id)
                VALUES (%s,%s)""",
                (items[0], items[1]),
            )
            store.db.execute("UPDATE publications SET content='{}' WHERE id=%s", (items[1],))
        progress = store.subscriptions.history.statuses(feeds)
        for feed in feeds:
            assert progress[feed]['available'] == progress[feed]['loaded'] == progress[feed]['incomplete'] == 1
        with transaction(store.db):
            store.db.execute("""UPDATE publications SET content='{"blocks":[]}' WHERE id=%s""", (items[1],))
        assert all(
            h['loaded'] == 1 and h['incomplete'] == 0 for h in store.subscriptions.history.statuses(feeds).values()
        )
    finally:
        store.db.close()


def test_source_configuration_and_manual_refresh_skip_progress_and_wide_publication_content(tmp_path):
    from oko.storage.collection_repository import CollectionRepository

    feeds, _ = library(tmp_path, [2])
    store = Store(tmp_path, lambda _: None)
    feed = feeds[0]
    try:
        service = CollectionRepository(lambda: store)
        with transaction(store.db):
            store.subscriptions.history.pause(feed, True)
            before = store.subscriptions.history.status(feed)
            sql = []
            store.db.set_trace_callback(sql.append)
            store.subscriptions.resume_history(feed)
            snapshot = service.configuration()
            store.db.set_trace_callback(None)
            settings = next(setting for setting in snapshot.settings if setting.feed == feed).initial_history
            assert settings['run'] == before['run']
            assert settings['count'] == before['count']
            assert not settings['paused'] and settings['resume'] == before['resume'] + 1
            assert not any('history_members' in q or 'publication_links' in q or 'media_files' in q for q in sql)
    finally:
        store.db.close()
