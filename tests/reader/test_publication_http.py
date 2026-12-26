import asyncio

import pytest
from fastapi.testclient import TestClient

from oko.reader.media_response import OpenMediaResponse
from oko.storage.library.publication_document import stored_content
from tests.support.job_claim import claim_job, retry_job
from tests.support.reader import HEADERS
from tests.support.reading_cost import library, traced_app


def test_running_retry_takes_precedence_over_previous_processing_error(tmp_path):
    from oko.storage.transaction import transaction
    from tests.support.source import save_material
    from tests.support.synthetic_material import material as Material

    _, items = library(tmp_path, [1])
    app = traced_app(tmp_path)
    with TestClient(app, headers=HEADERS) as client:
        assert client.patch('/api/v3/settings/oko/global', json={'theses': True}).status_code == 200

        def prepare():
            store = app.state.host.require_store()
            fetch = claim_job(store, store.clock(), feeds=[store.media.item_feed(items[0])])
            assert fetch and fetch.kind == 'fetch'
            save_material(store, fetch, Material('Synthetic', 'Original text'))

        client.portal.call(prepare)
        response = client.get('/api/v3/publication/' + items[0])
        assert response.status_code == 200
        publication = response.json()
        assert 'source_position' not in publication and 'originals' not in publication
        assert all('id' in media for media in publication['media'])
        assert (
            client.get(
                '/api/v3/publication/' + items[0], headers={'If-None-Match': response.headers['etag']}
            ).status_code
            == 304
        )

        def fail():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.processing.sync()
            job = claim_job(store, store.clock(), ai_only=True)
            assert job and job.kind == 'theses'
            retry_job(store, job, store.clock(), 'Previous failure', 30, code='synthetic')

        client.portal.call(fail)
        failed = next(
            job for job in client.get('/api/v3/publication/' + items[0]).json()['jobs'] if job['operation'] == 'theses'
        )
        assert failed['status'] == 'pending' and failed['reason_message'] == 'Previous failure', failed

        def start():
            store = app.state.host.require_store()
            with store.db:
                store.db.execute("UPDATE jobs SET next=0 WHERE kind='theses' AND item=%s", (items[0],))
            job = claim_job(store, store.clock(), ai_only=True)
            assert job and job.kind == 'theses'

        client.portal.call(start)
        running = next(
            job for job in client.get('/api/v3/publication/' + items[0]).json()['jobs'] if job['operation'] == 'theses'
        )
        assert running['status'] == 'running'


@pytest.mark.parametrize('fail_send', [False, True])
def test_open_media_survives_unlink_and_closes_on_send_failure(tmp_path, fail_send):
    path = tmp_path / 'media.bin'
    content = b'media' * 30000
    path.write_bytes(content)
    file = path.open('rb')
    response = OpenMediaResponse(file, 'application/octet-stream')
    path.unlink()  # A viewed publication can disappear before ASGI sends its body.
    chunks = []

    async def receive():
        raise AssertionError('ASGI 2.4 does not need a disconnect monitor')

    async def send(message):
        if message['type'] == 'http.response.body':
            if fail_send:
                raise RuntimeError('synthetic send failure')
            chunks.append(message.get('body', b''))

    async def run():
        await response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, receive, send)

    if fail_send:
        with pytest.raises(RuntimeError, match='synthetic send failure'):
            asyncio.run(run())
    else:
        asyncio.run(run())
        assert b''.join(chunks) == content
    assert file.closed


@pytest.mark.parametrize(
    'extra',
    [
        {'_reader': {'title': 'old'}},
        {'_collection_revision': 'old'},
        {'_input_hash': 'old'},
        {'_links': ['old']},
        {'_media_urls': {'x': 'old'}},
        {'source_manifest': {}},
        {'completeness': 'old'},
        {'telegram': {'description': 'old'}},
        {'youtube': {'captions': 'old'}},
    ],
)
def test_rejects_obsolete_projection(extra):
    with pytest.raises(ValueError, match='Obsolete'):
        stored_content({'blocks': [], 'extra': extra})


def test_preserves_allowed_adapter_data():
    value = {'blocks': [], 'extra': {'telegram': {'members': [1], 'album_id': 'x'}}}
    assert stored_content(value) == value


@pytest.mark.parametrize('value', [None, [], 42])
def test_rejects_malformed_platform_extra(value):
    with pytest.raises(ValueError, match='must be an object'):
        stored_content({'blocks': [], 'extra': {'telegram': value}})
