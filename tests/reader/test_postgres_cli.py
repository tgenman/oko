import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from oko.storage.postgres_schema import MIGRATIONS
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.processes import cleanup, connect, launch, wait_cards
from tests.support.storage import database


def test_private_database_file_runs_cli_without_sqlite(postgres_url, tmp_path):
    root = Path(__file__).resolve().parents[2]
    credential = tmp_path / 'database-url'
    credential.write_text(postgres_url)
    credential.chmod(0o600)
    check = subprocess.run(
        [sys.executable, '-m', 'oko.storage.postgres_migrations', '--check', '--database-url-file', str(credential)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert check.returncode == 0, check.stdout + check.stderr
    assert f'version {MIGRATIONS[-1].version}' in check.stdout
    assert postgres_url not in check.stdout + check.stderr
    data = tmp_path / 'reader'
    process = launch(data, api_only=True, database_url_file=credential)
    try:
        assert postgres_url not in process.args
        with connect(data, process) as client:
            assert (
                client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''}).status_code
                == 200
            )
            assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
            assert len(wait_cards(client, 3)) == 3
            assert not (data / 'state.sqlite').exists()
            assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
    finally:
        cleanup(process)
    process = launch(data, api_only=True, database_url_file=credential)
    try:
        with connect(data, process) as client:
            assert len(read_all_cards(client, '/api/v3/cards')) == 3
            assert not (data / 'state.sqlite').exists()
    finally:
        cleanup(process)


def test_cli_rejects_readable_database_credentials_before_launch(postgres_url, tmp_path):
    root = Path(__file__).resolve().parents[2]
    credential = tmp_path / 'database-url'
    credential.write_text(postgres_url)
    credential.chmod(0o644)
    result = subprocess.run(
        [
            sys.executable,
            '-m',
            'oko',
            '--database-url-file',
            str(credential),
            '--data',
            str(tmp_path / 'reader'),
            '--api-only',
            '--no-browser',
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert 'private regular file (0600)' in result.stderr
    assert postgres_url not in result.stdout + result.stderr
    assert not (tmp_path / 'reader' / 'runtime.json').exists()


def test_failed_database_startup_exits_without_disclosing_dsn(monkeypatch):
    import psycopg
    import pytest

    from oko.storage import readiness

    ticks = iter([0, 31])
    monkeypatch.setattr(readiness.time, 'monotonic', lambda: next(ticks))

    def unavailable(*args, **options):
        raise psycopg.OperationalError('synthetic secret DSN')

    monkeypatch.setattr(readiness.psycopg, 'connect', unavailable)
    with pytest.raises(SystemExit, match='PostgreSQL is unavailable') as error:
        readiness.wait_database('synthetic secret DSN')
    assert 'secret' not in str(error.value)


HEADERS = {'Authorization': 'Bearer test-token'}


def retained(root, identity):
    with database(root) as db:
        return db.execute('SELECT 1 FROM publications WHERE id = %s', (identity,)).fetchone() is not None


def test_corrupt_database_is_reported_and_never_replaced(tmp_path: Path, postgres_url):
    import psycopg

    with psycopg.connect(postgres_url, autocommit=True) as db:
        db.execute("UPDATE oko_schema_migrations SET checksum='preserve-corruption-evidence' WHERE version=131")
    with TestClient(create_app(tmp_path, token='test-token', database_url=postgres_url), headers=HEADERS) as client:
        assert client.get('/api/v3/cards').status_code == 503
        assert client.get('/api/v3/status').json()['runtime_state'] == 'unavailable'
    with psycopg.connect(postgres_url, autocommit=True) as db:
        assert (
            db.execute('SELECT checksum FROM oko_schema_migrations WHERE version=131').fetchone()[0]
            == 'preserve-corruption-evidence'
        )
