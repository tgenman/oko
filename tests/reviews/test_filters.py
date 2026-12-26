from tests.support.codex import CodexService
from tests.support.publications import body_text, summary, filter_result, filter_state, reasons
from tests.support.cards import read_publications_for_cards

from tests.support.presence import presence
from tests.support.filters import FilterSource, filter_model, setup_filters
import json
from pathlib import Path
from fastapi.testclient import TestClient
from tests.support.app import create_app
from tests.support.storage import database
from tests.support.reader import HEADERS, wait_for


def test_hidden_ads_and_clean_view_preserve_original_and_restore_same_version(tmp_path: Path):
    calls = []
    options = dict(source=FilterSource(), token='test', codex_client=filter_model(calls))
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        setup_filters(client)
        cards = wait_for(
            client,
            lambda: (
                c
                if len(c := read_publications_for_cards(client, '/api/v3/cards')) == 2
                and all(filter_state(x) == 'ready' for x in c)
                else None
            ),
        )
        all_cards = read_publications_for_cards(client, '/api/v3/cards?show_hidden=true')
        assert len(all_cards) == 3
        hidden = next(c for c in all_cards if filter_result(c)['hidden'])
        assert filter_result(hidden)['reason'] == 'Реклама'
        mixed = next(c for c in cards if c['source_url'].endswith('/1'))
        material = client.get('/api/v3/publication/' + mixed['id']).json()
        assert (
            '\n\n'.join(
                block['text']
                for block in material['filtered_content']['blocks']
                if block['type'] == 'text' and block['role'] == 'body'
            )
            == 'Открылась библиотека. '
        )
        assert body_text(material) == 'Открылась библиотека. Реклама: купите курс.'
        assert sum(f['count'] for f in client.get('/api/v3/folders').json()) == 2
        assert client.post('/api/v3/materials/' + hidden['id'] + '/filter/restore').status_code == 404
        client.patch('/api/v3/settings/oko/global', json={'prompt_filters': 'Ещё раз убирай рекламу.'})
        wait_for(
            client,
            lambda: all(filter_state(c) == 'ready' for c in read_publications_for_cards(client, '/api/v3/cards')),
        )
        assert len(read_publications_for_cards(client, '/api/v3/cards')) == 2
        assert 'restored' not in filter_result(client.get('/api/v3/publication/' + hidden['id']).json())
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert len(read_publications_for_cards(client, '/api/v3/cards')) == 2
        assert 'restored' not in filter_result(client.get('/api/v3/publication/' + hidden['id']).json())
        client.post('/api/v3/materials/' + hidden['id'] + '/viewed')
        assert filter_result(client.get('/api/v3/publication/' + hidden['id']).json())['hidden']


