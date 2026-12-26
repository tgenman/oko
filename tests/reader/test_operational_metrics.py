"""Operational credentials cannot become reader credentials or expose inputs."""

import json
import time

import httpx
from fastapi.testclient import TestClient

from oko.observability import event
from tests.support.app import create_app
from tests.support.cards import read_all_cards

TOKEN = 'synthetic-metrics-credential-00000000000000'


def test_metrics_have_a_separate_read_only_authorization_boundary(tmp_path):
    app = create_app(tmp_path, api_only=True, public_url='https://oko.observer', token='service', metrics_token=TOKEN)
    with TestClient(app, base_url='https://oko.observer', client=('198.51.100.9', 5000)) as client:
        assert client.get('/metrics').status_code == 403
        assert client.get('/metrics', headers={'Authorization': 'Bearer service'}).status_code == 403
        headers = {'Authorization': 'Bearer ' + TOKEN}
        response = client.get('/metrics', headers=headers)
        assert response.status_code == 200 and 'text/plain' in response.headers['content-type']
        assert 'oko_store_available 1.0' in response.text
        assert TOKEN not in response.text
        assert client.get('/metrics', headers=dict(headers, Host='reader:8765')).status_code == 200
        assert client.get('/metrics', headers=dict(headers, Host='evil.example')).status_code == 403
        assert client.get('/metrics', headers=dict(headers, Origin='https://evil.example')).status_code == 403
        assert client.get('/api/v3/status', headers=headers).status_code == 403
        assert (
            client.put(
                '/api/v3/power', json={'enabled': False}, headers=dict(headers, Origin='https://oko.observer')
            ).status_code
            == 403
        )
        assert client.get('/api/v3/status', headers=dict(headers, Host='reader:8765')).status_code == 403
        assert client.post('/metrics', headers=headers).status_code == 405


def test_real_collection_attempts_export_timings_without_source_contents(tmp_path, capsys):
    canary = 'PRIVATE-ARTICLE-CONTENT-CANARY'
    feed = (
        '<rss version="2.0"><channel><title>Private title</title><item><guid>one</guid>'
        '<link>https://source.example/post</link><title>Private title</title><description>' + canary + '</description>'
        '</item></channel></rss>'
    )

    def response(request):
        return httpx.Response(
            200,
            text=feed if request.url.path == '/feed' else '<article>' + canary + '</article>',
            headers={'content-type': 'application/rss+xml' if request.url.path == '/feed' else 'text/html'},
        )

    app = create_app(
        tmp_path,
        api_only=True,
        token='service',
        metrics_token=TOKEN,
        rss_enabled=True,
        rss_transport=httpx.MockTransport(response),
    )
    with TestClient(app, headers={'Authorization': 'Bearer service'}) as client:
        assert (
            client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''}).status_code == 200
        )
        assert client.put('/api/v3/power', json={'enabled': True}).status_code == 200
        checked = client.post('/api/v3/feeds/verify', json={'url': 'https://source.example/feed'}).json()
        assert checked['state'] == 'new'
        added = client.post(
            '/api/v3/feeds',
            json={
                'url': checked['candidate']['url'],
                'verification': checked['verification'],
                'title': 'Private title',
                'folder': 'Fixture',
                'initial_history': {'mode': 'count', 'count': '1'},
            },
        )
        assert added.status_code == 200
        deadline = time.monotonic() + 5
        while True:
            cards = read_all_cards(client, '/api/v3/cards')
            if (
                cards
                and client.get('/api/v3/publication/' + cards[0]['id']).json()['content'].get('blocks') is not None
            ):
                break
            assert time.monotonic() < deadline
            time.sleep(0.02)
        response = client.get(
            '/api/v3/publication/private-publication-identifier', headers={'Authorization': 'Bearer service'}
        )
        assert response.status_code in (404, 422)
        client.get('/unmatched-secret-url?private_key=never-export-this')
        text = client.get('/metrics', headers={'Authorization': 'Bearer ' + TOKEN}).text
        assert '/api/v3/publication/{item}' in text
        assert 'private-publication-identifier' not in text
        assert 'never-export-this' not in text and 'unmatched-secret-url' not in text
        assert 'oko_work_attempt_duration_seconds_count{kind="discover"}' in text
        assert 'oko_work_attempts_total{kind="discover",outcome="returned"}' in text
        assert canary not in text and 'Private title' not in text
    captured = capsys.readouterr()
    assert canary not in captured.err and 'Private title' not in captured.err
    events = [json.loads(line) for line in captured.err.splitlines() if line.startswith('{')]
    assert any(e['event'] == 'job_started' and e.get('job_id') for e in events)
    assert any(e['event'] == 'job_finished' and 'elapsed_seconds' in e for e in events)


def test_work_alert_distinguishes_terminal_objects_from_actionable_groups(tmp_path):
    from tests.support.storage import database

    app = create_app(tmp_path, api_only=True, token='service', metrics_token=TOKEN)
    with TestClient(app) as client:

        def metrics():
            return client.get('/metrics', headers={'Authorization': 'Bearer ' + TOKEN}).text

        with database(tmp_path) as db:
            db.execute("""INSERT INTO publications(id,platform,external_id)
                SELECT id,'rss',id FROM unnest(ARRAY['c','d','g','h','i','k','l']) id""")
            db.execute("""INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status)
                SELECT id,'c',id,'','photo','unavailable' FROM unnest(ARRAY['a','b','j','m']) id""")
            db.execute("""INSERT INTO jobs(kind,item,status,reason_code) VALUES
                ('download_media','a','unavailable','media_unavailable'),
                ('download_media','b','unavailable','media-unavailable'),
                ('fetch','c','unavailable','post-web-unavailable'),
                ('fetch','d','unavailable','source_unavailable'),
                ('fetch','k','unavailable','source-unavailable'),
                ('fetch','l','unavailable','media_unavailable'),
                ('download_media','m','pending','media-unavailable'),
                ('discover','e','pending','youtube-admission')""")
        quiet = metrics()
        for kind in ('media', 'fetch', 'discover'):
            assert f'oko_work_problem_groups_current{{kind="{kind}"}} 0.0' in quiet
        assert 'oko_jobs_current{kind="discover",state="pending"} 1.0' in quiet
        with database(tmp_path) as db:
            db.execute("""INSERT INTO jobs(kind,item,status,reason_code) VALUES
                ('discover','f','unavailable','source_unavailable'),
                ('filter','g','failed','model-invalid'),
                ('theses','h','unavailable','source_unavailable'),
                ('fetch','i','unavailable','unexpected-code'),
                ('download_media','j','failed','media_unavailable')""")
        active = metrics()
        assert 'oko_work_problem_groups_current{kind="media"} 1.0' in active
        with database(tmp_path) as db:
            db.execute("DELETE FROM jobs WHERE item='j'")
            db.execute("UPDATE jobs SET problem_since=extract(epoch FROM now()) WHERE item='m'")
        active = metrics()
        for kind in ('discover', 'filter', 'theses', 'fetch', 'media'):
            assert f'oko_work_problem_groups_current{{kind="{kind}"}} 1.0' in active


def test_event_includes_only_the_exception_type_on_failure(capsys):
    event('job_started', service='codex', kind='complete', job_id=1)
    event('job_finished', job_id=1, error=ValueError('private source text'))
    output = capsys.readouterr().err
    started, failed = map(json.loads, output.splitlines())
    assert started['kind'] == 'complete'
    assert 'error_type' not in started
    assert failed['error_type'] == 'ValueError'
    assert 'private source text' not in output
