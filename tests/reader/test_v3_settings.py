from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.reader import HEADERS
from tests.support.synthetic_source import SyntheticSource


def test_reader_without_a_socket_reports_disconnected(tmp_path):
    from oko.reader.app import create_app as reader_app
    from tests.support.storage import database_url

    app = reader_app(tmp_path, token='test', api_only=True, database_url=database_url(tmp_path))
    with TestClient(app, headers=HEADERS) as client:
        assert client.get('/api/v3/processors/codex').json()['availability']['message'] == 'Codex не подключён'
        result = client.post('/api/v3/processors/codex/check')
        assert result.status_code == 200
        assert result.json()['state'] == 'unavailable'
        assert result.json()['message'] == 'Codex не подключён'
        assert client.get('/api/v3/processors/codex/models').status_code == 503


def test_settings_inheritance_reset(tmp_path):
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
        config['filter']['reasoning_effort'] = 'invalid'
        assert client.put('/api/v3/processors/codex', json=config).status_code == 400


def test_failed_edit_returns_error_and_preserves_saved_configuration(tmp_path):
    from tests.support.codex import CodexService

    with TestClient(
        create_app(tmp_path, token='test', api_only=True, codex_client=CodexService()), headers=HEADERS
    ) as client:
        config = {key: {'model': 'synthetic', 'reasoning_effort': 'low', 'fast': False} for key in ('filter', 'theses')}
        assert client.put('/api/v3/processors/codex', json=config).status_code == 200
        invalid = {**config, 'theses': {**config['theses'], 'model': 'not-in-catalog'}}
        reply = client.put('/api/v3/processors/codex', json=invalid)
        assert reply.status_code == 400
        assert reply.json()['code'] == 'processor_choice_invalid'
        assert client.get('/api/v3/processors/codex').json()['configuration'] == config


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


def test_enabling_filter_requires_effective_prompt_and_rolls_back_invalid_patch(tmp_path):
    with TestClient(
        create_app(tmp_path, token='test', api_only=True, source=SyntheticSource()), headers=HEADERS
    ) as client:
        path = '/api/v3/settings/oko/global'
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
