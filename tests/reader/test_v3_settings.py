import psycopg
from fastapi.testclient import TestClient

from oko.processing.contracts import ProcessingError
from tests.support.app import create_app
from tests.support.codex import Models, configuration
from tests.support.presence import presence
from tests.support.reader import HEADERS
from tests.support.synthetic_source import SyntheticSource


def test_settings_edit_rollback_and_restart_keep_one_effective_value(tmp_path, postgres_url):
    armed = False

    def fault(point):
        if armed and point == 'settings_after_values':
            raise RuntimeError('synthetic interrupted settings action')

    def app():
        return create_app(tmp_path, token='test', api_only=True, database_url=postgres_url, fault=fault)

    path = '/api/v3/settings/oko/global'
    with TestClient(app(), headers=HEADERS) as client:
        saved = client.patch(path, json={'theses': True, 'prompt_filters': 'Keep useful text'})
        assert saved.status_code == 200, saved.text
        assert saved.json()['effective']['theses']['value'] is True
        armed = True
        failed = client.patch(path, json={'theses': False, 'prompt_filters': 'Discard'})
        assert failed.status_code == 500
        current = client.get(path).json()['effective']
        assert current['theses']['value'] is True
        assert current['prompt_filters']['value'] == 'Keep useful text'
        armed = False
    with TestClient(app(), headers=HEADERS) as client:
        current = client.get(path).json()['effective']
        assert current['theses']['value'] is True
        assert current['prompt_filters']['value'] == 'Keep useful text'
        reset = client.patch(path, json={'theses': None, 'prompt_filters': None})
        assert reset.status_code == 200
        assert reset.json()['effective']['theses']['origin'] == {'scope': 'default'}
    with TestClient(app(), headers=HEADERS) as client:
        assert client.get(path).json()['effective']['theses']['origin'] == {'scope': 'default'}


def test_http_inherited_settings_use_one_consistent_database_snapshot(tmp_path, postgres_url):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    app = create_app(tmp_path, token='test', api_only=True, source=SyntheticSource(), database_url=postgres_url)
    with TestClient(app, headers=HEADERS) as client, psycopg.connect(postgres_url) as writer:
        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
        folder = client.get('/api/v3/subscriptions').json()['feeds'][0]['folder_id']
        assert client.patch('/api/v3/settings/oko/global', json={'theses': False}).status_code == 200
        path = '/api/v3/settings/folder/' + folder
        assert client.patch(path, json={'prompt_filters': 'before'}).status_code == 200
        entered, release = threading.Event(), threading.Event()

        def trace(query):
            if 'SELECT field, value FROM settings' in query and not entered.is_set():
                entered.set()
                assert release.wait(5)

        client.portal.call(lambda: setattr(app.state.host.require_store().db, 'trace', trace))
        try:
            with ThreadPoolExecutor() as pool:
                pending = pool.submit(client.get, path)
                assert entered.wait(5)
                writer.execute(
                    "UPDATE settings SET value='true' WHERE folder_id IS NULL AND feed_id IS NULL AND field='theses'"
                )
                writer.execute(
                    "UPDATE settings SET value=%s WHERE folder_id=%s AND feed_id IS NULL AND field='prompt_filters'",
                    ('"after"', folder),
                )
                writer.commit()
                release.set()
                result = pending.result(5)
            assert result.status_code == 200, result.text
            assert result.json()['effective']['theses']['value'] is False
            assert result.json()['effective']['prompt_filters']['value'] == 'before'
        finally:
            release.set()
            client.portal.call(lambda: setattr(app.state.host.require_store().db, 'trace', None))


def test_reader_without_a_socket_reports_disconnected(tmp_path):
    from oko.processing.codex import DisconnectedCodex

    app = create_app(tmp_path, token='test', api_only=True, codex_client=DisconnectedCodex())
    with TestClient(app, headers=HEADERS) as client:
        assert client.get('/api/v3/processors/codex').json()['availability']['message'] == 'Codex не подключён'
        result = client.post('/api/v3/processors/codex/check')
        assert result.status_code == 200
        assert result.json()['state'] == 'unavailable'
        assert result.json()['message'] == 'Codex не подключён'
        assert client.get('/api/v3/processors/codex/models').status_code == 503


