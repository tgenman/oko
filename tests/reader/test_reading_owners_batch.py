import httpx
import pytest
from fastapi.testclient import TestClient

from oko.storage.library import material_read
from oko.storage.snapshot import reading_snapshot
from oko.storage.transaction import read_snapshot, transaction
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import configure_codex
from tests.support.models import summary_model
from tests.support.presence import presence
from tests.support.publication_pipeline import publication_root
from tests.support.reader import HEADERS, wait_for
from tests.support.reading_cost import library, traced_app, tracing, wait_for_recovery
from tests.support.storage import Store
from tests.support.subscriptions import add_sources
from tests.support.v3 import TestClient as SchemaClient
from tests.support.youtube import CHANNEL, PNG, VIDEO, feed_xml


def seed(root):
    feeds, items = library(root, [1, 1, 1])
    store = Store(root, lambda _: None)
    try:
        owner, other, grandchild_owner = feeds
        item = items[0]
        with transaction(store.db):
            store.db.execute('UPDATE feeds SET public_ai=1 WHERE id=%s', (owner,))
            store.db.execute('UPDATE feeds SET public_ai=0 WHERE id=ANY(%s)', ([other, grandchild_owner],))
            for identity, feed in [
                ('first', other),
                ('no-owner', None),
                ('same-owner', owner),
                ('grandchild', grandchild_owner),
            ]:
                store.db.execute(
                    """INSERT INTO publications(id,url,platform,external_id,feed_id,title,content,status)
                    VALUES (%s,%s,'other_web',%s,%s,%s,%s::jsonb,'ready')""",
                    (
                        identity,
                        'https://fixture.test/' + identity,
                        identity,
                        feed,
                        identity,
                        '{"blocks":[],"extra":{}}',
                    ),
                )
            # Do not assume lexical or identity order equals the saved link order.
            for target in ('same-owner', 'no-owner', 'first'):
                store.db.execute(
                    'INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,%s)',
                    (item, target),
                )
            store.db.execute(
                "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES ('no-owner','grandchild')"
            )
        return feeds, item
    finally:
        store.db.close()


def test_owner_inputs_keep_direct_public_ai_and_link_order_without_duplicate_sql(tmp_path):
    feeds, item = seed(tmp_path)
    store = Store(tmp_path, lambda _: None)
    try:
        sql = []
        store.db.trace = sql.append
        try:
            with (
                read_snapshot(store.db),
                reading_snapshot(),
                material_read.material_inputs(store.db, {item, 'missing'}),
            ):
                value = material_read.current(store.db)
                assert value is not None
                assert value.owners[item] == set(feeds[:2])
                assert value.owners['missing'] == set()
                assert [child['id'] for child in value.children[item]] == ['same-owner', 'no-owner', 'first']
                assert store.inputs.live_settings(item)['public_ai'] is False
        finally:
            store.db.trace = None
        assert not any('SELECT id AS publication_id,feed_id FROM publications' in q for q in sql)
        assert not any('SELECT m.id AS reader_source' in q for q in sql)
        with transaction(store.db):
            store.db.execute('UPDATE feeds SET public_ai=1 WHERE id=%s', (feeds[1],))
        with read_snapshot(store.db), reading_snapshot(), material_read.material_inputs(store.db, {item}):
            assert store.inputs.live_settings(item)['public_ai'] is True
    finally:
        store.db.close()
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client, app)
        response = client.get('/api/v3/publication/' + item)
        assert response.status_code == 200, response.text
        assert [value['id'] for value in response.json()['linked_publications']] == ['same-owner', 'no-owner', 'first']
        assert not any('SELECT id AS publication_id,feed_id FROM publications' in q for q in app.state.last_sql)
        assert not any('SELECT m.id AS reader_source' in q for q in app.state.last_sql)
        unchanged = client.get('/api/v3/publication/' + item, headers={'If-None-Match': response.headers['ETag']})
        assert unchanged.status_code == 304


