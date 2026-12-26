import asyncio

import pytest
from fastapi.testclient import TestClient

from oko.processing.contracts import ProcessingError
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import CodexService, Models, configuration
from tests.support.presence import presence
from tests.support.publications import summary
from tests.support.reader import HEADERS
from tests.support.v3 import TestClient as SchemaClient


def test_codex_choices_survive_invalid_edits_catalog_failure_and_restart(tmp_path):
    class Broken(Models):
        failed = False

        async def catalog(self):
            if self.failed:
                raise ProcessingError('Каталог недоступен')
            return await super().catalog()

    service = Broken()
    with TestClient(create_app(tmp_path, token='test', codex_client=service), headers=HEADERS) as client:
        presence(client, 'reader')
        assert client.get('/api/v3/processors/codex/models').json()['models'][0]['model'] == 'test-small'
        initial = configuration()
        initial['filter'] = dict(model='test-large', reasoning_effort='high', fast=False)
        assert client.put('/api/v3/processors/codex', json=initial).status_code == 200
        for model, effort, fast in [
            ('unknown', 'low', False),
            ('test-large', 'low', False),
            ('test-large', 'high', True),
        ]:
            assert client.put('/api/v3/processors/codex', json=configuration(model, effort, fast)).status_code == 400
            assert client.get('/api/v3/processors/codex').json()['configuration'] == initial
        service.failed = True
        assert client.get('/api/v3/processors/codex/models').status_code == 503
        assert client.put('/api/v3/processors/codex', json=configuration('test-large', 'high')).status_code == 503
        assert client.get('/api/v3/processors/codex').json()['configuration'] == initial
    with TestClient(create_app(tmp_path, token='test', codex_client=Models()), headers=HEADERS) as client:
        assert client.get('/api/v3/processors/codex').json()['configuration'] == initial


def load_materials(client):
    from tests.support.reader import wait_for

    client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
    presence(client, 'reader')
    cards = wait_for(
        client,
        lambda: (
            cards
            if len(cards := read_all_cards(client, '/api/v3/cards')) == 3 and all(not c['loading'] for c in cards)
            else None
        ),
    )
    return cards[0]['id']


def test_delayed_theses_finish_with_old_choice_after_settings_save(tmp_path):
    import json
    import threading

    from tests.support.reader import wait_for
    from tests.support.synthetic_source import SyntheticSource

    entered, released = threading.Event(), threading.Event()
    entered_items = []

    class Held(Models):
        async def complete(self, prompt, schema, directory, choice):
            self.inputs.append(choice.model)
            entered_items.append(json.loads(prompt.split('\n', 1)[1])['sources'][0]['id'])
            entered.set()
            while not released.is_set():
                await asyncio.sleep(0.01)
            source = json.loads(prompt.split('\n', 1)[1])['sources'][0]
            return json.dumps(
                {'points': [{'text': choice.model, 'sources': [{'id': source['id'], 'url': source['url']}]}]}
            )

    service = Held()
    with TestClient(
        create_app(tmp_path, token='test', source=SyntheticSource(), codex_client=service), headers=HEADERS
    ) as client:
        item = load_materials(client)
        client.put('/api/v3/processors/codex', json=configuration())
        client.patch('/api/v3/feeds/fixture', json={'public_ai': True})
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        assert entered.wait(2)
        item = entered_items[0]  # Assert provenance for the request actually held by the fixture.
        try:
            assert client.put('/api/v3/processors/codex', json=configuration('test-large', 'high')).status_code == 200
        finally:
            released.set()
        material = wait_for(
            client, lambda: m if summary(m := client.get('/api/v3/publication/' + item).json()) else None
        )
        assert material['processing_metadata']['summary']['model'] == 'test-small'
        wait_for(
            client,
            lambda: all(
                summary(client.get('/api/v3/publication/' + c['id']).json())
                for c in read_all_cards(client, '/api/v3/cards')
            ),
        )
        assert service.inputs[0] == 'test-small' and service.inputs[1:] == ['test-large', 'test-large']


CONFIGURATION = {
    name: {'model': 'synthetic', 'reasoning_effort': 'low', 'fast': False} for name in ('filter', 'theses')
}
OPERATIONS = [
    ('GET', '/api/v3/processors/codex', None),
    ('GET', '/api/v3/processors/codex/models', None),
    ('PUT', '/api/v3/processors/codex', CONFIGURATION),
    ('POST', '/api/v3/processors/codex/check', None),
]


@pytest.mark.parametrize('method,path,body', [OPERATIONS[1], OPERATIONS[2]])
def test_catalog_failure_has_processor_error_and_preserves_configuration(tmp_path, method, path, body):
    class Unavailable(CodexService):
        async def catalog(self):
            raise ProcessingError('Synthetic catalog unavailable')

    with SchemaClient(
        create_app(tmp_path, token='test', api_only=True, codex_client=Unavailable()), headers=HEADERS
    ) as client:
        before = client.get('/api/v3/processors/codex').json()
        response = client.request(method, path, **({'json': body} if body else {}))
        assert response.status_code == 503
        assert response.json()['code'] == 'processor_unavailable'
        assert client.get('/api/v3/processors/codex').json() == before


def test_interrupted_codex_check_has_processor_error(tmp_path):
    class Interrupted(CodexService):
        async def check(self):
            raise asyncio.CancelledError()

    with SchemaClient(
        create_app(tmp_path, token='test', api_only=True, codex_client=Interrupted()), headers=HEADERS
    ) as client:
        before = client.get('/api/v3/processors/codex').json()
        response = client.post('/api/v3/processors/codex/check')
        assert response.status_code == 503
        assert response.json()['code'] == 'processor_unavailable'
        assert client.get('/api/v3/processors/codex').json() == before
