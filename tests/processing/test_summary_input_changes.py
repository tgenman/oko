import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

from oko.collection.adapters import ExternalKey, ExternalReference, Platform
from oko.storage.transaction import transaction
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import CodexService, allow_codex, configure_codex
from tests.support.collection_acceptance import apply_simulated_collection, running_collection_job
from tests.support.models import summary_model
from tests.support.publications import reason, summary
from tests.support.reader import HEADERS, Clock, setup_reader, wait_for
from tests.support.source import StructuredSource
from tests.support.storage import stored_publication
from tests.support.synthetic_material import material as Material
from tests.support.synthetic_source import SyntheticSource


class GatedModel:
    def __init__(self):
        self.started = threading.Event()
        self.old_done = threading.Event()
        self.release_old = threading.Event()
        self.release_new = threading.Event()
        self.count = 0
        self.native = summary_model([])

    async def __call__(self, request):
        self.count += 1
        first = self.count == 1
        self.started.set()
        gate = self.release_old if first else self.release_new
        while not gate.is_set():
            await asyncio.sleep(0.01)
        response = self.native.handler(request)
        if first:
            self.old_done.set()
        return response


@pytest.mark.parametrize('field', ['url', 'body', 'linked_title'])
def test_late_summary_is_rejected_after_input_roundtrip(tmp_path, field):
    model = GatedModel()
    app = create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(model))
    try:
        with TestClient(app, headers=HEADERS) as client:
            item = setup_reader(client, theses=True)

            def link():
                store = app.state.host.require_store()
                with transaction(store.db):
                    store.db.execute(
                        """INSERT INTO publications(id,url,platform,external_id,status,content,title,discovered_at)
                        SELECT 'linked','https://example.org/linked','other_web','linked','ready',content,'Old title',discovered_at FROM publications WHERE id=%s""",
                        (item,),
                    )
                    store.db.execute(
                        "INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,'linked')",
                        (item,),
                    )
                    store.processing.reconcile_accepted_item(item)

            if field == 'linked_title':
                # Only the parent may start a summary while its linked title changes.
                others = [card['id'] for card in client.get('/api/v3/cards').json()['items'] if card['id'] != item]
                assert client.post('/api/v3/cards/read', json={'ids': others}).status_code == 204
                client.portal.call(link)
            allow_codex(client)
            client.patch('/api/v3/settings/oko/global', json={'theses': True})
            assert model.started.wait(3)
            old_task = client.portal.call(lambda: [app.state.host.jobs._ai])[0]
            active_job = client.portal.call(lambda: app.state.host.jobs._ai_job)
            assert old_task is not None and active_job is not None
            item = active_job.item

            def change():
                store = app.state.host.require_store()
                if field != 'url':
                    return change_content(store, 'linked' if field == 'linked_title' else item, field)
                row = store.db.execute(
                    'SELECT platform,external_id,url FROM publications WHERE id=%s', (item,)
                ).fetchone()
                key = ExternalKey(Platform(row['platform']), row['external_id'])
                for url in ('https://example.test/changed', row['url']):
                    with transaction(store.db):
                        store.publications.identify(item, ExternalReference(key, url))

            client.portal.call(change)
            model.release_old.set()
            assert model.old_done.wait(3)

            async def wait_old():
                await asyncio.shield(old_task)

            client.portal.call(wait_old)
            response = client.get('/api/v3/publication/' + item)
            assert response.status_code == 200 and summary(response.json()) is None
            assert response.json()['summarized_content'].get('points') is None
    finally:
        model.release_old.set()
        model.release_new.set()


def change_content(store, item, field):
    original = stored_publication(store, item)
    assert original is not None
    row = store.db.execute('SELECT title,content FROM publications WHERE id=%s', (item,)).fetchone()
    text = '\n\n'.join(
        block['text'] for block in row['content']['blocks'] if block['type'] == 'text' and block['role'] == 'body'
    )
    initial = (row['title'], text)
    changed = ('New title', text) if field == 'linked_title' else (row['title'], 'Changed input')
    for title, body in (changed, initial):
        with transaction(store.db):
            material = StructuredSource(None).describe(stored_publication(store, item), Material(title, body))
            job = running_collection_job(store, 'fetch', item)
            _, effects = store.collected_publication.accept_content(item, material)
            apply_simulated_collection(store, effects, job=job)


def test_forbidden_processing_waits_for_settings_without_errors_or_timed_retry(tmp_path):
    clock = Clock()
    model = CodexService()
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', api_only=True, clock=clock, codex_client=model),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        configure_codex(client)
        clock.now += 1
        items = [card['id'] for card in read_all_cards(client, '/api/v3/cards')]

        def blocked_materials():
            materials = [client.get('/api/v3/publication/' + identity).json() for identity in items]
            return materials if all('Запрещена публичная' in (reason(m, 'theses') or '') for m in materials) else None

        # The counter below covers every Demo publication, not just the first.
        blocked = wait_for(client, blocked_materials)
        assert all(reason(m, 'theses') is not None for m in blocked)
        from tests.support.storage import database

        with database(tmp_path) as db:
            before_reason = db.execute(
                "SELECT reason_message FROM jobs WHERE kind='theses' AND item=%s", (item,)
            ).fetchone()[0]
            db.execute(
                "UPDATE jobs SET reason_message='Current processing reason' WHERE kind='theses' AND item=%s", (item,)
            )
        assert reason(client.get('/api/v3/publication/' + item).json(), 'theses') == 'Current processing reason'
        with database(tmp_path) as db:
            db.execute("UPDATE jobs SET reason_message=%s WHERE kind='theses' AND item=%s", (before_reason, item))
        assert client.get('/api/v3/status/details').json()['diagnostic_count'] == 0
        waiting = [
            w for w in client.get('/api/v3/status/details').json()['work'] if w.get('reason') == 'public_ai_not_allowed'
        ]
        assert waiting and all(w.get('retry_at') is None for w in waiting)
        assert not any(
            p['code'] == 'public_ai_not_allowed'
            for p in client.get('/api/v3/status/details').json()['problems']['current']
        )
        from tests.support.storage import database

        with database(tmp_path) as db:
            before = db.execute("SELECT sum(attempt) FROM jobs WHERE kind='theses'").fetchone()[0]
            clock.now += 1000
            time.sleep(0.15)
            assert db.execute("SELECT sum(attempt) FROM jobs WHERE kind='theses'").fetchone()[0] == before
        assert not model.inputs
        client.patch('/api/v3/feeds/fixture', json={'public_ai': True})
        clock.now += 1
        wait_for(client, lambda: summary(client.get('/api/v3/publication/' + item).json()))
        assert model.inputs