def test_owner_inputs_remain_bounded_across_400_item_batch(tmp_path):
    feeds, _ = seed(tmp_path)
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            store.db.execute(
                """INSERT INTO publications(id,url,platform,external_id,feed_id)
                SELECT 'batch-'||n,'https://fixture.test/batch/'||n,'other_web','batch-'||n,%s
                FROM generate_series(1,401) AS n""",
                (feeds[0],),
            )
        identities = {f'batch-{n}' for n in range(1, 402)}
        sql = []
        store.db.trace = sql.append
        try:
            with read_snapshot(store.db), reading_snapshot(), material_read.material_inputs(store.db, identities):
                value = material_read.current(store.db)
                assert value is not None
                assert len(value.owners) == 401
                assert all(owners == {feeds[0]} for owners in value.owners.values())
        finally:
            store.db.trace = None
        reads = [query for query in sql if query.lstrip().upper().startswith('SELECT')]
        assert len(reads) <= 10, reads
        assert sum('FROM publications i WHERE i.id = ANY' in query for query in reads) == 2
        assert sum('FROM publication_links l JOIN publications i' in query for query in reads) == 2
    finally:
        store.db.close()


@pytest.mark.parametrize('condition', ['viewed', 'deleted'])
def test_linked_owner_remains_in_public_ai_check_when_viewed_or_deleted(tmp_path, condition):
    feeds, item = seed(tmp_path)
    store = Store(tmp_path, lambda _: None)
    try:
        with transaction(store.db):
            if condition == 'viewed':
                store.db.execute("UPDATE publications SET viewed=true WHERE id='first'")
            else:
                store.db.execute('UPDATE feeds SET deleted=true WHERE id=%s', (feeds[1],))
        with read_snapshot(store.db), reading_snapshot(), material_read.material_inputs(store.db, {item}):
            value = material_read.current(store.db)
            assert value is not None
            previous = {
                row['feed_id']
                for row in store.db.execute(
                    """SELECT DISTINCT p.feed_id FROM publications p
                WHERE p.feed_id IS NOT NULL AND (p.id=%s OR p.id IN
                    (SELECT target_publication_id FROM publication_links WHERE source_publication_id=%s))""",
                    (item, item),
                )
            }
            assert value.owners[item] == previous == set(feeds[:2])
            assert store.inputs.live_settings(item)['public_ai'] is False
    finally:
        store.db.close()


@pytest.fixture
def shared(tmp_path):
    root = publication_root(tmp_path)

    def response(request):
        return (
            httpx.Response(
                200,
                text=feed_xml().replace(VIDEO, 'lmnopqrstuv')
                if any(value.endswith('c' * 22) for value in request.url.params.values())
                else feed_xml(),
            )
            if request.url.path == '/feeds/videos.xml'
            else httpx.Response(200, content=PNG, headers={'content-type': 'image/png'})
        )

    class Captions:
        async def fetch(self, video):
            return 'Shared captions'

    models = []
    with SchemaClient(
        create_app(
            root,
            token='test',
            api_only=True,
            rss_enabled=True,
            rss_transport=httpx.MockTransport(response),
            youtube_captions=Captions(),
            codex_client=summary_model(models),
        ),
        headers=HEADERS,
    ) as client:
        presence(client, 'reader')
        client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
        feeds = []
        for n, channel in enumerate((CHANNEL, 'UC' + 'b' * 22)):
            url = 'https://www.youtube.com/feeds/videos.xml?channel_id=' + channel
            result = add_sources(client, [(url, 'Feed ' + str(n), 'Folder ' + str(n))])
            assert result.status_code == 200, result.text
            feed = next(f for f in result.json()['feeds'] if url in f['original_urls'])
            feeds.append(feed)
            client.patch('/api/v3/feeds/' + feed['id'], json={'theses': False})
        wait_for(client, lambda: 'Publication ownership conflict' in client.get('/api/v3/status/details').text)
        yield client, feeds, root, models


