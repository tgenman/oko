"""Startup confirms unchanged publications in batches and reconciles only real drift."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from oko.processing.config import ProcessorConfig
from oko.storage import processing_batch, processing_coordination
from oko.storage.processing_batch import reconcile_settings
from oko.storage.transaction import transaction
from oko.subscriptions.subscriptions import AddFeed, Overrides
from oko.workers.collection import CollectionWorker
from tests.support.app import create_app
from tests.support.library_templates import templates
from tests.support.storage import Store, clone_database
from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action

COUNT = 40


def item(number):
    return f'item-{number:03}'


def body(text):
    return json.dumps(dict(blocks=[dict(type='text', role='body', text=text)]))


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(processing_coordination, 'RECOVERY_BATCH', 8)
    root = tmp_path / 'library'
    templates().copy(root, 'startup-recovery', build)
    return root


def build(root):
    """A settled library: both stages enabled, some saved results, links and viewed materials."""
    store = Store(root, lambda _: None)
    feeds = [
        subscription_action(
            store,
            'add_feed',
            AddFeed(url=f'https://fixture.test/{n}', title=f'Feed {n}', folder='Folder', verification='synthetic'),
        )['id']
        for n in range(2)
    ]
    storage_action(
        store,
        'configure_processor',
        ProcessorConfig(endpoint='http://localhost:9931', model='local:latest', local_execution=True),
    )
    subscription_action(
        store,
        'update_settings',
        'oko',
        'global',
        Overrides(theses=True, prompt_filters='Keep useful text', processor='llamacpp'),
    )
    subscription_action(store, 'update_settings', 'feed', feeds[1], Overrides(theses=False, prompt_filters=''))
    with transaction(store.db):
        store.db.executemany(
            """INSERT INTO publications(id,url,platform,external_id,feed_id,published_at,discovered_at,title,content,status,viewed)
            VALUES (%s,%s,'other_web',%s,%s,%s,%s,%s,%s::jsonb,'ready',%s::integer<>0)""",
            [
                (
                    item(n),
                    f'https://example.org/{n}',
                    f'https://example.org/{n}',
                    None if n == 39 else feeds[n % 2],
                    n,
                    n,
                    f'Title {n}',
                    body(f'Text {n}'),
                    n % 10 == 9,
                )
                for n in range(COUNT)
            ],
        )
        store.db.executemany(
            'INSERT INTO publication_links VALUES (%s,%s)', [(item(38), item(39)), (item(26), item(25))]
        )
        store.db.execute("INSERT INTO jobs(kind,item,status) SELECT 'fetch',id,'done' FROM publications")
        store.db.execute(
            """INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,mime_type,status)
            VALUES ('media',%s,'image','synthetic','image.jpg','image/jpeg','pending_download')""",
            (item(5),),
        )
        store.db.execute("INSERT INTO jobs(kind,item,status) VALUES ('download_media','media','failed')")
    with transaction(store.db):
        reconcile_settings(store, [item(n) for n in range(COUNT)])
    for number in (4, 6, 8, 10):
        with transaction(store.db):
            source = store.filters.input_hash(item(number))
            store.publications.accept_result(
                item(number), 'filter', source, dict(hidden=False, removed=[], reason='Useful'), None
            )
            store.db.execute("UPDATE jobs SET status='done' WHERE kind='filter' AND item=%s", (item(number),))
            store.processing.reconcile_accepted_item(item(number))
    store.db.close()
    # The first start settles facts that only a full recovery owns.
    Store(root, lambda _: None).db.close()


def saved(root):
    """Everything recovery owns, without occurrence identities and timestamps."""
    store = Store(root, lambda _: None, defer_recovery=True)
    try:
        return dict(
            publications=[
                tuple(dict(row).values())
                for row in store.db.execute("""SELECT id,status,filtered_content,summarized_content,processing_metadata,viewed
                FROM publications ORDER BY id""").fetchall()
            ],
            jobs=[
                tuple(dict(row).values())
                for row in store.db.execute("""SELECT kind,item,status,generation,payload::text,input_snapshot::text,reason_code,reason_message
                FROM jobs ORDER BY kind,item""").fetchall()
            ],
            problems=sorted(
                (row['identity'], json.loads(row['body'])['code'], json.dumps(json.loads(row['body'])['objects']))
                for row in store.db.execute(
                    'SELECT identity,body FROM reader_problems WHERE finished IS NULL'
                ).fetchall()
            ),
        )
    finally:
        store.db.close()


def drift(root):
    """Damage each kind of derived state that recovery repairs."""
    store = Store(root, lambda _: None, defer_recovery=True)
    with transaction(store.db):
        execute = store.db.execute
        execute("UPDATE publications SET status='pending_summary' WHERE id=ANY(%s)", ([item(1), item(9)],))
        execute("DELETE FROM jobs WHERE kind='filter' AND item=%s", (item(2),))
        # Changed source: a saved result and its dependent stage must be dropped.
        execute(
            'UPDATE publications SET content=%s::jsonb WHERE id=ANY(%s)',
            (body('Changed'), [item(4), item(12), item(39)]),
        )
        execute("UPDATE publications SET title='Changed title' WHERE id=%s", (item(6),))
        execute("UPDATE jobs SET payload=payload-'input_revision' WHERE item=%s AND kind='filter'", (item(8),))
        execute("UPDATE jobs SET status='pending' WHERE kind='theses' AND item=%s", (item(3),))
        execute("UPDATE jobs SET status='blocked' WHERE kind='filter' AND item=%s", (item(14),))
        execute(
            "UPDATE jobs SET status='blocked',payload=payload||'{\"preclaim_blocked\":true}' WHERE kind='filter' AND item=%s",
            (item(16),),
        )
        execute("UPDATE jobs SET status='cancelled' WHERE kind='filter' AND item=%s", (item(18),))
        execute(
            'UPDATE jobs SET input_snapshot=\'{"input_hash":"old"}\' WHERE kind=\'theses\' AND item=%s', (item(10),)
        )
        execute("UPDATE publications SET content='{}'::jsonb,status='pending_collection' WHERE id=%s", (item(20),))
        # A parent settled against its child's stale status, both within one batch.
        execute("UPDATE publications SET status='pending_collection' WHERE id=ANY(%s)", ([item(25), item(26)],))
        execute("DELETE FROM jobs WHERE kind IN ('filter','theses') AND item=%s", (item(26),))
        # A settled Job whose shared problem has not been published yet.
        execute(
            "UPDATE jobs SET reason_code='processor-config',reason_message='Configure' WHERE kind='filter' AND item=%s",
            (item(22),),
        )
        execute("DELETE FROM reader_problems WHERE identity LIKE 'incomplete:%%'")
    store.db.close()


def recover_individually(root):
    """The reference: every publication owns one unconditional transaction."""
    store = Store(root, lambda _: None, defer_recovery=True)
    with transaction(store.db):
        list(store.jobs.backfill_processing_steps())
    for number in range(COUNT):
        with transaction(store.db):
            store.processing.reconcile_item(item(number))
    store.db.close()


def copy(source, target):
    clone_database(source, target)
    return target


def test_batched_recovery_matches_individual_reconciliation(library, tmp_path):
    settled = saved(library)
    drift(library)
    damaged = saved(library)
    reference = copy(library, tmp_path / 'reference')
    recover_individually(reference)
    Store(library, lambda _: None).db.close()
    result = saved(library)
    assert result == saved(reference)
    assert result != damaged
    assert 'processor-config' in {problem[1] for problem in result['problems']} - {
        problem[1] for problem in damaged['problems']
    }
    # The incomplete material kept no Job change, yet its problem is restored.
    incomplete = [
        [problem for problem in value['problems'] if problem[1] == 'material-incomplete']
        for value in (settled, damaged, result)
    ]
    assert incomplete[0] == incomplete[2] != [] and incomplete[1] == []


def test_unchanged_library_is_confirmed_without_individual_transactions(library, monkeypatch):
    before = saved(library)
    individual = []
    reconcile = processing_coordination.ProcessingState.reconcile_item
    monkeypatch.setattr(
        processing_coordination.ProcessingState,
        'reconcile_item',
        lambda self, identity: (individual.append(identity), reconcile(self, identity)),
    )
    store = Store(library, lambda _: None, defer_recovery=True)
    steps = 0
    while True:
        with transaction(store.db):
            if not store.recover_step():
                break
        steps += 1
    store.db.close()
    assert individual == []
    assert steps == COUNT / 8
    assert saved(library) == before


@pytest.mark.parametrize('steps', [1, 2, 5])
def test_interrupted_recovery_finishes_after_restart(library, tmp_path, steps):
    drift(library)
    reference = copy(library, tmp_path / 'reference')
    recover_individually(reference)
    store = Store(library, lambda _: None, defer_recovery=True)
    for _ in range(steps):
        with transaction(store.db):
            assert store.recover_step()
    # A failure inside the next step keeps only the committed steps.
    with pytest.raises(RuntimeError, match='synthetic'), transaction(store.db):
        store.recover_step()
        raise RuntimeError('synthetic interruption')
    store.close_recovery()
    store.db.close()
    Store(library, lambda _: None).db.close()
    assert saved(library) == saved(reference)


def test_settings_changed_between_batch_check_and_its_changes_win(library, monkeypatch):
    drift(library)
    waiting = []
    confirm = processing_batch.confirm_settled
    monkeypatch.setattr(
        processing_batch, 'confirm_settled', lambda *args: waiting.extend(changed := confirm(*args)) or changed
    )
    store = Store(library, lambda _: None, defer_recovery=True)
    while not waiting:
        with transaction(store.db):
            assert store.recover_step()
    subscription_action(store, 'update_settings', 'oko', 'global', Overrides(theses=False, prompt_filters=''))
    storage_action(store, 'settings_changed')
    while True:
        with transaction(store.db):
            if not store.recover_step():
                break
    active = [
        tuple(dict(row).values())
        for row in store.db.execute("""SELECT j.item,j.kind FROM jobs j JOIN publications p ON p.id=j.item
        WHERE j.kind IN ('filter','theses') AND j.status='pending' AND p.content ? 'blocks'""").fetchall()
    ]
    store.db.close()
    assert active == []


def test_workers_start_only_after_every_batch_is_reconciled(library, monkeypatch):
    drift(library)
    started = []
    run = CollectionWorker.run

    async def observed(self):
        store = self.execution.require_store()
        started.append(
            (
                store.processing.recovering,
                store.db.execute('SELECT status FROM publications WHERE id=%s', (item(1),)).fetchone()[0],
            )
        )
        await run(self)

    monkeypatch.setattr(CollectionWorker, 'run', observed)
    with TestClient(create_app(library, token='test', api_only=True)):
        deadline = time.monotonic() + 10
        while not started:
            assert time.monotonic() < deadline
            time.sleep(0.02)
    assert started == [(False, 'ready')]
