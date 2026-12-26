from fastapi.testclient import TestClient

from oko.collection.contracts import DiscoveryResult, SourceError
from tests.support.app import create_app
from tests.support.codex import CodexService, configure_codex
from tests.support.presence import presence
from tests.support.reader import HEADERS, wait_for
from tests.support.source import publication
from tests.support.synthetic_material import material as Material
from tests.support.v3 import TestClient as SchemaClient


class FailedDownloads:
    changes = None
    fixed = False

    async def discover(self, cursor):
        return DiscoveryResult(
            tuple(
                [publication('https://source.test/one', 1800000000), publication('https://source.test/two', 1800000001)]
                if cursor is None
                else []
            ),
            'done',
        )

    async def fetch(self, publication):
        if not self.fixed:
            raise SourceError('Синтетический сбой загрузки', code='source-connection')
        return Material('Заголовок ' + publication.url.rstrip('/').rsplit('/', 1)[-1], 'Текст')


def test_source_failures_group_objects_and_retry_is_not_completion(tmp_path):
    source = FailedDownloads()
    with TestClient(create_app(tmp_path, token='test', source=source), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
        presence(client, 'reader')
        state = wait_for(
            client,
            lambda: (
                state
                if len((state := client.get('/api/v3/status/details').json())['problems']['current'])
                and len(state['problems']['current']) == 1
                and len(state['problems']['current'][0]['affected']) == 2
                else None
            ),
        )
        problem = state['problems']['current'][0]
        assert problem['code'] == 'source_unavailable'
        assert problem['recovery'][0]['kind'] == 'retry_material'
        assert state['problems']['count'] == 1
        assert {o['kind'] for o in problem['affected']} == {'material'}
        item = problem['affected'][0]['material_id']
        assert client.post('/api/v3/materials/' + item + '/retry').status_code == 200
        retrying = client.get('/api/v3/status/details').json()['problems']
        assert retrying['count'] == 1
        assert retrying['current'][0]['id'] == problem['id']
        source.fixed = True
        for obj in problem['affected']:
            client.post('/api/v3/materials/' + obj.get('material_id') + '/retry')
        wait_for(client, lambda: client.get('/api/v3/status/details').json()['problems']['count'] == 0)


def test_missing_model_is_one_current_problem_and_settings_fix_it(tmp_path):
    with SchemaClient(create_app(tmp_path, token='test', codex_client=CodexService()), headers=HEADERS) as client:
        client.patch('/api/v3/settings/oko/global', json={'theses': True})
        response = client.get('/api/v3/status/details')
        assert response.status_code == 200
        problems = response.json()['problems']
        assert len(problems['current']) == 1
        problem = problems['current'][0]
        assert problem['code'] == 'processor_not_configured'
        assert problem['recovery'] == [{'kind': 'configure_processor', 'processor_id': 'codex'}]
        assert problem['affected'] == [{'kind': 'processor', 'processor_id': 'codex'}]
        assert problems['count'] == 1
        configure_codex(client)
        fixed = client.get('/api/v3/status/details').json()['problems']
        assert fixed['current'] == []
        assert fixed['count'] == 0


def test_viewing_preserves_scoped_diagnostic_content_on_server_and_disk(tmp_path):
    from tests.support.reader import setup_reader
    from tests.support.synthetic_source import SyntheticSource

    with TestClient(create_app(tmp_path, token='test', source=SyntheticSource()), headers=HEADERS) as client:
        item = setup_reader(client, theses=False)
        title = client.get('/api/v3/publication/' + item).json()['title']
        assert (
            client.post(
                '/api/v3/diagnostics', json={'source': 'material', 'message': title, 'material_ids': [item]}
            ).status_code
            == 200
        )
        assert title in client.get('/api/v3/diagnostics').text
        assert client.post('/api/v3/materials/' + item + '/viewed').status_code == 200
        assert title in client.get('/api/v3/diagnostics').text
        assert title in (tmp_path / 'debug.json').read_text()


def test_collection_recovery_target_is_admitted_and_only_schedules_that_feed(tmp_path):
    import httpx

    calls = []

    def reply(request):
        calls.append(request.url.host)
        return httpx.Response(200, text='<rss><channel><title>Source</title></channel></rss>')

    with SchemaClient(
        create_app(tmp_path, token='test', api_only=True, rss_enabled=True, rss_transport=httpx.MockTransport(reply)),
        headers=HEADERS,
    ) as client:
        for host in ['one.test', 'two.test']:
            checked = client.post('/api/v3/feeds/verify', json={'url': 'https://' + host + '/feed'}).json()
            assert (
                client.post(
                    '/api/v3/feeds',
                    json={
                        'url': checked['candidate']['url'],
                        'verification': checked['verification'],
                        'title': host,
                        'folder': 'Sources',
                    },
                ).status_code
                == 200
            )

        def complete_feeds():
            feeds = client.get('/api/v3/subscriptions').json()['feeds']
            return feeds if len(feeds) == 2 and all(f['history']['state'] == 'complete' for f in feeds) else None

        feeds = wait_for(client, complete_feeds)
        target = next(f['id'] for f in feeds if f['title'] == 'one.test')
        calls.clear()
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': target}).status_code == 200
        wait_for(client, lambda: calls)
        assert set(calls) == {'one.test'}
        assert client.post('/api/v3/collect', json={'scope': 'feed', 'feed_id': 'missing'}).status_code == 404
        assert client.post('/api/v3/collect', json={'scope': 'folder', 'folder_id': 'all'}).status_code == 404
