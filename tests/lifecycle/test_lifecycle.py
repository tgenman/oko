import time

import pytest
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import configure_codex
from tests.support.reader import Clock, wait_for
from tests.support.synthetic_source import SyntheticSource

HEADERS = {'Authorization': 'Bearer test-token'}


@pytest.mark.parametrize('api_only', [False, True])
def test_explicit_lifetime_collects_without_browser_until_stopped(tmp_path, api_only):
    clock = Clock()
    exits = []
    with TestClient(
        create_app(
            tmp_path,
            source=SyntheticSource(),
            token='test-token',
            **clock.options(),
            api_only=api_only,
            lease=6,
            grace=15,
            shutdown=lambda: exits.append(True),
        ),
        headers=HEADERS,
    ) as client:
        wait_for(client, lambda: len(read_all_cards(client, '/api/v3/cards')) == 3)
        clock.now += 3600
        time.sleep(0.1)
        state = client.get('/api/v3/status').json()
        assert state['lifetime'] == {'kind': 'explicit'}
        assert state['work_allowed'] is True
        assert state['runtime_state'] == 'running'
        assert exits == []
        assert client.post('/api/v3/stop').status_code == 200
        wait_for(client, lambda: exits)
        assert client.get('/api/v3/status').json()['runtime_state'] == 'stopped'


def test_processing_completes_without_browser_after_restart(tmp_path):
    from tests.support.models import summary_model

    calls = []
    with TestClient(
        create_app(tmp_path, token='test-token', codex_client=summary_model(calls)), headers=HEADERS
    ) as client:
        configure_codex(client)
        assert (
            client.patch('/api/v3/settings/oko/global', json={'theses': True, 'prompt_filters': ''}).status_code == 200
        )
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test-token', codex_client=summary_model(calls)),
        headers=HEADERS,
    ) as client:
        client.patch('/api/v3/feeds/fixture', json={'public_ai': True})
        cards = wait_for(client, lambda: read_all_cards(client, '/api/v3/cards'))
        wait_for(
            client,
            lambda: client.get('/api/v3/publication/' + cards[0]['id']).json()['summarized_content'].get('points'),
        )
        assert calls
        assert client.get('/api/v3/status').json()['runtime_state'] == 'running'
