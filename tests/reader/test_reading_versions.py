import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app, wait_for_recovery


def test_publication_etag_survives_restart_and_viewed_is_explicit(tmp_path):
    feeds, items = library(tmp_path, [1, 1])
    previous = None
    for _ in range(2):
        app = traced_app(tmp_path)
        with TestClient(app, headers=HEADERS) as client:
            response = client.get('/api/v3/publication/' + items[0])
            assert response.status_code == 200
            assert response.json()['id'] == items[0]
            current = (response.headers['ETag'], client.get('/api/v3/status/details').headers['X-Oko-Storage-Id'])
            if previous:
                assert current == previous
            previous = current
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        first = client.get('/api/v3/publication/' + items[0])
        page = client.get('/api/v3/cards', params={'feed': feeds[0]})
        assert client.patch('/api/v3/feeds/' + feeds[0], json={'title': 'Synthetic 0'}).status_code == 200
        assert client.post('/api/v3/materials/' + items[1] + '/viewed').status_code == 200
        current = client.get('/api/v3/publication/' + items[0], headers={'If-None-Match': first.headers['ETag']})
        assert current.status_code == 304 and not current.content
        assert (
            client.get(
                '/api/v3/cards', params={'feed': feeds[0]}, headers={'If-None-Match': page.headers['ETag']}
            ).status_code
            == 304
        )
        assert client.post('/api/v3/materials/' + items[0] + '/viewed').status_code == 200
        assert client.get('/api/v3/publication/' + items[0], headers={'If-None-Match': previous[0]}).status_code == 304


def test_card_membership_changes_and_storage_mismatch_is_explicit(tmp_path):
    _, items = library(tmp_path, [2])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        for path in ('/api/v3/status', '/api/v3/status/details'):
            response = client.get(path)
            assert response.status_code == 200, response.text
            assert 'viewed_ids' not in response.json()
        page = client.get('/api/v3/cards')
        assert len(page.json()['items']) == 2
        assert client.post('/api/v3/cards/read', json={'ids': [items[0]]}).status_code == 204
        assert client.get('/api/v3/publication/' + items[0]).status_code == 200
        for path in ('/api/v3/status', '/api/v3/status/details'):
            response = client.get(path)
            assert response.status_code == 200, response.text
            assert 'viewed_ids' not in response.json()
        changed = client.get('/api/v3/cards', headers={'If-None-Match': page.headers['ETag']})
        assert changed.status_code == 200 and len(changed.json()['items']) == 1
        reset = client.get(
            '/api/v3/publication/' + changed.json()['items'][0]['id'],
            headers={'X-Oko-Storage-Id': '00000000-0000-4000-8000-000000000000'},
        )
        assert reset.status_code == 409 and reset.json()['code'] == 'storage_changed'


def test_card_etag_changes_when_retry_becomes_due_without_background_write(tmp_path):
    _, items = library(tmp_path, [1])
    clock = [0.0]
    app = traced_app(tmp_path, clock=lambda: clock[0], wall_clock=lambda: 1800000000 + clock[0])
    with TestClient(app, headers=HEADERS) as client:

        async def hold():
            await app.state.host.execution._actions.acquire()

        client.portal.call(hold)
        try:

            def schedule():
                store = app.state.host.require_store()
                app.state.host.execution.check_storage = None
                with store.db:
                    store.db.execute(
                        "UPDATE jobs SET next=10,reason_message='Synthetic wait',reason_code='source-connection' WHERE kind='fetch' AND item=%s",
                        (items[0],),
                    )

            client.portal.call(schedule)
            first = client.get('/api/v3/cards')
            assert first.status_code == 200 and first.json()['items'][0]['loading'] is False
            assert client.get('/api/v3/cards', headers={'If-None-Match': first.headers['ETag']}).status_code == 304
            clock[0] = 11.0
            after = client.get('/api/v3/cards', headers={'If-None-Match': first.headers['ETag']})
            assert after.status_code == 200 and after.json()['items'][0]['loading'] is True
        finally:
            client.portal.call(app.state.host.execution._actions.release)


