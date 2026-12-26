"""Real temporary storage for worker transaction and recovery scenarios."""

import json

from oko.execution import Execution
from oko.processing.execution import CodexSettings
from oko.storage.transaction import transaction
from oko.subscriptions.subscriptions import Overrides
from oko.workers.control import JobControl
from oko.workers.processing import FilterWorker, SummaryWorker
from tests.support.collection_acceptance import discovered
from tests.support.filters import filter_model
from tests.support.job_claim import claim_job
from tests.support.source import publication, publication_packet
from tests.support.storage import Store, ensure_fixture
from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action
from tests.support.synthetic_material import material as Material


def worker_library(root, *, text='Useful text', fault=lambda _: None, database_url=None):
    store = Store(root, fault, database_url=database_url)
    if database_url is not None:
        storage_action(store.subscriptions, 'set_work_enabled', True)
    ensure_fixture(store.db)
    with store.db:
        store.db.execute("UPDATE feeds SET public_ai=1 WHERE id='fixture'")
    storage_action(
        store.effects,
        'configure_codex',
        CodexSettings.model_validate(
            {kind: dict(model='synthetic', reasoning_effort='low', fast=False) for kind in ('filter', 'theses')}
        ),
    )
    subscription_action(
        store,
        'update_settings',
        'oko',
        'global',
        Overrides(theses=True, prompt_filters='Keep useful text'),
    )
    storage_action(store.effects, 'settings_changed')
    with transaction(store.db):
        store.collection_jobs.enqueue_discovery('fixture')
    job = claim_job(store, store.clock(), feeds=['fixture'])
    assert job.kind == 'discover'
    discovered(
        store,
        [publication_packet(publication('https://example.org/one', 100), Material('Title', text), needs_fetch=False)],
        '{}',
        job,
    )
    item = store.db.execute('SELECT id FROM publications').fetchone()[0]
    execution = Execution()
    execution._store = store
    tasks = JobControl(execution, store.clock)
    return store, item, execution, tasks


def workers(execution, tasks, codex_override=None):
    model = codex_override or filter_model([], theses=True)
    return [kind(execution, tasks, execution.require_store().clock, model) for kind in (FilterWorker, SummaryWorker)]


async def pass_worker(worker, tasks):
    await worker.tick()
    if tasks._ai:
        await tasks._ai


def saved(store, item):
    return {
        key: json.loads(value) if key in ('filtered_content', 'summarized_content', 'processing_metadata') else value
        for key, value in dict(store.db.execute('SELECT * FROM publications WHERE id=%s', (item,)).fetchone()).items()
    }


def collection_worker(root, store, source):
    from tests.support.app import create_app

    app = create_app(root, token='test', api_only=True)
    worker = app.state.host.collection
    worker.execution._store = store
    from oko.collection.sources import FeedRuntime, SourceSettings

    worker._sources['fixture'] = FeedRuntime(
        source, SourceSettings('fixture', 'injected', 'https://fixture.invalid/feed', None), 'injected'
    )
    return worker
