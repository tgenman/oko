import threading
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from oko.collection.contracts import DiscoveryResult, SourceObservation
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.filters import FilterSource, filter_model, setup_filters
from tests.support.reader import HEADERS, Clock, wait_for
from tests.support.subscriptions import configured_sources


def stamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat().replace('+00:00', 'Z')


def test_feed_title_folder_atomicity_noops_and_restart(tmp_path):
    configured_sources(
        tmp_path, [('https://one.test/feed', 'One', 'First'), ('https://two.test/feed', 'Two', 'Second')]
    )
    clock = [1800000000.0]
    app = lambda: create_app(tmp_path, token='test', api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app(), headers=HEADERS) as client:
        catalog = client.get('/api/v3/subscriptions').json()
        one, two = sorted(catalog['feeds'], key=lambda f: f['title'])
        feed = one['id']
        path = '/api/v3/settings/feed/' + feed
        activity = lambda: client.get(path).json()['activity']
        initial = activity()
        assert initial['created'] is not None and initial['unread'] == 0
        assert client.patch('/api/v3/feeds/' + feed, json={'title': 'One'}).status_code == 200
        assert activity()['modified'] == initial['modified']
        # All validation precedes any write, including title and Modified.
        bad = client.patch('/api/v3/feeds/' + feed, json={'title': 'New', 'folder_id': 'missing'})
        assert bad.status_code == 400
        assert client.get(path).json()['feed']['title'] == 'One'
        assert activity()['modified'] == initial['modified']
        for title in ('', '   ', 'a' * 201, None):
            assert client.patch('/api/v3/feeds/' + feed, json={'title': title}).status_code in (400, 422)
        assert client.patch(path, json={'originals': False}).status_code == 200
        clock[0] += 100
        reply = client.patch(
            '/api/v3/feeds/' + feed,
            json={'title': '  Renamed  ', 'folder_id': two['folder_id']},
        )
        assert reply.status_code == 200, reply.text
        assert reply.json()['title'] == 'Renamed'
        assert reply.json()['id'] == feed
        assert reply.json()['identity'] == one['identity']
        assert reply.json()['original_urls'] == one['original_urls']
        assert client.get(path).json()['effective']['originals']['value'] is False
        modified = activity()['modified']
        assert modified == stamp(clock[0])
        clock[0] += 100
        assert (
            client.patch('/api/v3/feeds/' + feed, json={'title': 'Renamed', 'folder_id': two['folder_id']}).status_code
            == 200
        )
        assert client.patch(path, json={'originals': False}).status_code == 200
        assert client.patch('/api/v3/settings/folder/' + two['folder_id'], json={'theses': True}).status_code == 200
        assert activity()['modified'] == modified
        assert client.patch(path, json={'originals': None}).status_code == 200
        assert activity()['modified'] == stamp(clock[0])
    with TestClient(app(), headers=HEADERS) as client:
        saved = client.get(path).json()
        assert saved['feed']['title'] == 'Renamed'
        assert saved['feed']['folder_id'] == two['folder_id']
        assert saved['activity']['created'] == initial['created']
        assert saved['activity']['modified'] == stamp(clock[0])


def test_unread_includes_hidden_and_viewed_dates_follow_actual_scope(tmp_path):
    clock = [1800000000.0]
    with TestClient(
        create_app(
            tmp_path, token='test', source=FilterSource(), codex_client=filter_model([]), wall_clock=lambda: clock[0]
        ),
        headers=HEADERS,
    ) as client:
        setup_filters(client)
        path = '/api/v3/settings/feed/fixture'
        activity = lambda: client.get(path).json()['activity']
        assert activity()['unread'] == 3
        assert activity()['created'] == stamp(clock[0])
        wait_for(client, lambda: len(read_all_cards(client, '/api/v3/cards')) == 2)
        card = read_all_cards(client, '/api/v3/cards')[0]
        clock[0] += 10
        assert client.get('/api/v3/publication/' + card['id']).status_code == 200
        assert activity()['marked_read'] is None
        assert client.post('/api/v3/materials/' + card['id'] + '/viewed').status_code == 200
        assert activity()['unread'] == 2
        marked = activity()['marked_read']
        assert marked == stamp(clock[0])
        clock[0] += 10
        assert client.post('/api/v3/materials/' + card['id'] + '/viewed').status_code == 200
        assert activity()['marked_read'] == marked
        preview = client.post('/api/v3/folders/fixture/completion/preview').json()
        assert client.post('/api/v3/folders/fixture/completion', json={'token': preview['token']}).status_code == 200
        assert activity()['unread'] == 0
        assert activity()['marked_read'] == stamp(clock[0])
    with TestClient(
        create_app(tmp_path, token='test', source=FilterSource(), api_only=True), headers=HEADERS
    ) as client:
        assert client.get(path).json()['activity']['marked_read'] == stamp(clock[0])


class CollectionProbe:
    changes = None

    def __init__(self):
        self.rounds = []
        self.condition = threading.Condition()

    async def discover(self, cursor):
        with self.condition:
            self.rounds.append(cursor)
            self.condition.notify_all()
        return DiscoveryResult((), str(len(self.rounds)), SourceObservation())

    async def fetch(self, publication):
        raise AssertionError('No publications in this scenario')

    def reached(self, count):
        with self.condition:
            assert self.condition.wait_for(lambda: len(self.rounds) == count, timeout=2), self.rounds

    def unchanged(self, count):
        with self.condition:
            assert not self.condition.wait_for(lambda: len(self.rounds) != count, timeout=0.12), self.rounds


