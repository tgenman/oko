"""Acceptance at the contract build CLI and existing reader HTTP boundaries."""

import json
from functools import lru_cache
from pathlib import Path

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from tests.support.app import create_app

ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def bundled():
    return json.loads((ROOT / 'oko/reader/generated/openapi.json').read_text())


def validate_reply(spec, path, method, response):
    schema = spec['paths'][path][method]['responses'][str(response.status_code)]['content']['application/json'][
        'schema'
    ]
    Draft202012Validator(dict(schema, components=spec['components'])).validate(response.json())


def test_v3_contract_covers_all_real_reader_routes_and_responses(tmp_path):
    spec = bundled()
    with TestClient(create_app(tmp_path, token='synthetic')) as client:
        routes = {
            (path, method)
            for path, methods in client.app.openapi()['paths'].items()
            if path.startswith('/api/v3/')
            for method in methods
            if method in {'get', 'post', 'put', 'patch', 'delete'}
        }
        described = {
            (path, method)
            for path, operations in spec['paths'].items()
            for method in operations
            if method in {'get', 'post', 'put', 'patch', 'delete'}
        }
        assert described == routes
        assert len(
            {operation['operationId'] for operations in spec['paths'].values() for operation in operations.values()}
        ) == len(routes)
        for path in [
            '/api/v3/status',
            '/api/v3/reading-composition',
            '/api/v3/cards',
            '/api/v3/subscriptions',
            '/api/v3/settings/oko/global',
            '/api/v3/settings/feed-refresh',
            '/api/v3/youtube',
            '/api/v3/diagnostics',
        ]:
            response = client.get(path, headers={'Authorization': 'Bearer synthetic'})
            assert response.status_code == 200
            validate_reply(
                spec,
                '/api/v3/settings/{scope}/{owner}' if path == '/api/v3/settings/oko/global' else path,
                'get',
                response,
            )
        response = client.get('/api/v3/status')
        assert response.status_code == 403
        validate_reply(spec, '/api/v3/status', 'get', response)
        response = client.patch(
            '/api/v3/settings/oko/global', json={'theses': 'wrong'}, headers={'Authorization': 'Bearer synthetic'}
        )
        assert response.status_code == 422
        validate_reply(spec, '/api/v3/settings/{scope}/{owner}', 'patch', response)