def test_conflicting_feed_cannot_control_ai_or_inherit_the_video(shared):
    client, feeds, _, models = shared
    cards = read_all_cards(client, '/api/v3/cards')
    assert len(cards) == 1
    item = cards[0]['id']
    original = client.get('/api/v3/publication/' + item).json()
    owner = original['feed_id']
    other = next(feed['id'] for feed in feeds if feed['id'] != owner)
    assert [card['id'] for card in read_all_cards(client, '/api/v3/cards', params={'feed': owner})] == [item]
    assert read_all_cards(client, '/api/v3/cards', params={'feed': other}) == []
    details = client.get('/api/v3/status/details').text
    assert all(value in details for value in ('Publication ownership conflict', item, owner, other))
    assert sorted(feed['count'] for feed in client.get('/api/v3/reading-composition').json()['feeds']) == [0, 1]
    configure_codex(client)
    client.patch('/api/v3/feeds/' + other, json={'public_ai': False})
    client.patch('/api/v3/feeds/' + owner, json={'public_ai': True})
    client.patch('/api/v3/settings/feed/' + owner, json={'theses': True})
    wait_for(client, lambda: client.get('/api/v3/publication/' + item).json()['summarized_content'].get('points'))
    assert len(models) == 1
    original = wait_for(
        client,
        lambda: (
            m
            if (m := client.get('/api/v3/publication/' + item).json())
            and any(media['url'] is not None for media in m['media'])
            else None
        ),
    )
    assert original['feed_id'] == owner
    assert client.delete('/api/v3/feeds/' + owner).status_code == 200
    wait_for(
        client, lambda: not any(feed['id'] == owner for feed in client.get('/api/v3/subscriptions').json()['feeds'])
    )
    assert read_all_cards(client, '/api/v3/cards', params={'feed': other}) == []
    assert client.get('/api/v3/publication/' + item).status_code == 404


def test_link_cycle_and_files_remain_after_root_is_viewed(tmp_path):
    from tests.support.telegram_web import page

    root = publication_root(tmp_path)
    options = dict(
        token='test',
        api_only=True,
        rss_transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page([(11, 'Public post')]))),
    )
    with SchemaClient(create_app(root, **options), headers=HEADERS) as client:
        presence(client, 'reader')
        client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
        client.post(
            '/api/v3/telegram/connect',
            json=dict(source_locator='@fixture', folder='Inbox', initial_history={'mode': 'count', 'count': '1'}),
        )
        item = wait_for(client, lambda: next(iter(read_all_cards(client, '/api/v3/cards')), None))['id']
    # Synthetic pre-existing graph. New adapters only add direct article links;
    # Existing linked material remains saved after viewing.
    store = Store(root, lambda _: None)
    try:
        with store.db:
            for identity in ('cycle-a', 'cycle-b'):
                store.db.execute(
                    "INSERT INTO publications ( id , url , platform , external_id , discovered_at ) VALUES ( %s , %s , 'other_web' , %s , 1 )",
                    (identity, 'https://example.test/' + identity, 'https://example.test/' + identity),
                )
            store.db.executemany(
                'INSERT INTO publication_links VALUES ( %s , %s )',
                [(item, 'cycle-a'), ('cycle-a', 'cycle-b'), ('cycle-b', 'cycle-a')],
            )
            store.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status,storage_key) VALUES ('cycle-media','cycle-a','image','https://example.test/file','file','ready','media/cycle-a/file')"
            )
            store.db.execute("UPDATE publications SET media_ids='[\"cycle-media\"]' WHERE id='cycle-a'")
    finally:
        store.db.close()
    cached = root / 'media' / 'cycle-a' / 'file'
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b'Unneeded cycle data')
    with SchemaClient(create_app(root, **options), headers=HEADERS) as client:
        presence(client, 'reader')
        assert client.post('/api/v3/materials/' + item + '/viewed').status_code == 200
        assert cached.read_bytes() == b'Unneeded cycle data'
        assert client.get('/api/v3/publication/' + item).status_code == 200
