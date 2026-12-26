from tests.support.codex import allow_codex
from tests.support.codex import CodexService
from tests.support.publications import summary
import asyncio, threading
from fastapi.testclient import TestClient
from oko.collection.adapters import ExternalKey, ExternalReference, Platform
from tests.support.synthetic_source import SyntheticSource
from oko.storage.transaction import transaction
from tests.support.app import create_app
from tests.support.models import summary_model
from tests.support.reader import HEADERS, setup_reader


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


def test_http_does_not_publish_late_summary_after_url_roundtrip(tmp_path):
    model = GatedModel()
    app = create_app(tmp_path, source=SyntheticSource(), token='test', codex_client=CodexService(model))
    try:
        with TestClient(app, headers=HEADERS) as client:
            item = setup_reader(client, theses=True)
            allow_codex(client)
            client.patch('/api/v3/settings/oko/global', json={'theses': True})
            assert model.started.wait(3)
            old_task = client.portal.call(lambda: [app.state.host.jobs._ai])[0]
            assert old_task is not None

            def change():
                store = app.state.host.require_store()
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
    finally:
        model.release_old.set()
        model.release_new.set()
