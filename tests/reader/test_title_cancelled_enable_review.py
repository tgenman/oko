from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action
import asyncio
from oko.subscriptions.subscriptions import Overrides
from oko.application.subscription_service import subscription_service
from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.worker_library import worker_library, workers, pass_worker


def test_cancelled_theses_stay_cancelled_when_settings_change(tmp_path, postgres_url):
    store, item, execution, tasks = worker_library(tmp_path, database_url=postgres_url)
    try:
        with transaction(store.db):
            subscription_action(store, 'update_settings', 'oko', 'global', Overrides(prompt_filters=''))
            storage_action(store, 'settings_changed')
        asyncio.run(pass_worker(workers(execution, tasks)[1], tasks))
        with transaction(store.db):
            row = store.db.execute(
                "UPDATE jobs SET status='running',generation=generation+1 WHERE item=%s AND kind='theses' RETURNING id,generation",
                (item,),
            ).fetchone()
            store.jobs.cancel(Job(row['id'], 'theses', item, row['generation']))
        service = subscription_service(execution.require_store)
        with transaction(store.db):
            service.update_settings('oko', 'global', Overrides(theses=False, prompt_filters=''))
        with transaction(store.db):
            service.update_settings('oko', 'global', Overrides(theses=True, prompt_filters=''))
        status = store.db.execute('SELECT status FROM jobs WHERE id=%s', (row['id'],)).fetchone()[0]
        assert status == 'cancelled'
        assert store.processing.theses.read(item) is not None
    finally:
        store.db.close()