def test_settings_validate_inheritance_and_reset(tmp_path):
    with TestClient(
        create_app(tmp_path, token='test', api_only=True, source=SyntheticSource()), headers=HEADERS
    ) as client:
        path = '/api/v3/settings/oko/global'
        before = client.get(path)
        assert before.status_code == 200, before.text
        assert client.patch(path, json={'processor': 'codex'}).status_code == 422
        assert 'processor' not in before.json()['effective']
        assert before.json()['effective']['theses']['origin'] == {'scope': 'default'}
        saved = client.patch(path, json={'theses': False})
        assert saved.status_code == 200, saved.text
        assert saved.json()['effective']['theses'] == {'value': False, 'origin': {'scope': 'oko', 'owner': 'global'}}
        assert client.patch(path, json={'theses': None}).json()['effective']['theses']['origin'] == {'scope': 'default'}
        assert client.patch(path, json={'theses': 'false'}).status_code == 422
        assert client.get('/api/v3/settings/oko/other').status_code == 400
        assert client.get('/api/v3/settings/folder/missing').status_code == 404
        rejected = client.patch(path, json={'filter_enabled': True})
        assert rejected.status_code == 400, rejected.text
        assert client.get(path).json()['effective']['filter_enabled']['value'] is False
        valid = client.patch(path, json={'filter_enabled': True, 'prompt_filters': 'Keep useful text'})
        assert valid.status_code == 200, valid.text
        feed = client.get('/api/v3/subscriptions').json()['feeds'][0]
        folder_path = '/api/v3/settings/folder/' + feed['folder_id']
        rejected = client.patch(folder_path, json={'prompt_filters': ''})
        assert rejected.status_code == 400, rejected.text
        effective = client.get('/api/v3/settings/feed/' + feed['id']).json()['effective']
        assert effective['filter_enabled']['value'] is True
        assert effective['prompt_filters']['value'] == 'Keep useful text'
        assert client.patch(folder_path, json={'filter_enabled': False, 'prompt_filters': ''}).status_code == 200


def test_codex_configuration_and_checks(tmp_path):
    from tests.support.codex import CodexService

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, codex_client=CodexService()), headers=HEADERS
    ) as client:
        assert client.get('/api/v3/processors/codex').status_code == 200
        assert client.get('/api/v3/processors/codex/models').json()['models'][0]['model'] == 'synthetic'
        config = {key: {'model': 'synthetic', 'reasoning_effort': 'low', 'fast': False} for key in ('filter', 'theses')}
        saved = client.put('/api/v3/processors/codex', json=config)
        assert saved.status_code == 200, saved.text
        assert client.get('/api/v3/processors/codex').json()['configuration'] == config
        checked = client.post('/api/v3/processors/codex/check')
        assert checked.status_code == 200, checked.text
        assert checked.json()['state'] == 'available'
        invalid = {**config, 'theses': {**config['theses'], 'model': 'not-in-catalog'}}
        reply = client.put('/api/v3/processors/codex', json=invalid)
        assert reply.status_code == 400
        assert reply.json()['code'] == 'processor_choice_invalid'
        assert client.get('/api/v3/processors/codex').json()['configuration'] == config
        config['filter']['reasoning_effort'] = 'invalid'
        assert client.put('/api/v3/processors/codex', json=config).status_code == 400


def test_general_theses_off_youtube_defaults_on_with_public_ai_and_explicit_denial_survives(tmp_path):
    import httpx

    from tests.support.subscriptions import add_source
    from tests.support.youtube import feed_xml

    options = dict(
        token='test',
        api_only=True,
        rss_enabled=True,
        rss_transport=httpx.MockTransport(lambda request: httpx.Response(200, text=feed_xml())),
    )
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get('/api/v3/settings/oko/global').json()['effective']['theses']['value'] is False
        feed = add_source(client, 'https://www.youtube.com/feeds/videos.xml?channel_id=UCYO_jab_esuFRV4b17AJtAw')
        path = '/api/v3/settings/feed/' + feed['id']
        assert feed['public_ai'] is True
        assert client.get(path).json()['effective']['theses'] == {'value': True, 'origin': {'scope': 'default'}}
        client.patch('/api/v3/settings/folder/' + feed['folder_id'], json={'theses': False})
        assert client.get(path).json()['effective']['theses']['value'] is False
        client.patch('/api/v3/feeds/' + feed['id'], json={'public_ai': False})
    with TestClient(create_app(tmp_path, **options), headers=HEADERS) as client:
        assert client.get(path).json()['effective']['theses']['value'] is False
        assert client.get('/api/v3/subscriptions').json()['feeds'][0]['public_ai'] is False


def test_codex_choices_survive_invalid_edits_catalog_failure_and_restart(tmp_path):
    class Broken(Models):
        failed = False

        async def catalog(self):
            if self.failed:
                raise ProcessingError('Каталог недоступен')
            return await super().catalog()

    service = Broken()
    with TestClient(create_app(tmp_path, token='test', codex_client=service), headers=HEADERS) as client:
        presence(client, 'reader')
        assert client.get('/api/v3/processors/codex/models').json()['models'][0]['model'] == 'test-small'
        initial = configuration()
        initial['filter'] = dict(model='test-large', reasoning_effort='high', fast=False)
        assert client.put('/api/v3/processors/codex', json=initial).status_code == 200
        for model, effort, fast in [
            ('unknown', 'low', False),
            ('test-large', 'low', False),
            ('test-large', 'high', True),
        ]:
            assert client.put('/api/v3/processors/codex', json=configuration(model, effort, fast)).status_code == 400
            assert client.get('/api/v3/processors/codex').json()['configuration'] == initial
        service.failed = True
        assert client.get('/api/v3/processors/codex/models').status_code == 503
        assert client.put('/api/v3/processors/codex', json=configuration('test-large', 'high')).status_code == 503
        assert client.get('/api/v3/processors/codex').json()['configuration'] == initial
    with TestClient(create_app(tmp_path, token='test', codex_client=Models()), headers=HEADERS) as client:
        assert client.get('/api/v3/processors/codex').json()['configuration'] == initial
