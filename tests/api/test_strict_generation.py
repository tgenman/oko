"""Generated wire guarantees exercised through the generator command."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope='module')
def generated_library(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('strict-wire')
    document = {
        'openapi': '3.1.0',
        'info': {'title': 'Strict primitives', 'version': '3.0.0'},
        'paths': {},
        'components': {
            'schemas': {
                'EventTime': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['occurred_at'],
                    'properties': {'occurred_at': {'type': 'string', 'format': 'date-time'}},
                },
                'Timestamp': {'type': 'string', 'format': 'date-time'},
                'NullableTimestamp': {'anyOf': [{'type': 'string', 'format': 'date-time'}, {'type': 'null'}]},
                'TimestampList': {'type': 'array', 'items': {'type': 'string', 'format': 'date-time'}},
                'BooleanConstant': {'type': 'boolean', 'const': True},
                'LocalDate': {'type': 'string', 'format': 'date'},
                'Acknowledgement': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['ok'],
                    'properties': {'ok': {'type': 'boolean', 'const': True}},
                },
            }
        },
    }
    definitions = {}
    for name, tag, field in [('CountSelection', 'count', 'count'), ('DateSelection', 'date', 'date')]:
        definitions[name] = {
            'type': 'object',
            'additionalProperties': False,
            'required': ['mode', field],
            'properties': {'mode': {'type': 'string', 'const': tag}, field: {'type': 'string'}},
        }
    definitions['Selection'] = {
        'oneOf': [{'$ref': '#/components/schemas/CountSelection'}, {'$ref': '#/components/schemas/DateSelection'}],
        'discriminator': {'propertyName': 'mode'},
    }
    document['components']['schemas'].update(definitions)
    source = tmp_path / 'wire.json'
    source.write_text(json.dumps(document))
    generated = subprocess.run(
        [
            sys.executable,
            str(ROOT / 'scripts/generate_api.py'),
            'generate',
            '--schema',
            str(source),
            '--output',
            str(tmp_path / 'generated'),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert generated.returncode == 0, generated.stdout + generated.stderr
    return tmp_path


def test_generated_formats_and_boolean_constants_do_not_coerce_json(generated_library):
    tmp_path = generated_library
    probe = subprocess.run(
        [
            sys.executable,
            '-c',
            """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from generated.models import EventTime
from pydantic import ValidationError
for timestamp in ('2026-10-15T09:00:00Z', '2026-10-15T12:00:00+03:00'):
    assert EventTime.model_validate_json('{"occurred_at":"'+timestamp+'"}').model_dump(mode='json')['occurred_at'] == '2026-10-15T09:00:00Z'
try:
    EventTime.model_validate_json('{"occurred_at":"2026-10-15T12:00:00"}')
except ValidationError:
    pass
else:
    raise AssertionError('A wire timestamp without timezone was accepted')

import sys
sys.path.insert(0, sys.argv[1])
from generated.models import Timestamp, LocalDate, Acknowledgement, NullableTimestamp, TimestampList, BooleanConstant
from pydantic import ValidationError
for model, payload in ((Timestamp, '1'), (Timestamp, '"123"'), (LocalDate, '0'), (Acknowledgement, '{"ok":1}'), (NullableTimestamp, '1'), (TimestampList, '[1]'), (BooleanConstant, '1')):
    try:
        model.model_validate_json(payload)
    except ValidationError:
        pass
    else:
        raise AssertionError(f'{model.__name__} accepted {payload}')
assert Timestamp.model_validate_json('"2026-10-15T12:00:00+03:00"').model_dump_json() == '"2026-10-15T09:00:00Z"'
assert LocalDate.model_validate_json('"2026-10-15"').model_dump_json() == '"2026-10-15"'
assert Acknowledgement.model_validate_json('{"ok":true}').ok is True
assert NullableTimestamp.model_validate_json('null').root is None
assert TimestampList.model_validate_json('["2026-10-15T12:00:00+03:00"]').model_dump_json() == '["2026-10-15T09:00:00Z"]'
""",
            str(tmp_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
