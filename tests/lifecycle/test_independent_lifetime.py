"""Independent execution observed through the reader HTTP interface."""

import time

import pytest
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.reader import Clock, wait_for
from tests.support.synthetic_source import SyntheticSource

HEADERS = {'Authorization': 'Bearer test'}


@pytest.mark.parametrize('api_only', [False, True])
def test_explicit_execution_collects_without_presence_until_stop(tmp_path, api_only):
    clock = Clock()
    exits = []
    with TestClient(
        create_app(
            tmp_path,
            token='test',
            source=SyntheticSource(),
            clock=clock,
            api_only=api_only,
            shutdown=lambda: exits.append(True),
        ),
        headers=HEADERS,
    ) as client:
        cards = wait_for(client, lambda: read_all_cards(client, '/api/v3/cards'))
        assert len(cards) == 3
        clock.now += 100
        time.sleep(0.05)
        assert client.get('/api/v3/status').json()['runtime_state'] != 'stopped'
        assert exits == []
        assert client.post('/api/v3/stop').status_code == 200
        wait_for(client, lambda: exits)
        assert client.get('/api/v3/status').json()['runtime_state'] == 'stopped'


def test_api_only_process_runs_without_frontend_or_node_and_reuses_own_profile(tmp_path):
    import json
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    from tests.support.processes import ServerProcess, cleanup, connect, wait_cards

    checkout = Path(__file__).resolve().parents[2]
    installed = tmp_path / 'installed'
    shutil.copytree(checkout / 'oko', installed / 'oko', ignore=shutil.ignore_patterns('frontend_build', '__pycache__'))
    root = tmp_path / 'data'
    output = tmp_path / 'server.log'
    environment = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(installed), str(checkout))), 'PATH': ''}
    command = [sys.executable, '-m', 'tests.process_server', '--data', str(root), '--api-only', '--synthetic-source']
    with output.open('w') as log:
        process = ServerProcess(command, cwd=tmp_path, env=environment, stdout=log, stderr=subprocess.STDOUT)
    process.log_path = output
    try:
        with connect(root, process) as client:
            assert len(wait_cards(client, 3)) == 3
            assert client.get('/').status_code == 404
            second = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=10)
            assert second.returncode == 0, second.stdout + second.stderr
            assert 'explicit' in second.stdout
            assert json.loads((root / 'runtime.json').read_text())['pid'] == process.pid
            # A regular reader cannot silently change a running explicit instance.
            different = subprocess.run(
                [part for part in command if part != '--api-only'] + ['--no-browser'],
                cwd=tmp_path,
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert different.returncode != 0
            assert 'api-only' in different.stderr
            assert client.post('/api/v3/stop').status_code == 200
        assert process.wait(timeout=3) == 0
    finally:
        cleanup(process)


def test_v3_explicit_status_security_and_query_validation_preserve_runtime(tmp_path):
    with TestClient(create_app(tmp_path, token='test', api_only=True)) as client:
        assert client.get('/api/v3/status').json()['code'] == 'session_required'
        assert (
            client.get('/api/v3/status', headers={**HEADERS, 'Origin': 'http://foreign.test'}).json()['code']
            == 'origin_not_allowed'
        )
        state = client.get('/api/v3/status', headers=HEADERS)
        assert state.status_code == 200, state.text
        assert state.json()['lifetime'] == {'kind': 'explicit'}
        response = client.post('/api/v3/stop?extra=secret%20value', headers=HEADERS)
        assert response.status_code == 422
        assert 'secret value' not in response.text
        assert client.get('/api/v3/status', headers=HEADERS).json()['runtime_state'] == 'running'
        response = client.post('/api/v3/stop', headers=HEADERS)
        assert response.status_code == 200
        assert response.json() == {'ok': True}
        assert client.get('/api/v3/status', headers=HEADERS).json()['runtime_state'] == 'stopped'
        for owner in ('feeds', 'folders'):
            response = client.post(f'/api/v3/{owner}/fixture/completion', headers=HEADERS, json={'token': 'late'})
            assert (response.status_code, response.json()['code']) == (409, 'runtime_stopped')


def test_standalone_client_reads_configures_reconciles_lost_reply_and_stops(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path

    from oko.reader.generated.revision import CONTRACT_DIGEST
    from tests.support.processes import cleanup, connect, launch

    process = launch(tmp_path, api_only=True)
    try:
        with connect(tmp_path, process):
            metadata = json.loads((tmp_path / 'runtime.json').read_text())
            script = Path(__file__).parents[1] / 'fixtures/independent_v3_client.py'
            contract = json.loads((Path(__file__).parents[2] / 'oko/reader/generated/openapi.json').read_text())
            contract['info']['version'] = '3.0.1'
            contract['info']['description'] = 'Independent client documentation revision; unchanged operations and DTOs'
            client_contract = tmp_path / 'client-openapi.json'
            client_contract.write_text(json.dumps(contract, ensure_ascii=False))
            config = {'url': metadata['url'], 'token': metadata['token'], 'contract_path': str(client_contract)}
            incompatible = subprocess.run(
                [sys.executable, str(script)],
                input=json.dumps(dict(config, major=2)),
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert incompatible.returncode == 0, incompatible.stderr
            assert json.loads(incompatible.stdout) == {
                'state': 'unsupported_major',
                'requests': [['GET', '/api/v3/status']],
            }
            result = subprocess.run(
                [sys.executable, str(script)], input=json.dumps(config), capture_output=True, text=True, timeout=15
            )
            assert result.returncode == 0, result.stderr
            evidence = json.loads(result.stdout)
            assert evidence['state'] == 'complete'
            assert len(evidence['client_contract_digest']) == 64
            assert evidence['client_contract_digest'] != CONTRACT_DIGEST
            assert evidence['requests'].count(['PATCH', '/api/v3/settings/oko/global']) == 3
        assert process.wait(timeout=3) == 0
    finally:
        cleanup(process)
