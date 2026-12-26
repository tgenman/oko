import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import configure_codex
from tests.support.models import summary_model
from tests.support.presence import presence
from tests.support.publication_pipeline import publication_root
from tests.support.publications import subtitle_text
from tests.support.reader import HEADERS, wait_for
from tests.support.v3 import TestClient as SchemaClient
from tests.support.youtube import CHANNEL, PNG, VIDEO, History, feed_xml, subscribe


@pytest.mark.parametrize('unread', [False, True], ids=['open', 'unread'])
def test_missing_captions_are_repaired_on_open_or_unread(tmp_path, unread):

    from tests.support.storage import database

    shift = [0]
    root = publication_root(tmp_path)
    calls = []

    class Captions:
        async def fetch(self, video):
            calls.append(video)
            return 'Recovered captions.'

    def response(request):
        return (
            httpx.Response(200, text=feed_xml())
            if request.url.path == '/feeds/videos.xml'
            else httpx.Response(200, content=PNG, headers={'content-type': 'image/png'})
        )

    with SchemaClient(
        create_app(
            root,
            token='test',
            wall_clock=lambda: time.time() + shift[0],
            clock=lambda: time.monotonic() + shift[0],
            api_only=True,
            rss_enabled=True,
            rss_transport=httpx.MockTransport(response),
            youtube_captions=Captions(),
            youtube_history=History([VIDEO]),
            codex_client=summary_model([]),
        ),
        headers=HEADERS,
    ) as client:
        configure_codex(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': True, 'prompt_filters': ''})
        subscribe(client)
        presence(client, 'reader')
        card = wait_for(
            client,
            lambda: next(
                (
                    c
                    for c in read_all_cards(client, '/api/v3/cards')
                    if client.get('/api/v3/publication/' + c['id']).json()['summarized_content'].get('points')
                ),
                None,
            ),
        )
        with database(root) as db:
            key = db.execute(
                "SELECT storage_key FROM media_files WHERE publication_id=%s AND resource_key='youtube:subtitles'",
                (card['id'],),
            ).fetchone()[0]
        if unread:
            assert client.post('/api/v3/cards/read', json={'ids': [card['id']]}).status_code == 204
        (root / key).unlink()
        shift[0] += 11
        if unread:
            assert client.post('/api/v3/cards/unread', json={'ids': [card['id']]}).status_code == 204
        else:
            client.get('/api/v3/publication/' + card['id'])
        wait_for(
            client,
            lambda: (
                len(calls) >= 2
                and subtitle_text(client, client.get('/api/v3/publication/' + card['id']).json())
                == 'Recovered captions.'
            ),
            timeout=30,
        )
        assert calls == [VIDEO, VIDEO]


def video(n):
    return f'v{n:010d}'


class HistoryFixture:
    def __init__(self):
        self.calls = []

    async def fetch(self, channel, count, state):
        self.calls.append((channel, count))
        return dict(
            entries=[dict(id=video(n), title=f'Video {n}') for n in range(60, max(0, 60 - count), -1)],
            complete=True,
            state={},
            error=None,
            requests=3,
        )


def reader(root, history, requests, rss=None):
    def reply(request):
        requests.append(str(request.url))
        if request.url.host == 'i.ytimg.com':
            return httpx.Response(200, content=PNG, headers={'content-type': 'image/png'})
        return httpx.Response(
            200, text=rss() if rss else '<feed xmlns="http://www.w3.org/2005/Atom"><title>Channel</title></feed>'
        )

    return TestClient(
        create_app(
            root,
            token='test',
            rss_enabled=True,
            lease=60,
            rss_transport=httpx.MockTransport(reply),
            youtube_history=history,
        ),
        headers=HEADERS,
    )


def wait_history(client, feed, predicate):
    for _ in range(300):
        value = client.get('/api/v3/settings/feed/' + feed).json()['feed']['history']
        if value and predicate(value):
            return value
        time.sleep(0.02)
    raise AssertionError(value)


def test_refresh_resumes_partial_history_error_and_collects_new_rss_publications(tmp_path):
    class Partial(HistoryFixture):
        async def fetch(self, channel, count, state):
            result = await super().fetch(channel, count, state)
            if count >= 8 and not state.get('checkpoint'):
                result.update(
                    entries=result['entries'][:3], complete=False, state={'checkpoint': 3}, error='YouTube unavailable'
                )
            return result

    history, requests = Partial(), []
    xml = ['<feed xmlns="http://www.w3.org/2005/Atom"><title>Channel</title></feed>']
    with reader(tmp_path, history, requests, lambda: xml[0]) as client:
        from tests.support.subscriptions import add_source

        presence(client, 'history')
        feed = add_source(
            client, f'https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL}', 'Channel', 'Без папки', count=8
        )['id']
        client.patch('/api/v3/settings/feed/' + feed, json={'theses': False})
        progress = wait_history(client, feed, lambda h: h['state'] == 'waiting')
        assert progress['progress']['available'] == 0 and progress['progress']['loaded'] == 0
        assert not progress['progress']['scan_complete']
        assert progress['progress']['discovery_problem']['message'] == 'YouTube unavailable'
        assert (
            client.post('/api/v3/feeds/' + feed + '/history', json={'mode': 'count', 'count': '9'}).status_code == 409
        )
        xml[0] = f"""<feed xmlns="http://www.w3.org/2005/Atom"><title>Channel</title>
        <entry><id>yt:video:{video(99)}</id><title>New arrival</title><link href="https://www.youtube.com/watch?v={video(99)}"/>
        <published>2026-10-13T12:00:00Z</published></entry></feed>"""
        client.post('/api/v3/collect')
        wait_history(client, feed, lambda h: h['state'] == 'complete')
        client.post('/api/v3/collect')  # New arrivals belong to the following serialized window.
        for _ in range(100):
            cards = read_all_cards(client, '/api/v3/cards')
            arrived = next((c for c in cards if c['title'] == 'New arrival'), None)
            if arrived and not arrived['loading']:
                break
            time.sleep(0.02)
        assert arrived and not arrived['loading']
        wait_history(client, feed, lambda h: h['state'] == 'complete')
        assert len(history.calls) == 3
    with reader(tmp_path, history, requests, lambda: xml[0]) as client:
        presence(client, 'history')
        time.sleep(0.15)
        assert len(history.calls) == 3
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': feed}).status_code == 200
        progress = wait_history(client, feed, lambda h: h['state'] == 'complete')
        assert progress['progress']['loaded'] == 8 and progress['progress']['available'] == 8
        assert len(history.calls) == 3
        assert len(read_all_cards(client, '/api/v3/cards')) == 9
        assert {c['title'] for c in read_all_cards(client, '/api/v3/cards')} >= {'Video 60', 'Video 59', 'Video 58'}


def test_stop_then_new_selection_retains_viewed_state_and_saved_materials(tmp_path):
    history, requests = HistoryFixture(), []
    with reader(tmp_path, history, requests) as client:
        from tests.support.subscriptions import add_sources

        url = f'https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL}'
        feed = add_sources(client, [(url, 'Channel', 'Без папки')]).json()['feeds'][0]['id']
        client.delete('/api/v3/feeds/' + feed + '/history')
        client.patch('/api/v3/settings/feed/' + feed, json={'theses': False})
        presence(client, 'history')
        assert (
            client.post('/api/v3/feeds/' + feed + '/history', json={'mode': 'count', 'count': '4'}).status_code == 200
        )
        wait_history(client, feed, lambda h: h['state'] == 'complete')
        cards = read_all_cards(client, '/api/v3/cards')
        # The first displayed card is now selected by timestamp and opaque ID;
        # explicitly view a video that the next two-item selection rediscovers.
        viewed = next(card for card in cards if card['source_url'].endswith(video(60)))
        assert client.post('/api/v3/materials/' + viewed['id'] + '/viewed').status_code == 200
        assert len(read_all_cards(client, '/api/v3/cards')) == 3
        assert client.delete('/api/v3/feeds/' + feed + '/history').json()['history']['state'] == 'cancelled'
        assert (
            client.post('/api/v3/feeds/' + feed + '/history', json={'mode': 'count', 'count': '2'}).status_code == 200
        )
        progress = wait_history(client, feed, lambda h: h['state'] == 'complete')
        assert progress['progress']['available'] == 2 and progress['progress']['viewed'] == 0
        restored = read_all_cards(client, '/api/v3/cards')
        assert len(restored) == 3
        assert {
            card['source_url'].split('=')[-1] for card in read_all_cards(client, '/api/v3/cards?show_read=true')
        } == {video(n) for n in range(57, 61)}
        assert next(
            card for card in read_all_cards(client, '/api/v3/cards?show_read=true') if card['id'] == viewed['id']
        )['viewed']
        assert [count for _, count in history.calls][-2:] == [1, 2]