def test_card_ignores_removed_linked_changed_flag(tmp_path):
    _, items = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:

        async def hold():
            await app.state.host.execution._actions.acquire()

        client.portal.call(hold)
        try:

            def add_link():
                store = app.state.host.require_store()
                with store.db:
                    store.db.execute(
                        """INSERT INTO publications(id,url,platform,external_id,status,content,title,discovered_at)
                        SELECT 'linked','https://example.org/linked','other_web','linked','ready',content,title,discovered_at FROM publications WHERE id=%s""",
                        (items[0],),
                    )
                    store.db.execute(
                        "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,'linked')",
                        (items[0],),
                    )

            client.portal.call(add_link)
            first = client.get('/api/v3/cards')
            assert first.status_code == 200 and 'changed' not in first.json()['items'][0]

            def change_child():
                store = app.state.host.require_store()
                with store.db:
                    store.db.execute(
                        "UPDATE publications SET content=jsonb_set(content,'{extra,_reader,changed}','true'::jsonb) WHERE id='linked'"
                    )

            client.portal.call(change_child)
            after = client.get('/api/v3/cards', headers={'If-None-Match': first.headers['ETag']})
            assert after.status_code in (200, 304)
            if after.status_code == 200:
                assert 'changed' not in after.json()['items'][0]
        finally:
            client.portal.call(app.state.host.execution._actions.release)


def test_viewed_id_list_rolls_back_on_database_failure_and_can_be_repeated(tmp_path):
    _, _ = library(tmp_path, [4])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        initial = client.get('/api/v3/cards')
        first = initial.json()['items']
        ids = [card['id'] for card in first]

        def inject_failure():
            store = app.state.host.require_store()
            with store.db.access_lock:
                store.db._db.execute(
                    "CREATE FUNCTION pg_temp.reject_card_delete() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic write failure'; END $$"
                )
                store.db._db.execute(
                    'CREATE TRIGGER synthetic_card_failure BEFORE UPDATE OF viewed ON publications FOR EACH ROW EXECUTE FUNCTION pg_temp.reject_card_delete()'
                )

        def remove_failure():
            store = app.state.host.require_store()
            with store.db.access_lock:
                store.db._db.execute('DROP TRIGGER synthetic_card_failure ON publications')

        client.portal.call(inject_failure)
        try:
            failed = client.post('/api/v3/cards/read', json={'ids': ids[:2]})
            assert failed.status_code == 500
            assert [card['id'] for card in client.get('/api/v3/cards').json()['items']] == ids
        finally:
            client.portal.call(remove_failure)
        after = client.get('/api/v3/cards', headers={'If-None-Match': initial.headers['ETag']})
        assert after.status_code == 304
        assert client.get('/api/v3/cards').json() == initial.json()
        for _ in range(2):
            done = client.post('/api/v3/cards/read', json={'ids': [ids[0], ids[1], 'missing']})
            assert done.status_code == 204 and done.content == b''
        assert [card['id'] for card in client.get('/api/v3/cards').json()['items']] == ids[2:]
        assert client.post('/api/v3/cards/read', json={'ids': ids[2:]}).status_code == 204
        empty = client.get('/api/v3/cards').json()
        assert empty == {'items': [], 'total': 0, 'next_cursor': None}


