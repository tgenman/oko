import time

from fastapi.testclient import TestClient

from oko.processing.contracts import InputSource, ProcessingRequest, processing_instruction
from tests.support.app import create_app
from tests.support.cards import read_all_cards
from tests.support.codex import CodexService, configure_codex
from tests.support.publications import reason, summary
from tests.support.reader import HEADERS, Clock, setup_reader, wait_for
from tests.support.synthetic_source import SyntheticSource


def test_forbidden_processing_waits_for_settings_without_errors_or_timed_retry(tmp_path):
    clock = Clock()
    model = CodexService()
    with TestClient(
        create_app(tmp_path, source=SyntheticSource(), token='test', api_only=True, clock=clock, codex_client=model),
        headers=HEADERS,
    ) as client:
        item = setup_reader(client, theses=True)
        configure_codex(client)
        clock.now += 1
        items = [card['id'] for card in read_all_cards(client, '/api/v3/cards')]

        def blocked_materials():
            materials = [client.get('/api/v3/publication/' + identity).json() for identity in items]
            return materials if all('Запрещена публичная' in (reason(m, 'theses') or '') for m in materials) else None

        # The counter below covers every Demo publication, not just the first.
        blocked = wait_for(client, blocked_materials)
        assert all(reason(m, 'theses') is not None for m in blocked)
        from tests.support.storage import database

        with database(tmp_path) as db:
            before_reason = db.execute(
                "SELECT reason_message FROM jobs WHERE kind='theses' AND item=%s", (item,)
            ).fetchone()[0]
            db.execute(
                "UPDATE jobs SET reason_message='Current processing reason' WHERE kind='theses' AND item=%s", (item,)
            )
        assert reason(client.get('/api/v3/publication/' + item).json(), 'theses') == 'Current processing reason'
        with database(tmp_path) as db:
            db.execute("UPDATE jobs SET reason_message=%s WHERE kind='theses' AND item=%s", (before_reason, item))
        assert client.get('/api/v3/status/details').json()['diagnostic_count'] == 0
        waiting = [
            w for w in client.get('/api/v3/status/details').json()['work'] if w.get('reason') == 'public_ai_not_allowed'
        ]
        assert waiting and all(w.get('retry_at') is None for w in waiting)
        assert not any(
            p['code'] == 'public_ai_not_allowed'
            for p in client.get('/api/v3/status/details').json()['problems']['current']
        )
        from tests.support.storage import database

        with database(tmp_path) as db:
            before = db.execute("SELECT sum(attempt) FROM jobs WHERE kind='theses'").fetchone()[0]
            clock.now += 1000
            time.sleep(0.15)
            assert db.execute("SELECT sum(attempt) FROM jobs WHERE kind='theses'").fetchone()[0] == before
        assert not model.inputs
        client.patch('/api/v3/feeds/fixture', json={'public_ai': True})
        clock.now += 1
        wait_for(client, lambda: summary(client.get('/api/v3/publication/' + item).json()))
        assert model.inputs


def test_processing_input_needs_stage_hash_but_no_global_revision():
    from oko.domain.processing import ProcessingInput

    request = ProcessingRequest(
        operation='filter',
        sources=(InputSource(id='p', version='v1', url='https://example.test/p', title='Title', text='Body'),),
        prompt='Keep useful material',
        generation=1,
    )
    assert 'Keep useful material' in processing_instruction(request)
    assert 'settings_version' not in request.model_dump()
    work = ProcessingInput(
        item='p', kind='filter', input_hash='stage-hash', request=request, public_ai=False, no_input=False
    )
    assert work.input_hash == 'stage-hash'
