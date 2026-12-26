"""API validation and generated libraries from exact Git-index inputs."""

import json
import re

import pytest

from scripts.api import contract


def probe():
    return {
        'type': 'object',
        'required': ['value'],
        'properties': {'value': {'type': 'string'}, 'title': {'type': 'string'}},
        'additionalProperties': False,
        'examples': [{'value': 'fixture'}],
    }


def documents(tmp_path):
    from tests.support.build_tools import api_document

    value = api_document()
    value['components']['schemas']['GovernanceProbe'] = probe()
    spec, baseline = tmp_path / 'spec.json', tmp_path / 'baseline.json'
    for path in (spec, baseline):
        path.write_text(json.dumps(value))
    return value, spec, baseline


def test_missing_and_dynamic_remote_references_fail_before_validation(tmp_path):
    value, spec, _ = documents(tmp_path)
    schema = value['components']['schemas']['GovernanceProbe']['properties']['value']
    for reference in [
        {'$ref': '#/components/schemas/Absent'},
        {'$ref': 'https://example.invalid/private'},
        {'$dynamicRef': 'https://example.invalid/private'},
    ]:
        schema.clear()
        schema.update(reference)
        spec.write_text(json.dumps(value))
        with pytest.raises(ValueError, match='reference'):
            contract(spec)


@pytest.mark.parametrize(
    'fault,location',
    [
        ('missing_schema', 'schema GovernanceProbe'),
        ('invalid_schema', 'schema GovernanceProbe'),
        ('invalid_format', 'schema GovernanceProbe'),
        ('missing_response', 'GET /api/probe response 200 application/json'),
        ('invalid_response', 'GET /api/probe response 200 application/json'),
        ('invalid_named_response', 'GET /api/probe response 200 application/json'),
    ],
)
def test_contract_rejects_bad_examples(tmp_path, fault, location):
    value, spec, _ = documents(tmp_path)
    schema = value['components']['schemas']['GovernanceProbe']
    response = value['paths']['/api/probe']['get']['responses']['200']['content']['application/json']
    if fault == 'missing_schema':
        del schema['examples']
    elif fault == 'invalid_schema':
        schema['examples'] = [{'value': 42}]
    elif fault == 'invalid_format':
        schema['properties']['value']['format'] = 'date-time'
    elif fault == 'missing_response':
        del response['example']
    elif fault == 'invalid_response':
        response['example'] = {'value': 42}
    else:
        del response['example']
        response['examples'] = {'valid': {'value': {'value': 'fixture'}}, 'invalid': {'value': {}}}
    spec.write_text(json.dumps(value))
    with pytest.raises(ValueError, match=re.escape(location)):
        contract(spec)
