import pytest
from fastapi.testclient import TestClient

from oko.storage.transaction import transaction
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery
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
            assert store.mutations.viewed_set([saved, early, delayed, missing])
            marked = store.subscriptions.history.status(feed)
            assert marked['loaded'] == 2 and marked['incomplete'] == 1
            assert marked['viewed'] == 2 and marked['unavailable'] == 1
            assert marked['retrying'] == 0
            assert marked['errors'] == [dict(item=missing, message='removed')]
            store.mutations.unviewed_set([saved, early, delayed, missing])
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
            assert store.mutations.viewed(early)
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
    feeds, _ = library(tmp_path, [2])
    store = Store(tmp_path, lambda _: None)
    feed = feeds[0]
    try:
        service = store.collection
        with transaction(store.db):
            store.subscriptions.history.pause(feed, True)
            before = store.subscriptions.history.status(feed)
            sql = []
            store.db.trace = sql.append
            store.subscriptions.resume_history(feed)
            snapshot = service.configuration()
            store.db.trace = None
            settings = next(setting for setting in snapshot.settings if setting.feed == feed).initial_history
            assert settings['run'] == before['run']
            assert settings['count'] == before['count']
            assert not settings['paused'] and settings['resume'] == before['resume'] + 1
            assert not any('history_members' in q or 'publication_links' in q or 'media_files' in q for q in sql)
    finally:
        store.db.close()


def test_viewing_history_member_updates_progress_without_writing_history(tmp_path):
    feeds, items = library(tmp_path, [1])
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            store.db.execute("UPDATE publications SET content='{}' WHERE id=ANY(%s)", (items,))
            store.subscriptions.history.enroll(feeds[0], items, True)
    finally:
        store.db.close()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        status_path = '/api/v3/status/details'
        tag = client.get(status_path).headers['ETag']
        response = client.post('/api/v3/cards/read', json={'ids': items})
        assert response.status_code == 204, response.text
        statements = list(app.state.last_sql)
        assert not any('history_members' in q.lower() or 'initial_history' in q.lower() for q in statements)

        def progress():
            return app.state.host.require_store().subscriptions.history.status(feeds[0])

        assert client.portal.call(progress)['viewed'] == 1
        fresh = client.get(status_path, headers={'If-None-Match': tag})
        assert fresh.status_code == 200 and fresh.headers['ETag'] != tag
        assert fresh.json()['initial_histories'][0]['history']['progress']['viewed'] == 1

        def undo():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.mutations.unviewed_set(items)

        client.portal.call(undo)
        undone = client.get(status_path, headers={'If-None-Match': fresh.headers['ETag']})
        assert undone.status_code == 200
        assert undone.json()['initial_histories'][0]['history']['progress']['viewed'] == 0


@pytest.mark.parametrize('reject_late_item', [False, True], ids=['commits', 'rolls-back'])
def test_bulk_viewed_across_feeds_is_atomic_for_history(tmp_path, reject_late_item):
    feeds, _ = library(tmp_path, [1, 1])
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            store.db.execute(
                """INSERT INTO publications(id,url,platform,external_id,feed_id)
                SELECT 'bulk-'||lpad(n::text,4,'0'), 'https://fixture.test/'||n,
                       'other_web', 'bulk-'||n, CASE WHEN n%%2=0 THEN %s ELSE %s END
                FROM generate_series(1,410) n""",
                (feeds[0], feeds[1]),
            )
            store.db.execute("""INSERT INTO history_members(feed,item)
                SELECT feed_id,id FROM publications WHERE id LIKE 'bulk-%%'""")
    finally:
        store.db.close()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)

        def setup_failure():
            current = app.state.host.require_store()
            with current.db.access_lock:
                current.db._db.execute("""ALTER TABLE publications ADD CONSTRAINT synthetic_history_failure
                    CHECK (id <> 'bulk-0405' OR NOT viewed)""")

        def snapshot():
            current = app.state.host.require_store()
            rows = current.db.execute("""SELECT p.feed_id,p.viewed,count(*) AS n FROM publications p
                JOIN history_members h ON h.feed=p.feed_id AND h.item=p.id WHERE p.id LIKE 'bulk-%%'
                GROUP BY p.feed_id,p.viewed ORDER BY p.feed_id""").fetchall()
            progress = current.subscriptions.history.statuses(feeds)
            return [(row['feed_id'], row['viewed'], progress[row['feed_id']]['viewed'], row['n']) for row in rows]

        if reject_late_item:
            client.portal.call(setup_failure)
        response = client.post('/api/v3/cards/read', json={'ids': [f'bulk-{n:04d}' for n in range(1, 411)]})
        assert response.status_code == (500 if reject_late_item else 204), response.text
        if reject_late_item:
            assert 'synthetic_history_failure' in client.get('/api/v3/diagnostics').text
        rows = client.portal.call(snapshot)
        expected_viewed = not reject_late_item
        assert rows == [(feed, expected_viewed, 205 if expected_viewed else 0, 205) for feed in sorted(feeds)]
