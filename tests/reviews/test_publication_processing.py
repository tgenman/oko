"""Latest-publication processing through real HTTP and synthetic source/model."""

import json
import time

import httpx
import pytest

from oko.processing.contracts import ProcessingError
from tests.support.app import create_app
from tests.support.cards import read_publications_for_cards
from tests.support.codex import CodexService, allow_codex, configure_codex
from tests.support.presence import presence
from tests.support.publication_pipeline import publication_root
from tests.support.publications import filter_result, filter_state, reasons, summary
from tests.support.reader import HEADERS, wait_for
from tests.support.storage import database
from tests.support.telegram import configure_fast_web, settled
from tests.support.telegram_web import page
from tests.support.v3 import TestClient


def coordinated_model(calls):
    def respond(task):
        calls.append(task)
        sources = task['sources']
        if task['operation'] == 'filter':
            text = sources[0]['text']
            result = dict(
                hidden=text.startswith('Реклама:'),
                reason='Реклама' if 'Реклама:' in text else '',
                removed=['Реклама: купите курс.'] if text.startswith('Открылась') else [],
            )
        else:
            result = dict(
                points=[dict(text=sources[0]['text'], sources=[dict(id=sources[0]['id'], url=sources[0]['url'])])]
            )
        return result

    return CodexService(respond)


def stored(root, item):
    with database(root) as db:
        row = dict(db.execute('SELECT * FROM publications WHERE id = %s', (item,)).fetchone())
    for key in ('filtered_content', 'summarized_content', 'processing_metadata'):
        row[key] = json.loads(row[key])
    return row


def setup(client):
    configure_fast_web(client)
    client.patch(
        '/api/v3/settings/oko/global',
        json={'theses': True, 'prompt_filters': 'Убери рекламу.'},
    )
    presence(client, 'reader')
    connected = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox'))
    assert connected.status_code == 200, connected.text
    allow_codex(client, connected.json()['feed_id'])


def test_confirmed_empty_input_completes_without_model(tmp_path):
    root = publication_root(tmp_path)
    calls = []
    text = ['']
    photo = (
        '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/image.jpg\')"></a>'
    )

    def source(request):
        return (
            httpx.Response(200, content=b'photo', headers={'content-type': 'image/jpeg'})
            if request.url.host == 'cdn.example'
            else httpx.Response(200, text=page([(11, text[0] + photo)]))
        )

    with TestClient(
        create_app(
            root,
            token='test',
            api_only=True,
            rss_transport=httpx.MockTransport(source),
            codex_client=coordinated_model(calls),
        ),
        headers=HEADERS,
    ) as client:
        setup(client)
        item = settled(client, timeout=15)[0]['id']
        wait_for(client, lambda: summary(client.get('/api/v3/publication/' + item).json()))
        row = stored(root, item)
        assert row['status'] == 'ready'
        assert row['summarized_content'] == {'points': []}
        assert row['filtered_content']['blocks'] == [] and row['filtered_content']['removed'] == []
        assert row['processing_metadata']['filter']['reason'] == 'no_input'
        assert row['processing_metadata']['summary']['reason'] == 'no_input'
        for stage in ('filter', 'summary'):
            metadata = row['processing_metadata'][stage]
            assert metadata['prompt'] is None and metadata['processor'] is None and metadata['model'] is None
            assert metadata['parameters'] == {} and metadata['completed_at']
        assert calls == []

        accepted = row['processing_metadata']
    with TestClient(
        create_app(
            root,
            token='test',
            api_only=True,
            rss_transport=httpx.MockTransport(source),
            codex_client=coordinated_model(calls),
        ),
        headers=HEADERS,
    ) as client:
        client.post('/api/v3/collect')
        settled(client, timeout=15)
        assert stored(root, item)['processing_metadata'] == accepted
        assert calls == []
        text[0] = 'Text appeared'
        client.post('/api/v3/materials/' + item + '/retry')
        assert summary(client.get('/api/v3/publication/' + item).json())['points'] == []
        assert stored(root, item)['processing_metadata'] == accepted
        assert calls == []


