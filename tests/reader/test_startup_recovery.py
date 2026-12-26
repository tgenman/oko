import errno
import json
import os
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from oko import host
from oko.storage.processing.recovery import Recovery
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.processes import ServerProcess, cleanup
from tests.support.reader import HEADERS
from tests.support.rss import wait_cards
from tests.support.subscriptions import add_source

ROOT = Path(__file__).resolve().parents[2]


def library(root, dsn, count=12):
    entries = ''.join(
        f'<item><guid>{n}</guid><title>Saved {n}</title><description>Saved text</description></item>'
        for n in range(count)
    )
    feed = '<rss version="2.0"><channel>' + entries + '</channel></rss>'

    def response(request):
        assert request.url.path == '/feed'
        return httpx.Response(200, text=feed)

    with TestClient(
        create_app(
            root,
            token='test',
            api_only=True,
            database_url=dsn,
            rss_enabled=True,
            rss_transport=httpx.MockTransport(response),
        ),
        headers=HEADERS,
    ) as client:
        assert (
            client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''}).status_code == 200
        )
        assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
        add_source(client, 'https://source.test/feed', count=count)
        cards = wait_cards(client, count)
        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
    return cards


def start(root, credential):
    log = root.parent / 'startup.log'
    with log.open('ab') as output:
        process = ServerProcess(
            [
                sys.executable,
                '-m',
                'tests.process_server',
                '--persistent',
                '--no-browser',
                '--host',
                '127.0.0.1',
                '--port',
                '0',
                '--data',
                str(root),
                '--database-url-file',
                str(credential),
            ],
            cwd=ROOT,
            env={**os.environ, 'PYTHONPATH': str(ROOT)},
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    process.log_path = log
    return process


def ready(root, process, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert process.poll() is None, process.log_path.read_text()
        try:
            meta = json.loads((root / 'runtime.json').read_text())
            client = httpx.Client(base_url=meta['url'], headers={'Authorization': 'Bearer ' + meta['token']}, timeout=2)
            if client.get('/api/v3/status').status_code == 200:
                return client
            client.close()
        except (OSError, ValueError, httpx.HTTPError):
            pass
        time.sleep(0.02)
    raise AssertionError('Reader readiness waited for the full slow reconciliation')


def slow_reconciliation(dsn):
    # The external database deliberately makes each material reconciliation slow.
    # This is not a mocked application method: the real CLI and HTTP server run.
    with psycopg.connect(dsn, autocommit=True) as db:
        # A restored snapshot can contain an outdated derived status.
        # Recovery must reconcile it even when model work is disabled.
        db.execute("UPDATE publications SET status='pending_filtering' WHERE TRUE")
        db.execute("""CREATE FUNCTION slow_recovery() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_sleep(0.02); RETURN NEW; END $$""")
        db.execute(
            'CREATE TRIGGER slow_recovery BEFORE UPDATE OF status ON publications FOR EACH ROW EXECUTE FUNCTION slow_recovery()'
        )


def test_reader_serves_reads_and_edits_during_recovery_then_stops_and_restarts(postgres_url, tmp_path):
    root = tmp_path / 'reader'
    cards = library(root, postgres_url)
    credential = tmp_path / 'database'
    credential.write_text(postgres_url)
    credential.chmod(0o600)
    slow_reconciliation(postgres_url)
    process = start(root, credential)
    try:
        with closing(ready(root, process)) as client:
            with psycopg.connect(postgres_url, autocommit=True) as db:
                assert (
                    db.execute("SELECT count(*) FROM publications WHERE status='pending_filtering'").fetchone()[0] > 0
                )
            for _ in range(4):
                started = time.monotonic()
                assert client.get('/api/v3/cards').status_code == 200
                assert client.get('/api/v3/publication/' + cards[0]['id']).status_code == 200
                assert time.monotonic() - started < 3
            started = time.monotonic()
            assert (
                client.patch('/api/v3/settings/oko/global', json={'prompt_filters': 'Keep useful text'}).status_code
                == 200
            )
            assert (
                client.get('/api/v3/settings/oko/global').json()['effective']['prompt_filters']['value']
                == 'Keep useful text'
            )
            assert client.post('/api/v3/materials/' + cards[0]['id'] + '/viewed', timeout=3).status_code == 200
            assert time.monotonic() - started < 4
            started = time.monotonic()
            assert client.post('/api/v3/stop').status_code == 200
            assert process.wait(timeout=3) == 0
            assert time.monotonic() - started < 3
    finally:
        cleanup(process)
    process = start(root, credential)
    try:
        with closing(ready(root, process)) as client:
            assert (
                client.get('/api/v3/settings/oko/global').json()['effective']['prompt_filters']['value']
                == 'Keep useful text'
            )
            assert client.get('/api/v3/publication/' + cards[0]['id']).status_code == 200
            assert len(read_all_cards(client, '/api/v3/cards')) == len(cards) - 1
            assert client.get('/api/v3/status').json()['runtime_state'] == 'disabled'
            assert client.post('/api/v3/stop').status_code == 200
            assert process.wait(timeout=3) == 0
    finally:
        cleanup(process)


def wait(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'Expected state was not reached'
        time.sleep(0.02)


def failing_recovery(monkeypatch, error):
    def fail(self):
        raise error

    monkeypatch.setattr(Recovery, 'recover_step', fail)


@pytest.mark.parametrize(
    'error', [psycopg.errors.DiskFull('No space left on device'), OSError(errno.ENOSPC, 'No space left on device')]
)
def test_full_disk_during_recovery_requests_restart_and_next_start_works(tmp_path, monkeypatch, error):
    monkeypatch.setattr(host, 'STORAGE_RESTART_SECONDS', 0.3)
    stopped = []
    with monkeypatch.context() as patch:
        failing_recovery(patch, error)
        app = create_app(tmp_path, token='test', persistent=True, shutdown=lambda: stopped.append(True))
        with TestClient(app):
            wait(lambda: app.state.host.execution._error)
            # The refusal stays visible for a while: this also bounds a restart loop.
            assert not stopped
            wait(lambda: stopped)
    app = create_app(tmp_path, token='test', persistent=True)
    with TestClient(app):
        wait(lambda: not app.state.host.require_store().processing.recovering)
        assert app.state.host.execution._error is None


def test_lost_connection_ends_the_process(tmp_path):
    stopped = []
    app = create_app(tmp_path, token='test', persistent=True, shutdown=lambda: stopped.append(True))
    # The main loop itself fails here, so the lifespan reports the same error.
    with pytest.raises(psycopg.OperationalError), TestClient(app):
        wait(lambda: not app.state.host.require_store().processing.recovering)
        connection = app.state.host.require_store().db._db
        with psycopg.connect(connection.info.dsn, password=connection.info.password, autocommit=True) as admin:
            admin.execute('SELECT pg_terminate_backend(%s)', (connection.info.backend_pid,))
        wait(lambda: stopped)


def test_failed_startup_requests_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(host, 'STORAGE_RESTART_SECONDS', 0.1)

    def unavailable(*args, **options):
        raise psycopg.OperationalError('synthetic outage')

    monkeypatch.setattr(host, 'Store', unavailable)
    stopped = []
    with TestClient(create_app(tmp_path, token='test', persistent=True, shutdown=lambda: stopped.append(True))):
        wait(lambda: stopped)


@pytest.mark.parametrize('damage', ['missing', 'blocked'])
def test_restart_reconciles_missing_or_blocked_work_but_skips_settled_items(tmp_path, monkeypatch, damage):
    from oko.storage.processing.processing_coordination import ProcessingState
    from tests.support.storage import Store
    from tests.support.worker_library import worker_library

    store, item, _, _ = worker_library(tmp_path)
    store.db.close()
    calls = []
    reconcile = ProcessingState.reconcile_item

    def record(self, identity):
        calls.append(identity)
        return reconcile(self, identity)

    monkeypatch.setattr(ProcessingState, 'reconcile_item', record)
    store = Store(tmp_path, lambda _: None)
    try:
        assert calls == []
        with store.db:
            if damage == 'missing':
                change = store.db.execute("DELETE FROM jobs WHERE item=%s AND kind='filter'", (item,))
            else:
                change = store.db.execute(
                    "UPDATE jobs SET status='blocked',reason_code='ai-permission',reason_message='Not allowed',payload=payload || '{\"preclaim_blocked\":true}' WHERE item=%s AND kind='filter'",
                    (item,),
                )
            assert change.rowcount == 1
    finally:
        store.db.close()

    restarted = Store(tmp_path, lambda _: None)
    try:
        assert calls == [item]
        assert (
            restarted.db.execute("SELECT status FROM jobs WHERE item=%s AND kind='filter'", (item,)).fetchone()[0]
            == 'pending'
        )
    finally:
        restarted.db.close()
