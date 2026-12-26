"""A supervised reader restarts when storage is unavailable at startup."""

import time

import psycopg
from fastapi.testclient import TestClient

from oko import host
from tests.support.app import create_app


def wait(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'Expected state was not reached'
        time.sleep(0.02)


def test_failed_startup_requests_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(host, 'STORAGE_RESTART_SECONDS', 0.1)

    def unavailable(*args, **options):
        raise psycopg.OperationalError('synthetic outage')

    monkeypatch.setattr(host, 'Store', unavailable)
    stopped = []
    with TestClient(create_app(tmp_path, token='test', persistent=True, shutdown=lambda: stopped.append(True))):
        wait(lambda: stopped)
