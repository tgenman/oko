import asyncio
import threading
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from oko.collection.contracts import SourceError
from tests.support.app import create_app
from tests.support.presence import presence
from tests.support.reader import HEADERS, Clock, wait_for
from tests.support.rss import rss
from tests.support.subscriptions import configured_sources
from tests.support.synthetic_source import SyntheticSource


def test_collection_attempt_is_shared_and_refresh_does_not_restart_it(tmp_path):
    started, release = threading.Event(), threading.Event()

    class SlowSource(SyntheticSource):
        async def discover(self, cursor):
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            return await super().discover(cursor)

    with TestClient(create_app(tmp_path, token='test', source=SlowSource(), api_only=True), headers=HEADERS) as client:
        presence(client, 'reader')
        assert started.wait(3)
        response = client.get('/api/v3/collection-status')
        assert response.status_code == 200, response.text
        state = response.json()
        source = next(s for s in state['sources'] if s['feed_id'] == 'fixture')
        assert source['state'] == 'collecting'
        assert source['operation']['kind'] == 'discover'
        assert source['operation']['stage'] == 'Finding publications'
        attempt = source['operation']['attempt_id']
        assert attempt
        assert source['operation']['elapsed_seconds'] >= 0
        assert client.post('/api/v3/collect').status_code == 200
        again = client.get('/api/v3/collection-status').json()
        assert again['sources'][0]['operation']['attempt_id'] == attempt
        details = client.get('/api/v3/collection-status/fixture').json()
        assert details['operations'][0]['attempt_id'] == attempt
        assert details['instance_id'] == state['instance_id']
        assert details['revision'] >= state['revision']
        release.set()
        wait_for(
            client,
            lambda: all(s['state'] == 'complete' for s in client.get('/api/v3/collection-status').json()['sources']),
        )
        assert client.get('/api/v3/collection-status/missing').status_code == 404


def test_bare_session_secret_never_enters_collection_diagnostics(tmp_path):
    secret = 'opaque-reader-session-value'

    class FailedSource(SyntheticSource):
        async def discover(self, cursor):
            raise SourceError('transport failed ' + secret, delay=60)

    with TestClient(
        create_app(tmp_path, token=secret, source=FailedSource(), api_only=True),
        headers={'Authorization': 'Bearer ' + secret},
    ) as client:
        wait_for(
            client,
            lambda: any(s['state'] == 'waiting' for s in client.get('/api/v3/collection-status').json()['sources']),
        )
        details = client.get('/api/v3/collection-status/fixture')
        assert secret not in details.text
        assert '[session]' in details.text
    from psycopg import sql

    from tests.support.storage import database

    with database(tmp_path) as db:
        tables = [r[0] for r in db.execute('SELECT tablename FROM pg_tables WHERE schemaname=current_schema()')]
        for table in tables:
            rows = db._db.execute(sql.SQL('SELECT row_to_json(t)::text FROM {} t').format(sql.Identifier(table)))
            assert all(secret not in row[0] for row in rows), table


REQUEST_HEADERS = {'Authorization': 'Bearer test-token'}


def failed_details(client, *, require_requests=True, error_type=None):
    response = client.get('/api/v3/collection-status')
    assert response.status_code == 200, response.text
    for source in response.json()['sources']:
        details = client.get('/api/v3/collection-status/' + source['feed_id'])
        assert details.status_code == 200, details.text
        body = details.json()
        errors = [operation.get('last_error') for operation in body['operations']]
        errors.append(body.get('last_error'))
        for error in errors:
            if (
                error
                and (error['requests'] or not require_requests)
                and (error_type is None or error['error_type'] == error_type)
            ):
                return body, error
    return None


def test_original_request_message_and_traceback_have_explicit_byte_limits(tmp_path: Path):
    long_message = 'я' * 40_000

    def respond(request):
        if request.url.path == '/feed':
            return httpx.Response(200, text=rss())
        raise httpx.ReadTimeout(long_message, request=request)

    configured_sources(tmp_path, [('https://source.test/feed', 'Источник', 'Новости')])
    with TestClient(
        create_app(
            tmp_path, token='test-token', rss_enabled=True, api_only=True, rss_transport=httpx.MockTransport(respond)
        ),
        headers=REQUEST_HEADERS,
    ) as client:
        presence(client, 'reader')
        _, error = wait_for(client, lambda: failed_details(client))
        assert error['error_type'] == 'ReadTimeout'
        assert error['message_truncated'] is True
        assert len(error['message'].encode()) <= 16 * 1024
        assert error['traceback_truncated'] is True
        assert len(error['traceback'].encode()) <= 64 * 1024
        request = error['requests'][0]
        assert request['message_truncated'] is True
        assert len(request['message'].encode()) <= 16 * 1024


TOKEN = 'reader-auth-fixture-value'
RETENTION_HEADERS = {'Authorization': 'Bearer ' + TOKEN}