def test_running_filter_finishes_with_its_settings_and_summary_uses_new_settings(tmp_path):
    import asyncio
    import threading

    root = publication_root(tmp_path)
    calls = []
    started, release = threading.Event(), threading.Event()
    native = coordinated_model(calls)

    async def model(request):
        task = request
        if task['operation'] == 'filter':
            calls.append(task)
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            return dict(hidden=False, reason='Old rule', removed=[])
        return native.handler(request)

    source = httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Useful text')])))
    with TestClient(
        create_app(root, token='test', api_only=True, rss_transport=source, codex_client=CodexService(model)),
        headers=HEADERS,
    ) as client:
        try:
            setup(client)
            assert started.wait(10)
            client.patch(
                '/api/v3/settings/oko/global',
                json={'prompt_filters': 'Keep the text.', 'prompt_theses': 'New summary rule.'},
            )
            release.set()
            card = wait_for(
                client,
                lambda: next((c for c in read_publications_for_cards(client, '/api/v3/cards') if summary(c)), None),
            )
            assert filter_result(card)['reason'] == 'Old rule'
            assert [c['prompt'] for c in calls if c['operation'] == 'filter'] == ['Убери рекламу.']
            assert [c['prompt'] for c in calls if c['operation'] == 'theses'] == ['New summary rule.']
            accepted = stored(root, card['id'])['processing_metadata']
            assert accepted['filter']['prompt'] == 'Убери рекламу.'
            assert accepted['summary']['prompt'] == 'New summary rule.'
        finally:
            release.set()


@pytest.mark.parametrize('theses', [True, False])
def test_permission_revoked_during_check_does_not_transfer_canonical_source(tmp_path, theses):
    import asyncio
    import threading

    root = publication_root(tmp_path)
    started, release = threading.Event(), threading.Event()
    calls = []
    native = coordinated_model(calls)

    async def check():
        started.set()
        while not release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                if not theses:
                    raise

    async def model(request):
        return native.handler(request)

    source = httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Private canonical source')])))
    with TestClient(
        create_app(
            root, token='test', api_only=True, rss_transport=source, codex_client=CodexService(model, check=check)
        ),
        headers=HEADERS,
    ) as client:
        try:
            configure_fast_web(client)
            client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
            feed = client.post('/api/v3/telegram/connect', json=dict(source_locator='@fixture', folder='Inbox')).json()[
                'feed_id'
            ]
            card = wait_for(
                client,
                lambda: next(
                    (
                        c
                        for c in read_publications_for_cards(client, '/api/v3/cards')
                        if c['content'].get('blocks') is not None
                    ),
                    None,
                ),
            )
            item = card['id']
            client.patch('/api/v3/feeds/' + feed, json={'public_ai': True})
            configure_codex(client)
            client.patch(
                '/api/v3/settings/oko/global',
                json={'theses': theses, 'prompt_filters': 'Filter'},
            )
            assert started.wait(3)
            client.patch('/api/v3/feeds/' + feed, json={'public_ai': False})
            release.set()
            wait_for(
                client,
                lambda: any(
                    w.get('reason') == 'public_ai_not_allowed'
                    for w in client.get('/api/v3/status/details').json()['work']
                ),
            )
            assert calls == []
            assert client.get('/api/v3/status/details').json()['problems']['current'] == []
            assert all(summary(c) is None for c in read_publications_for_cards(client, '/api/v3/cards'))
            item = read_publications_for_cards(client, '/api/v3/cards')[0]['id']
            assert stored(root, item)['filtered_content'] == {}
            assert stored(root, item)['summarized_content'] == {}
        finally:
            release.set()


def test_disabling_stages_preserves_results_and_reenable_reuses_them(tmp_path):
    root = publication_root(tmp_path)
    calls = []
    source = httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Useful text')])))
    with TestClient(
        create_app(root, token='test', api_only=True, rss_transport=source, codex_client=coordinated_model(calls)),
        headers=HEADERS,
    ) as client:
        setup(client)
        card = wait_for(
            client, lambda: next((c for c in read_publications_for_cards(client, '/api/v3/cards') if summary(c)), None)
        )
        metadata = stored(root, card['id'])['processing_metadata']
        for stage, operation in [('filter', 'filter'), ('summary', 'theses')]:
            accepted = metadata[stage]
            request = next(call for call in calls if call['operation'] == operation)
            assert accepted['prompt'] == request['prompt']
            assert accepted['processor'] == 'codex' and accepted['model'] == 'synthetic'
            assert accepted['parameters'] and accepted['completed_at'] and accepted['input_hash']
            import hashlib

            expected = hashlib.sha256(
                json.dumps(request['sources'], sort_keys=True, ensure_ascii=False).encode('utf-8')
            ).hexdigest()
            assert accepted['input_hash'] == expected
            with database(root) as db:
                snapshot = db.execute(
                    'SELECT input_snapshot FROM jobs WHERE item=%s AND kind=%s', (card['id'], operation)
                ).fetchone()[0]
            assert snapshot['input_hash'] == expected and 'signature' not in snapshot
            assert 'signature' not in accepted and 'settings_hash' not in accepted
        assert '_pass' not in metadata
        item, feed = card['id'], card['feed_id']
        accepted = stored(root, item)
        count = len(calls)
        response = client.patch('/api/v3/settings/feed/' + feed, json={'filter_enabled': False, 'theses': False})
        assert response.status_code == 200, response.text
        disabled = client.get('/api/v3/publication/' + item).json()
        assert filter_result(disabled) is not None
        assert summary(disabled) == summary(card)
        row = stored(root, item)
        assert row['filtered_content'] == accepted['filtered_content']
        assert row['summarized_content'] == accepted['summarized_content']
        response = client.patch('/api/v3/settings/feed/' + feed, json={'filter_enabled': True, 'theses': True})
        assert response.status_code == 200, response.text
        assert summary(client.get('/api/v3/publication/' + item).json()) == summary(card)
        time.sleep(0.2)
        assert len(calls) == count


