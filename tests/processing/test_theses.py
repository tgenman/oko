from tests.support.codex import allow_codex, configure_codex
from tests.support.codex import CodexService
from tests.support.publications import summary, reason, body_text
from tests.support.reader import HEADERS
from tests.support.reader import wait_for
from tests.support.reader import setup_reader
from tests.support.models import summary_model

import json
import time
from pathlib import Path
import pytest

from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.synthetic_source import SyntheticSource


def test_codex_theses_follow_inherited_prompt_and_remain_with_original(tmp_path: Path):
    calls = []
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=summary_model(calls)),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        assert (
            client.patch(
                '/api/v3/settings/oko/global',
                json={'theses': True, 'prompt_theses': 'Один тезис о просмотре.'},
            ).status_code
            == 200
        )
        allow_codex(client)
        material = wait_for(
            client, lambda: m if summary((m := client.get('/api/v3/publication/' + item).json())) else None
        )
        assert summary(material)['points'][0]['text'] == 'Просмотрено удаляет текст.'
        assert body_text(material).startswith('Это тестовая публикация.')
        assert 'Один тезис о просмотре.' in calls[0]['prompt']
        assert client.post('/api/v3/materials/' + item + '/viewed').status_code == 200
        retained = client.get('/api/v3/publication/' + item).json()
        assert summary(retained) == summary(material)
        assert body_text(retained) == body_text(material)


def test_codex_never_receives_forbidden_content(tmp_path: Path):
    calls = []
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=summary_model(calls)),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        configure_codex(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        m = wait_for(
            client, lambda: m if reason((m := client.get('/api/v3/publication/' + item).json()), 'theses') else None
        )
        assert 'Запрещена публичная' in reason(m, 'theses')
        assert not calls
        client.patch('/api/v3/feeds/fixture', json={'public_ai': True})
        wait_for(client, lambda: summary(client.get('/api/v3/publication/' + item).json()))
        assert calls


def test_codex_reply_with_unknown_source_is_rejected(tmp_path: Path):
    def reply(request):
        return dict(points=[dict(text='Выдуманный тезис', sources=[dict(id='outsider', url='https://evil.org')])])

    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(reply)),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        allow_codex(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        m = wait_for(
            client,
            lambda: (
                m
                if 'неизвестный источник'
                in (reason((m := client.get('/api/v3/publication/' + item).json()), 'theses') or '')
                else None
            ),
        )
        assert summary(m) is None
        assert not list(tmp_path.glob('content/*/1/theses.md'))


class HeldModel:
    def __init__(self):
        import threading

        self.started = threading.Event()
        self.release = threading.Event()
        self.requests = []
        self.good = summary_model(self.requests)
        self.active = 0
        self.maximum = 0

    async def __call__(self, request):
        import asyncio

        self.active += 1
        self.maximum = max(self.maximum, self.active)
        self.started.set()
        try:
            while not self.release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass  # Simulate an external provider which already accepted the input.
            return self.good.handler(request)
        finally:
            self.active -= 1


def test_permission_change_invalidates_late_output_and_keeps_one_ai_request(tmp_path: Path):
    held = HeldModel()
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(held)), headers=HEADERS
    ) as client:
        try:
            item = setup_reader(client, theses=True)
            allow_codex(client)
            client.patch('/api/v3/settings/oko/global', json={'theses': True})
            assert held.started.wait(2)
            client.patch('/api/v3/settings/oko/global', json={'prompt_theses': 'Новый промпт'})
            time.sleep(0.15)
            maximum = held.maximum
            late = summary(client.get('/api/v3/publication/' + item).json())
            held.release.set()
            assert maximum == 1
            assert late is None
            result = wait_for(client, lambda: summary(client.get('/api/v3/publication/' + item).json()))
            assert result
            # The started attempt keeps its own prompt, and it may belong to this
            # very item. The new prompt reaches the publications processed next.
            assert wait_for(
                client,
                lambda: any('Новый промпт' in r['prompt'] for r in held.requests),
            )

        finally:
            held.release.set()


def test_viewed_during_ai_never_reappears_and_stop_is_bounded(tmp_path: Path, record_property):
    held = HeldModel()
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(held)), headers=HEADERS
    ) as client:
        try:
            item = setup_reader(client, theses=True)
            allow_codex(client)
            client.patch('/api/v3/settings/oko/global', json={'theses': True})
            assert held.started.wait(2)
            start = time.monotonic()
            assert client.post('/api/v3/materials/' + item + '/viewed').status_code == 200
            record_property('viewed_elapsed_seconds', time.monotonic() - start)
            start = time.monotonic()
            assert client.post('/api/v3/stop').status_code == 200
            record_property('stop_elapsed_seconds', time.monotonic() - start)
            held.release.set()
            time.sleep(0.1)
            assert not (tmp_path / 'content' / item).exists()
            assert not (tmp_path / 'staging' / item).exists()
        finally:
            held.release.set()


@pytest.mark.parametrize('reply', [{'error': 'secret prompt should never appear in UI'}, '{secret prompt'])
def test_model_error_remains_visible_without_leaking_response(tmp_path: Path, reply):
    def respond(request):
        return reply

    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(respond)),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        allow_codex(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        m = wait_for(
            client, lambda: m if reason((m := client.get('/api/v3/publication/' + item).json()), 'theses') else None
        )
        assert summary(m) is None
        assert 'secret prompt' not in json.dumps(client.get('/api/v3/status').json())
        assert reason(m, 'theses') != 'Ошибка подготовки тезисов'


def test_reader_can_retry_theses_after_model_response_is_fixed(tmp_path: Path):
    calls = []
    fixed = False
    good = summary_model(calls)

    def respond(request):
        if not fixed:
            return {}
        return good.handler(request)

    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(respond)),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        allow_codex(client)
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        wait_for(client, lambda: reason(client.get('/api/v3/publication/' + item).json(), 'theses'))
        fixed = True
        assert client.post('/api/v3/materials/' + item + '/theses/retry').status_code == 200
        wait_for(client, lambda: summary(client.get('/api/v3/publication/' + item).json()))
        client.post('/api/v3/materials/' + item + '/viewed')
        assert client.post('/api/v3/materials/' + item + '/theses/retry').status_code == 200
