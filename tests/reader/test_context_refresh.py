"""Manual refresh through the reader HTTP boundary and synthetic sources."""

from tests.support.publications import body_text, summary
from tests.support.cards import read_all_cards
import httpx
import pytest
from tests.support.app import create_app
from tests.support.v3 import TestClient
from tests.support.reader import wait_for

HEADERS = {'Authorization': 'Bearer test'}


def test_folder_refresh_only_collects_its_feeds_and_records_the_target(tmp_path):
    calls = []

    def reply(request):
        calls.append(request.url.host)
        return httpx.Response(200, text='<rss><channel><title>Fixture</title></channel></rss>')

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, rss_enabled=True, rss_transport=httpx.MockTransport(reply)),
        headers=HEADERS,
    ) as client:
        for host, folder in [('one.test', 'Science'), ('two.test', 'Science'), ('three.test', 'Other')]:
            checked = client.post('/api/v3/feeds/verify', json={'url': 'https://' + host + '/feed'}).json()
            result = client.post(
                '/api/v3/feeds',
                json={
                    'url': checked['candidate']['url'],
                    'verification': checked['verification'],
                    'title': host,
                    'folder': folder,
                },
            )
            assert result.status_code == 200, result.text
        wait_for(
            client,
            lambda: all(
                f['history']['state'] == 'complete' for f in client.get('/api/v3/subscriptions').json()['feeds']
            ),
        )
        folder = next(f['id'] for f in client.get('/api/v3/subscriptions').json()['folders'] if f['title'] == 'Science')
        calls.clear()
        response = client.post(
            '/api/v3/collect', json={'scope': 'folder', 'folder_id': folder}, headers={'X-Oko-Action': 'refresh-folder'}
        )
        assert response.status_code == 200, response.text
        wait_for(client, lambda: len(calls) >= 2)
        assert set(calls) == {'one.test', 'two.test'}
        assert client.get('/api/v3/commands/refresh-folder').json()['context'] == {
            'operation': 'collect',
            'target': {'scope': 'folder', 'folder_id': folder},
        }
        assert client.post('/api/v3/collect', json={'scope': 'folder', 'folder_id': 'missing'}).status_code == 404


