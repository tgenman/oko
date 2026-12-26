"""Worker invariants on PostgreSQL: accepted output, restart and late completion."""

import asyncio
import json

import pytest

from tests.support.codex import CodexService
from tests.support.publications import filter_result, filter_state
from tests.support.storage import Store
from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action
from tests.support.worker_library import pass_worker, saved, worker_library


@pytest.mark.parametrize('disable', [False, True], ids=['model', 'disable'])
def test_running_filter_keeps_its_model_when_disabled_or_reconfigured(postgres_url, tmp_path, disable):
    import threading

    from fastapi.testclient import TestClient

    from tests.support.app import create_app
    from tests.support.filters import filter_model
    from tests.support.reader import HEADERS, wait_for

    store, item, _, _ = worker_library(tmp_path, database_url=postgres_url)
    storage_action(store.subscriptions, 'set_work_enabled', False)
    store.db.close()
    started, release = threading.Event(), threading.Event()
    attempts = []
    upstream = filter_model([], theses=True)

    async def respond(request):
        if request['operation'] == 'filter':
            attempts.append(request)
            started.set()
            await asyncio.to_thread(release.wait, 10)
        return upstream.handler(request)

    app = create_app(
        tmp_path, token='test', api_only=True, database_url=postgres_url, codex_client=CodexService(respond)
    )
    with TestClient(app, headers=HEADERS) as client:
        try:
            if disable:
                assert client.patch('/api/v3/settings/oko/global', json={'filter_enabled': True}).status_code == 200
            assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
            assert started.wait(5)
            if disable:
                response = client.patch('/api/v3/settings/oko/global', json={'filter_enabled': False})
            else:
                response = client.put(
                    '/api/v3/processors/codex',
                    json={
                        kind: dict(model='synthetic-second', reasoning_effort='low', fast=False)
                        for kind in ('filter', 'theses')
                    },
                )
            assert response.status_code == 200, response.text
            release.set()
            result = wait_for(
                client,
                lambda: (
                    value
                    if filter_state(value := client.get('/api/v3/publication/' + item).json()) == 'ready'
                    else None
                ),
            )
            assert filter_result(result) is not None
            assert len(attempts) == 1
            assert attempts[0]['codex_choice']['model'] == 'synthetic'
            assert result['processing_metadata']['filter']['model'] == 'synthetic'
        finally:
            release.set()


def test_interrupted_attempt_uses_new_model_on_next_attempt(postgres_url, tmp_path):
    from oko.execution import Execution
    from oko.processing.execution import CodexSettings
    from oko.subscriptions.subscriptions import FeedPatch
    from oko.workers.control import JobControl
    from oko.workers.processing import FilterWorker
    from tests.support.codex import Models, configuration

    class Recording(Models):
        async def complete(self, prompt, schema, directory, choice):
            self.inputs.append(choice.model)
            return json.dumps({'hidden': False, 'reason': '', 'removed': []})

    store, item, execution, tasks = worker_library(tmp_path, database_url=postgres_url)
    try:
        subscription_action(store, 'update_feed', 'fixture', FeedPatch(public_ai=True))

        storage_action(store.effects, 'settings_changed')
        storage_action(store.effects, 'configure_codex', CodexSettings.model_validate(configuration()))
        with store.queue.transaction(lambda: True):
            store.processing.sync()
            job = store.jobs.claim_processing('filter', store.clock())
            assert job is not None
            prepared = store.results.prepare(item, 'filter')
            assert prepared.input is not None
            store.jobs.save_input(job, prepared.input)
        storage_action(
            store.effects, 'configure_codex', CodexSettings.model_validate(configuration('test-large', 'high'))
        )
    finally:
        store.db.close()
    restarted = Store(tmp_path, lambda _: None, database_url=postgres_url)
    execution = Execution()
    execution._store = restarted
    tasks = JobControl(execution, restarted.clock)
    model = Recording()
    worker = FilterWorker(execution, tasks, lambda: restarted.clock() + 3601, model)
    try:
        asyncio.run(pass_worker(worker, tasks))
        assert model.inputs == ['test-large']
        assert saved(restarted, item)['filtered_content']
    finally:
        restarted.db.close()