def details(client, feed='fixture'):
    result = client.get('/api/v3/collection-status/' + feed)
    assert result.status_code == 200, result.text
    return result.json()


def unique_errors(value):
    rows = [op['last_error'] for op in value['operations'] if op['last_error']]
    if value['last_error']:
        rows.append(value['last_error'])
    return {row['attempt_id']: row for row in rows}.values()


def remote_error(label, prefix, first_time, count=60):
    rows = [
        dict(
            url=f'https://synthetic.test/{prefix}/{n}',
            original_url=None,
            method='GET',
            purpose='attachment',
            occurred_at=first_time + n,
            http_status=503,
            error_type='HTTPStatusError',
            message=f'{prefix} failed {n}',
            count=1,
            first_at=first_time + n,
            last_at=first_time + n,
            redacted=False,
            message_truncated=False,
        )
        for n in range(count)
    ]
    return SourceError.from_worker(
        label,
        dict(
            error_type='HTTPStatusError',
            message=label,
            traceback=f'HTTPStatusError: {label}',
            location='synthetic-worker:1',
            request_failures=rows,
            request_failure_count=count,
        ),
        delay=60,
    )


def test_multiple_operations_share_one_hundred_newest_failed_requests(tmp_path):
    clock = Clock()
    release_second = threading.Event()

    class MultipleFailures(SyntheticSource):
        async def fetch(self, publication):
            identity = publication.url.rsplit('/', 1)[-1]
            if identity == '1':
                raise remote_error('first operation', 'recent', 2000)
            if identity == '2':
                while not release_second.is_set():
                    await asyncio.sleep(0.01)
                raise remote_error('second operation', 'older', 1000)
            return await super().fetch(publication)

    options = dict(
        token=TOKEN, api_only=True, source=MultipleFailures(), clock=clock, wall_clock=lambda: 1800000000 + clock.now
    )
    with TestClient(create_app(tmp_path, **options), headers=RETENTION_HEADERS) as client:
        wait_for(client, lambda: any(e['message'] == 'first operation' for e in unique_errors(details(client))))
        clock.now += 10
        release_second.set()

        def both_failed():
            value = details(client)
            return (
                value
                if {e['message'] for e in unique_errors(value)} == {'first operation', 'second operation'}
                else None
            )

        value = wait_for(client, both_failed)
        errors = list(unique_errors(value))
        requests = [request for error in errors for request in error['requests']]
        assert len(requests) == 100
        assert sum(error['request_count'] for error in errors) == 120
        expected = {f'https://synthetic.test/recent/{n}' for n in range(60)}
        expected.update(f'https://synthetic.test/older/{n}' for n in range(20, 60))
        assert {request['url'] for request in requests} == expected
        for error in errors:
            assert [r['last_at'] for r in error['requests']] == sorted(
                (r['last_at'] for r in error['requests']), reverse=True
            )
        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
    with TestClient(create_app(tmp_path, **options), headers=RETENTION_HEADERS) as client:
        restored = [r for e in unique_errors(details(client)) for r in e['requests']]
        assert len(restored) == 100
        assert {r['url'] for r in restored} == expected


def test_collection_wait_keeps_error_across_power_restart_and_resolves_on_success(tmp_path):
    clock = Clock()
    failed = threading.Event()

    class RetryingSource(SyntheticSource):
        async def discover(self, cursor):
            if not failed.is_set():
                failed.set()
                raise SourceError('temporary source failure', delay=60)
            return await super().discover(cursor)

    options = dict(
        token='test', source=RetryingSource(), clock=clock, wall_clock=lambda: 1800000000 + clock.now, api_only=True
    )
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        source = wait_for(
            client,
            lambda: next(
                (s for s in client.get('/api/v3/collection-status').json()['sources'] if s['state'] == 'waiting'), None
            ),
        )
        attempt = source['operation']['attempt_id']
        details = client.get('/api/v3/collection-status/fixture').json()
        assert details['operations'][0]['last_error']['message'] == 'temporary source failure'
        assert details['operations'][0]['last_error']['requests'] == []
        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
        paused = client.get('/api/v3/collection-status').json()['sources'][0]
        assert paused['state'] == 'paused'
        assert paused['operation']['reason'] == 'Oko is stopped'
        value = client.get('/api/v3/collection-status/fixture').json()
        assert (value['last_error'] or value['operations'][0]['last_error'])['message'] == 'temporary source failure'
    clock.now += 100
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get('/api/v3/collection-status').json()['sources'][0]['state'] == 'paused'
        value = client.get('/api/v3/collection-status/fixture').json()
        assert (value['last_error'] or value['operations'][0]['last_error'])['message'] == 'temporary source failure'
        assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
        wait_for(
            client,
            lambda: all(s['state'] == 'complete' for s in client.get('/api/v3/collection-status').json()['sources']),
        )
        details = client.get('/api/v3/collection-status/fixture').json()
        assert details['last_error']['resolved'] is True
        assert details['last_error']['attempt_id'] == attempt
        assert details['source']['last_success_at']