def test_refresh_preserves_successfully_collected_copy_without_recollecting(tmp_path):
    import time
    from collections import Counter
    from tests.support.synthetic_source import SyntheticSource
    from oko.collection.contracts import DiscoveryResult, SourceUnavailable, SourceError
    from tests.support.source import publication
    from tests.support.synthetic_material import material as Material

    class Source(SyntheticSource):
        def __init__(self):
            self.calls = Counter()
            self.cursors = []

        async def discover(self, cursor):
            self.cursors.append(cursor)
            return DiscoveryResult(
                tuple(publication('https://fixture.test/' + str(i), 1800000000) for i in range(1, 3))
                if cursor is None
                else (),
                '2',
            )

        async def fetch(self, publication):
            self.calls[publication.url.rstrip('/').rsplit('/', 1)[-1]] += 1
            if publication.url.rstrip('/').rsplit('/', 1)[-1] == '2' and self.calls['2'] > 2:
                raise SourceError('Still unavailable', delay=0.03)
            if publication.url.rstrip('/').rsplit('/', 1)[-1] == '2' and self.calls['2'] > 1:
                raise SourceUnavailable()
            return Material('Item ' + publication.url.rstrip('/').rsplit('/', 1)[-1], 'Saved copy')

    source = Source()
    with TestClient(create_app(tmp_path, token='test', api_only=True, source=source), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
        cards = wait_for(
            client,
            lambda: (
                cards
                if len(cards := read_all_cards(client, '/api/v3/cards')) == 2 and all(not c['loading'] for c in cards)
                else None
            ),
        )
        copies = {c['id']: body_text(client.get('/api/v3/publication/' + c['id']).json()) for c in cards}
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': 'fixture'}).status_code == 200
        wait_for(client, lambda: source.cursors == [None, '2'])
        time.sleep(0.12)
        assert source.calls == {'1': 1, '2': 1}
        assert source.cursors == [None, '2']
        for item, text in copies.items():
            assert body_text(client.get('/api/v3/publication/' + item).json()) == text
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': 'fixture'}).status_code == 200
        time.sleep(0.12)
        assert source.calls == {'1': 1, '2': 1}


def test_refresh_retries_failed_theses_but_keeps_ready_results(tmp_path):
    import json
    from tests.support.synthetic_source import SyntheticSource
    from oko.processing.contracts import ProcessingError
    from tests.support.codex import CodexService, configure_codex

    class Model(CodexService):
        failed = True
        calls = []

        async def complete(self, prompt, schema, directory, choice):
            item = json.loads(prompt.split('\n', 1)[1])['sources'][0]['id']
            self.calls.append(item)
            if self.failed and len(set(self.calls)) == 1:
                raise ProcessingError('Temporary model failure')
            return await super().complete(prompt, schema, directory, choice)

    model = Model()
    with TestClient(
        create_app(tmp_path, token='test', api_only=True, source=SyntheticSource(), codex_client=model), headers=HEADERS
    ) as client:
        configure_codex(client)
        assert client.patch('/api/v3/feeds/fixture', json={'public_ai': True}).status_code == 200
        client.patch('/api/v3/settings/oko/global', json={'theses': True, 'prompt_filters': ''})
        cards = wait_for(client, lambda: c if len(c := read_all_cards(client, '/api/v3/cards')) == 3 else None)
        wait_for(client, lambda: len(set(model.calls)) == 3)
        wait_for(
            client,
            lambda: sum(summary(client.get('/api/v3/publication/' + c['id']).json()) is not None for c in cards) == 2,
        )
        old = list(model.calls)
        model.failed = False
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': 'fixture'}).status_code == 200
        wait_for(
            client, lambda: all(summary(client.get('/api/v3/publication/' + c['id']).json()) is not None for c in cards)
        )
        assert len(model.calls) == len(old) + 1
        assert model.calls[-1] == old[0]


def test_refresh_keeps_forced_source_wait_but_advances_ordinary_retries(tmp_path):
    from tests.support.synthetic_source import SyntheticSource
    from oko.collection.contracts import DiscoveryResult, SourceError
    from tests.support.source import publication
    from tests.support.reader import Clock
    from collections import Counter

    class Source(SyntheticSource):
        calls = Counter()

        async def discover(self, cursor):
            return DiscoveryResult(
                tuple(publication('https://fixture.test/' + str(i), 1800000000) for i in (1, 2))
                if cursor is None
                else (),
                '2',
            )

        async def fetch(self, p):
            self.calls[p.url.rstrip('/').rsplit('/', 1)[-1]] += 1
            if self.calls[p.url.rstrip('/').rsplit('/', 1)[-1]] == 1:
                error = SourceError(
                    'Wait for source' if p.url.rstrip('/').rsplit('/', 1)[-1] == '1' else 'Network error',
                    delay=30,
                    code='source-unavailable',
                )
                if p.url.rstrip('/').rsplit('/', 1)[-1] == '1':
                    from oko.collection.adapters import AdapterIssue, AdapterErrorKind
                    from datetime import datetime, timezone, timedelta

                    error.adapter_issue = AdapterIssue(
                        'source-wait',
                        error.label,
                        AdapterErrorKind.source_wait,
                        scope='fixture:source',
                        retry_at=datetime.now(timezone.utc) + timedelta(seconds=30),
                    )
                raise error
            return await super().fetch(p)

    clock, source = Clock(), Source()
    with TestClient(
        create_app(tmp_path, token='test', api_only=True, source=source, clock=clock), headers=HEADERS
    ) as client:
        wait_for(client, lambda: source.calls == {'1': 1, '2': 1})
        wait_for(
            client,
            lambda: any(
                p['message'] == 'Network error'
                for p in client.get('/api/v3/status/details').json()['problems']['current']
            ),
        )
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': 'fixture'}).status_code == 200
        wait_for(client, lambda: source.calls['2'] == 2)
        assert source.calls['1'] == 1
        status = client.get('/api/v3/status/details').json()
        assert any(w['phase'] == 'waiting' and w['retry_at'] for w in status['work'])
        clock.now += 61
        wait_for(client, lambda: source.calls['1'] == 2)