@pytest.mark.parametrize('kind', ['navigation', 'publication'])
def test_conditional_representation_and_previous_canonical_tag(tmp_path, kind):
    feeds, items = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        if kind == 'publication':

            def seed_metadata():
                store = app.state.host.require_store()
                with store.db:
                    store.db.execute(
                        'UPDATE publications SET processing_metadata=%s WHERE id=%s',
                        ('{"z_test":1,"a_test":2}', items[0]),
                    )

            client.portal.call(seed_metadata)
        storage = client.get('/api/v3/navigation').headers['X-Oko-Storage-Id']
        path = '/api/v3/navigation' if kind == 'navigation' else '/api/v3/publication/' + items[0]
        first = client.get(path)
        assert first.status_code == 200, first.text
        tag = first.headers['ETag']
        assert not tag.startswith('W/')
        repeated = client.get(path)
        assert repeated.status_code == 200
        assert repeated.headers['ETag'] == tag and repeated.content == first.content
        conditional = client.get(path, headers={'If-None-Match': tag})
        assert conditional.status_code == 304 and conditional.content == b''

        # Older releases hashed sorted JSON while returning JSONResponse bytes.
        # If the order differs, the old validator must fetch the bytes once.
        canonical = json.dumps(first.json(), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        previous = '"' + hashlib.sha256(storage.encode() + b'\0' + canonical).hexdigest() + '"'
        upgraded = client.get(path, headers={'If-None-Match': previous})
        if canonical == first.content:
            assert previous == tag and upgraded.status_code == 304
        else:
            assert previous != tag
            assert upgraded.status_code == 200 and upgraded.content == first.content
        if kind == 'publication':
            assert canonical != first.content  # preserves metadata key order

        if kind == 'navigation':
            assert client.patch('/api/v3/feeds/' + feeds[0], json={'title': 'Changed feed'}).status_code == 200
        else:

            def change_title():
                store = app.state.host.require_store()
                with store.db:
                    store.db.execute('UPDATE publications SET title=%s WHERE id=%s', ('Changed publication', items[0]))

            client.portal.call(change_title)
        changed = client.get(path, headers={'If-None-Match': tag})
        assert changed.status_code == 200 and changed.headers['ETag'] != tag
        assert changed.content != first.content


def test_card_pages_support_cursor_etag_and_lost_cursor(tmp_path):
    feeds, _ = library(tmp_path, [5])
    with TestClient(traced_app(tmp_path), headers=HEADERS) as client:
        first = client.get('/api/v3/cards', params={'feed': feeds[0], 'limit': 2})
        assert first.status_code == 200
        page = first.json()
        assert len(page['items']) == 2
        assert page['total'] == 5
        assert first.headers['etag']
        assert (
            client.get(
                '/api/v3/cards', params={'feed': feeds[0], 'limit': 2}, headers={'If-None-Match': first.headers['etag']}
            ).status_code
            == 304
        )
        cursor = page['next_cursor']
        next_page = client.get('/api/v3/cards', params={'feed': feeds[0], 'limit': 2, 'cursor': cursor}).json()
        assert next_page['items'][0]['id'] == cursor
        assert not set(c['id'] for c in page['items']) & set(c['id'] for c in next_page['items'])
        assert client.post('/api/v3/cards/read', json={'ids': [cursor]}).status_code == 204
        fresh = client.get(
            '/api/v3/cards', params={'feed': feeds[0], 'limit': 2}, headers={'If-None-Match': first.headers['etag']}
        )
        assert fresh.status_code == 200 and fresh.json()['total'] == 4
        assert fresh.headers['etag'] != first.headers['etag']
        lost = client.get('/api/v3/cards', params={'feed': feeds[0], 'limit': 2, 'cursor': cursor})
        assert lost.status_code == 409
        assert lost.json()['code'] == 'cursor_expired'
        assert set(lost.json()) == {'code', 'message', 'details', 'diagnostic_id'}


def test_corrupt_source_url_becomes_placeholder_without_breaking_page(tmp_path):
    from tests.support.completion_library import library as seed

    seed(tmp_path, None, 3)
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        store = app.state.host.require_store()
        first = client.get('/api/v3/cards')
        identity = f'{1:032x}'
        previous = next(card for card in first.json()['items'] if card['id'] == identity)

        def damage():
            with store.db:
                store.db.execute("UPDATE publications SET url='javascript:alert(1)' WHERE id=%s", (identity,))

        client.portal.call(damage)
        response = client.get('/api/v3/cards', headers={'If-None-Match': first.headers['etag']})
        assert response.status_code == 200
        page = response.json()
        assert page['total'] == 3 and len(page['items']) == 3
        broken = next(card for card in page['items'] if card['id'] == identity)
        assert broken['title'] == 'Публикация недоступна'
        assert broken['source_url'] is None and broken['preview_url'] is None
        assert broken['published_at'] == previous['published_at']
