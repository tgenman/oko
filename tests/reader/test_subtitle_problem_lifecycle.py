from tests.support.youtube_action import youtube_action
from tests.support.storage import Store
from oko.storage.transaction import transaction
from oko.domain.job import Job


def test_event_owned_subtitle_etag_changes_exactly_at_deadline(tmp_path, postgres_url):
    from fastapi.testclient import TestClient
    from tests.support.app import create_app
    from tests.support.reader import HEADERS

    clock = [100.0]
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True, wall_clock=lambda: clock[0])
    with TestClient(app, headers=HEADERS) as client:

        def setup():
            store = app.state.host.require_store()
            with transaction(store.db):
                store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('p','youtube','p')")
                store.db.execute(
                    "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES ('m','p','youtube:subtitles','x','f','pending_download')"
                )
                job = store.db.execute(
                    "INSERT INTO jobs(kind,item,status,generation) VALUES ('download_media','m','running',1) RETURNING id"
                ).fetchone()[0]
                youtube_action(store, 'start', 100)
                store.jobs.defer_captions(Job(job, 'download_media', 'm', 1), 100, 10, 'waiting')
            app.state.host.execution.reader_advance = None

        client.portal.call(setup)
        before = client.get('/api/v3/status/details')
        assert before.status_code == 200
        clock[0] = 109
        assert (
            client.get('/api/v3/status/details', headers={'If-None-Match': before.headers['etag']}).status_code == 304
        )
        clock[0] = 111
        after = client.get('/api/v3/status/details', headers={'If-None-Match': before.headers['etag']})
        assert after.status_code == 200
        assert len(after.json()['problems']['current']) > len(before.json()['problems']['current'])
        assert client.get('/api/v3/status/details', headers={'If-None-Match': after.headers['etag']}).status_code == 304
        client.portal.call(lambda: app.state.host.require_store().read_versions.advance(now=111, wall=111))
        assert client.get('/api/v3/status/details', headers={'If-None-Match': after.headers['etag']}).status_code == 304
