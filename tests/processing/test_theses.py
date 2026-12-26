import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.codex import CodexService, allow_codex
from tests.support.models import summary_model
from tests.support.publications import reason, summary
from tests.support.reader import HEADERS, setup_reader, wait_for
from tests.support.synthetic_source import SyntheticSource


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