def test_theses_receive_clean_text_and_hidden_material_is_not_summarized(tmp_path):
    calls = []
    with TestClient(
        create_app(tmp_path, source=FilterSource(), token='test', codex_client=filter_model(calls, theses=True)),
        headers=HEADERS,
    ) as client:
        setup_filters(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        wait_for(client, lambda: all(summary(c) for c in read_publications_for_cards(client, '/api/v3/cards')))
        inputs = [r for r in calls]
        texts = {p['sources'][0]['text'] for p in inputs if p['operation'] == 'theses'}
        assert texts == {'Открылась библиотека. ', 'Изменён закон о выборах.'}


def test_unknown_filter_fragment_is_error_and_forbidden_ai_sends_nothing(tmp_path):
    calls = []

    def reply(request):
        calls.append(request)
        return dict(hidden=False, reason='Реклама', removed=['несуществующий текст'])

    with TestClient(
        create_app(tmp_path, source=FilterSource(), token='test', codex_client=CodexService(reply)),
        headers=HEADERS,
    ) as client:
        setup_filters(client)
        item = read_publications_for_cards(client, '/api/v3/cards')[0]['id']
        material = wait_for(
            client,
            lambda: (
                m
                if 'отсутствующий фрагмент'
                in ' '.join(reasons(m := client.get('/api/v3/publication/' + item).json(), 'filter'))
                else None
            ),
        )
        assert filter_result(material) is None and body_text(material)
        assert len(read_publications_for_cards(client, '/api/v3/cards')) == 3
        sent = len(calls)
        client.patch('/api/v3/feeds/fixture', json={'public_ai': False})
        assert client.post('/api/v3/materials/' + item + '/filter/retry').status_code == 200
        material = wait_for(
            client,
            lambda: (
                m
                if 'Запрещена публичная'
                in ' '.join(reasons(m := client.get('/api/v3/publication/' + item).json(), 'filter'))
                else None
            ),
        )
        assert filter_state(material) == 'error'
        assert len(calls) == sent


def test_view_then_stop_rejects_cancel_resistant_late_filter_reply(tmp_path):
    import asyncio
    import threading
    import time

    class HeldFilter:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
            self.native = filter_model([])

        async def __call__(self, request):
            self.started.set()
            while not self.release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass
            return self.native.handler(request)

    held = HeldFilter()
    with TestClient(
        create_app(tmp_path, source=FilterSource(), token='test', codex_client=CodexService(held)), headers=HEADERS
    ) as client:
        setup_filters(client)
        assert held.started.wait(2)
        # First item is wholly advertising; the late answer would hide it.
        item = next(
            c['id'] for c in read_publications_for_cards(client, '/api/v3/cards') if c['source_url'].endswith('/0')
        )
        client.post('/api/v3/materials/' + item + '/viewed')
        client.post('/api/v3/stop')
        held.release.set()
        time.sleep(0.15)
    # Check the stopped library: a new start may lawfully filter this item again.
    with database(tmp_path) as db:
        assert db.execute('SELECT filtered_content FROM publications WHERE id=%s', (item,)).fetchone()[0] == '{}'
    with TestClient(
        create_app(tmp_path, source=FilterSource(), token='test', codex_client=filter_model([])), headers=HEADERS
    ) as client:
        presence(client, 'reader')
        wait_for(
            client,
            lambda: all(filter_state(c) == 'ready' for c in read_publications_for_cards(client, '/api/v3/cards')),
        )
        assert len(read_publications_for_cards(client, '/api/v3/cards?show_hidden=true')) == 2


def test_codex_filters_require_permission_and_use_filter_schema(tmp_path):
    from tests.support.codex import CodexService, configure_codex

    class FilterCodex(CodexService):
        async def complete(self, prompt, schema, directory, choice):
            self.inputs.append(prompt)
            task = json.loads(prompt.split('\n', 1)[1])
            assert task['operation'] == 'filter'
            assert set(schema['properties']) == {'hidden', 'reason', 'removed'}
            return json.dumps(dict(hidden=True, reason='Реклама', removed=[]))

    service = FilterCodex()
    with TestClient(
        create_app(tmp_path, source=FilterSource(), token='test', codex_client=service), headers=HEADERS
    ) as client:
        configure_codex(client)
        setup_filters(client, permit=False)
        item = read_publications_for_cards(client, '/api/v3/cards')[0]['id']
        assert client.post('/api/v3/materials/' + item + '/filter/retry').status_code == 200
        wait_for(
            client,
            lambda: any(
                'Запрещена публичная' in reason
                for reason in reasons(client.get('/api/v3/publication/' + item).json(), 'filter')
            ),
        )
        assert service.inputs == []
        client.patch('/api/v3/feeds/fixture', json={'public_ai': True})
        wait_for(
            client,
            lambda: (result := filter_result(client.get('/api/v3/publication/' + item).json())) and result['hidden'],
        )
        tasks = [json.loads(prompt.split('\n', 1)[1]) for prompt in service.inputs]
        matching = [task for task in tasks if any(source['id'] == item for source in task['sources'])]
        assert len(matching) == 1
