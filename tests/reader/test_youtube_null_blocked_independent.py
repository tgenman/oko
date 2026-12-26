from oko.execution import Execution
from tests.support.storage import Store


def test_nan_blocked_until_never_launches_caption_network(tmp_path, postgres_url, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import pytest

    from oko.domain.job import Job
    from oko.storage.transaction import transaction
    from oko.workers.collection import CaptionAttempt, CaptionsDeferred

    store = Store(tmp_path, lambda _: None, database_url=postgres_url, wall_clock=lambda: 100, clock=lambda: 10)
    monkeypatch.setattr(store.media, 'owner', lambda _: 'p')
    calls = []

    class Client:
        async def fetch(self, video):
            calls.append(video)
            return 'synthetic'

    try:
        with transaction(store.db):
            store.db.execute("INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1)")
            jid = store.db.execute("SELECT id FROM jobs WHERE item='m' AND kind='download_media'").fetchone()[0]
            store.db.execute("UPDATE youtube_access SET next_at=0,blocked_until='NaN'::float8 WHERE id=1")

        async def run():
            execution = Execution()
            execution._store = store
            worker = SimpleNamespace(
                execution=execution,
                _live=lambda: True,
                _clock=lambda: 10,
                _wall_clock=lambda: 100,
                _captions_active=None,
                _youtube_captions=Client(),
            )
            with pytest.raises(CaptionsDeferred):
                await CaptionAttempt(worker, store.queue, Job(jid, 'download_media', 'm', 1)).fetch('video')

        asyncio.run(run())
        assert not calls
    finally:
        store.db.close()