@pytest.mark.parametrize('stage', ['filter', 'theses'])
def test_processing_retry_exposes_running_job_and_preserves_accepted_result(tmp_path, stage):
    import asyncio
    import threading

    root = publication_root(tmp_path)
    entered, release = threading.Event(), threading.Event()
    hold = [False]
    calls = []
    native = coordinated_model(calls)

    async def model(request):
        if hold[0]:
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            if stage == 'filter':
                raise ProcessingError('Synthetic failure')
        return native.handler(request)

    source = httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Useful text')])))
    with TestClient(
        create_app(root, token='test', api_only=True, rss_transport=source, codex_client=CodexService(model)),
        headers=HEADERS,
    ) as client:
        try:
            setup(client)
            card = wait_for(
                client,
                lambda: next((c for c in read_publications_for_cards(client, '/api/v3/cards') if summary(c)), None),
            )
            item = card['id']
            accepted = client.get('/api/v3/publication/' + item).json()
            previous = filter_result(accepted)
            hold[0] = True
            assert client.post('/api/v3/materials/' + item + '/' + stage + '/retry').status_code == 200
            assert entered.wait(10)
            current = client.get('/api/v3/publication/' + item).json()
            assert any(
                job['operation'] == stage and job['object_id'] == item and job['status'] == 'running'
                for job in current['jobs']
            )
            assert current['summarized_content'] == accepted['summarized_content']
            assert '_reader' not in str(current['filtered_content'])
            assert filter_result(current) == previous
            if stage == 'filter':
                assert filter_state(current) == 'processing'
                release.set()
                result = wait_for(
                    client,
                    lambda: (
                        v if filter_state(v := client.get('/api/v3/publication/' + item).json()) == 'error' else None
                    ),
                )
                assert filter_result(result) == previous and reasons(result, 'filter')
        finally:
            release.set()


def test_public_permission_revoked_during_transfer_after_quota_check(tmp_path):
    import asyncio
    import threading

    root = publication_root(tmp_path)
    checking, finish_check, sending, cancelled, release = [threading.Event() for _ in range(5)]
    native = coordinated_model([])

    async def check():
        checking.set()
        while not finish_check.is_set():
            await asyncio.sleep(0.01)

    async def model(request):
        sending.set()
        while not release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                cancelled.set()
        return native.handler(request)

    source = httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Private input')])))
    with TestClient(
        create_app(
            root, token='test', api_only=True, rss_transport=source, codex_client=CodexService(model, check=check)
        ),
        headers=HEADERS,
    ) as client:
        try:
            configure_fast_web(client)
            client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
            feed = client.post(
                '/api/v3/telegram/connect', json={'source_locator': '@fixture', 'folder': 'Inbox'}
            ).json()['feed_id']
            card = wait_for(
                client,
                lambda: next(
                    (
                        c
                        for c in read_publications_for_cards(client, '/api/v3/cards')
                        if c['content'].get('blocks') is not None
                    ),
                    None,
                ),
            )
            allow_codex(client, feed)
            client.patch(
                '/api/v3/settings/oko/global',
                json={'prompt_filters': 'Filter', 'theses': False},
            )
            assert checking.wait(10)
            assert not sending.is_set()
            finish_check.set()
            assert sending.wait(10)
            client.patch('/api/v3/feeds/' + feed, json={'public_ai': False})
            assert cancelled.wait(10)
            release.set()
            wait_for(
                client,
                lambda: any(
                    j['operation'] == 'filter' and j['status'] != 'running'
                    for j in client.get('/api/v3/publication/' + card['id']).json()['jobs']
                ),
            )
            assert filter_result(client.get('/api/v3/publication/' + card['id']).json()) is None
        finally:
            finish_check.set()
            release.set()
