import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from tests.support.app import create_app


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
