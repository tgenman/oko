"""Manual refresh through the reader HTTP boundary and synthetic sources."""

import httpx

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.publications import summary
from tests.support.reader import wait_for
from tests.support.v3 import TestClient

HEADERS = {'Authorization': 'Bearer test'}


def test_folder_refresh_only_collects_its_feeds(tmp_path):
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
        response = client.post('/api/v3/collect', json={'scope': 'folder', 'folder_id': folder})
        assert response.status_code == 200, response.text
        wait_for(client, lambda: len(calls) >= 2)
        assert set(calls) == {'one.test', 'two.test'}
        assert client.post('/api/v3/collect', json={'scope': 'folder', 'folder_id': 'missing'}).status_code == 404


def test_refresh_retries_failed_theses_but_keeps_ready_results(tmp_path):
    import json

    from oko.processing.contracts import ProcessingError
    from tests.support.codex import CodexService, configure_codex
    from tests.support.synthetic_source import SyntheticSource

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
