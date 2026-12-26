"""A supervised reader restarts after a transient storage failure instead of refusing forever."""

import errno
import time

import psycopg
from fastapi.testclient import TestClient
import pytest

from oko import host
from oko.storage.processing.recovery import Recovery
from tests.support.app import create_app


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


@pytest.mark.parametrize(
    'persistent,error',
    [
        (True, ValueError('synthetic damaged state')),
        (True, psycopg.errors.UndefinedTable('synthetic schema damage')),
        (True, psycopg.errors.IoError('synthetic damaged data file')),
        (False, psycopg.errors.DiskFull('No space left on device')),
    ],
)
def test_permanent_or_unsupervised_failure_keeps_explaining_itself(tmp_path, monkeypatch, persistent, error):
    monkeypatch.setattr(host, 'STORAGE_RESTART_SECONDS', 0.05)
    failing_recovery(monkeypatch, error)
    stopped = []
    app = create_app(tmp_path, token='test', persistent=persistent, shutdown=lambda: stopped.append(True))
    with TestClient(app):
        wait(lambda: app.state.host.execution._error)
        time.sleep(0.5)
        assert not stopped