def test_automatic_deadline_tracks_interval_changes_but_ignores_manual_collection(tmp_path):
    clock, source = Clock(), CollectionProbe()
    with TestClient(
        create_app(tmp_path, token='test', api_only=True, source=source, clock=clock), headers=HEADERS
    ) as client:
        source.reached(1)  # Existing initial collection.
        clock.now = 999  # 899 seconds after startup.
        source.unchanged(1)
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': 'fixture'}).status_code == 200
        source.reached(2)
        clock.now = 1000
        source.reached(3)  # Default 15 minutes; the manual command did not postpone it.
        clock.now = 1899
        source.unchanged(3)
        assert client.post('/api/v3/collect').status_code == 200
        source.reached(4)
        clock.now = 1900
        source.reached(5)

        path = '/api/v3/settings/oko/global'
        clock.now = 2500
        source.unchanged(5)
        assert client.patch(path, json={'feed_refresh_minutes': 20}).status_code == 200
        clock.now = 2800
        source.unchanged(5)  # The former 15-minute deadline was postponed.
        clock.now = 3100
        source.reached(6)
        clock.now = 3200
        assert client.patch(path, json={'feed_refresh_minutes': 1}).status_code == 200
        source.reached(7)  # Already overdue: 100 seconds since the last automatic round.
        assert client.patch(path, json={'feed_refresh_minutes': 2}).status_code == 200
        clock.now = 3319
        source.unchanged(7)
        clock.now = 3320
        source.reached(8)
        assert client.patch(path, json={'feed_refresh_minutes': None}).status_code == 200
        clock.now = 4219
        source.unchanged(8)
        clock.now = 4220
        source.reached(9)


SUBSCRIPTION_HEADERS = {'Authorization': 'Bearer test-token'}


def test_effective_fields_reset_and_feed_permissions_survive_restart(tmp_path: Path):
    configured_sources(tmp_path, [('https://source.test/example-feed', 'Saved', '3 Политика')])
    with TestClient(create_app(tmp_path, token='test-token'), headers=SUBSCRIPTION_HEADERS) as client:
        feed = client.get('/api/v3/subscriptions').json()['feeds'][0]
        folder = feed['folder_id']
        url = '/api/v3/settings/feed/' + feed['id']
        assert client.patch('/api/v3/settings/oko/global', json={'theses': True}).status_code == 200
        assert (
            client.patch(
                '/api/v3/settings/folder/' + folder, json={'prompt_theses': 'Только темы', 'originals': False}
            ).status_code
            == 200
        )
        result = client.patch(url, json={'prompt_filters': 'Без рекламы'}).json()
        assert result['effective']['theses'] == {'value': True, 'origin': {'scope': 'oko', 'owner': 'global'}}
        assert result['effective']['prompt_theses']['value'] == 'Только темы'
        assert result['effective']['originals']['origin']['scope'] == 'folder'
        assert result['effective']['prompt_filters']['value'] == 'Без рекламы'
        assert (
            client.patch(url, json={'prompt_theses': 'Коротко'}).json()['effective']['prompt_theses']['origin']['scope']
            == 'feed'
        )
        reset = client.patch(url, json={'prompt_theses': None}).json()
        assert reset['effective']['prompt_theses']['value'] == 'Только темы'
        assert reset['overrides'] == {'prompt_filters': 'Без рекламы'}
        patch = {'importance': 'high', 'public_ai': True}
        assert client.patch('/api/v3/feeds/' + feed['id'], json=patch).status_code == 200
        assert client.patch('/api/v3/feeds/' + feed['id'], json={'transport': 'telegram'}).status_code == 422
        assert client.patch(url, json={'importance': 'high'}).status_code == 422
        assert client.patch(url, json={'theses': 'yes'}).status_code == 422
        assert client.patch(url, json={'originals': 'wrong'}).status_code == 422
        assert client.patch('/api/v3/feeds/' + feed['id'], json={'folder_id': 'missing'}).status_code == 400
    with TestClient(create_app(tmp_path, token='test-token'), headers=SUBSCRIPTION_HEADERS) as client:
        restored = next(f for f in client.get('/api/v3/subscriptions').json()['feeds'] if f['id'] == feed['id'])
        for field, value in patch.items():
            assert restored[field] == value
        assert 'processor' not in client.get(url).json()['effective']
        assert client.get(url).json()['effective']['prompt_filters']['value'] == 'Без рекламы'
        assert client.get('/api/v3/settings/folder/' + folder).json()['effective']['prompt_filters']['value'] == ''


def test_theses_default_is_youtube_only_and_explicit_override_can_be_reset(tmp_path: Path):
    configured_sources(
        tmp_path,
        [
            ('https://source.test/feed', 'RSS', 'Папка'),
            ('https://www.youtube.com/feeds/videos.xml?channel_id=UCaaaaaaaaaaaaaaaaaaaaaa', 'YouTube', 'Папка'),
            ('https://source.test/example-feed', 'Telegram', 'Папка'),
        ],
    )
    with TestClient(create_app(tmp_path, token='test-token'), headers=SUBSCRIPTION_HEADERS) as client:
        result = client.get('/api/v3/subscriptions')
        assert result.status_code == 200
        feeds = result.json()['feeds']
        for feed in feeds:
            url = '/api/v3/settings/feed/' + feed['id']
            assert client.get(url).json()['effective']['theses'] == {
                'value': feed['kind'] == 'youtube',
                'origin': {'scope': 'default'},
            }
        url = '/api/v3/settings/feed/' + feeds[0]['id']
        assert client.patch(url, json={'theses': True}).json()['effective']['theses']['value'] is True
    with TestClient(create_app(tmp_path, token='test-token'), headers=SUBSCRIPTION_HEADERS) as client:
        assert client.get(url).json()['effective']['theses']['value'] is True
        assert client.patch(url, json={'theses': None}).json()['effective']['theses']['value'] is False
