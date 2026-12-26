"""Large read actions across feeds change progress atomically."""

import pytest
from fastapi.testclient import TestClient

from oko.storage.transaction import transaction
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, wait_for_recovery
from tests.support.storage import Store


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
