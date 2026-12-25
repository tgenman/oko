"""Templates must retain real Store output without sharing mutable scenario data."""

from tests.support.cards import read_all_cards
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from tests.support.app import create_app
from tests.support.library_templates import LibraryTemplates
from tests.support.performance_seed import seed
from tests.support.reading_cost import library

HEADERS = {'Authorization': 'Bearer test'}


@pytest.mark.parametrize('kind', ['reading', 'saved'])
def test_library_copies_remain_independent_through_http(tmp_path, kind):
    def prepare(root):
        if kind == 'saved':
            return seed(root, 26)
        return library(root, [26] * 4)

    first, second, third = (tmp_path / name for name in ('first', 'second', 'third'))
    result = prepare(first)
    if isinstance(result, dict):
        result['feeds'].clear()  # Metadata returned to a caller is private too.
    else:
        result[0].clear()
    metadata = prepare(second)
    assert len(metadata['feeds'] if isinstance(metadata, dict) else metadata[0]) == 4
    if kind == 'saved':
        from tests.support.storage import database

        with database(second) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM publications WHERE processing_metadata::jsonb ?| ARRAY['_revision','_revision_input']"
                ).fetchone()[0]
                == 0
            )
    with (
        TestClient(create_app(first, api_only=True, token='test'), headers=HEADERS) as a,
        TestClient(create_app(second, api_only=True, token='test'), headers=HEADERS) as b,
    ):
        cards = read_all_cards(a, '/api/v3/cards')
        assert len(cards) == 104
        assert cards == read_all_cards(b, '/api/v3/cards')
        item = cards[0]['id']
        content = b.get('/api/v3/publication/' + item).json()
        assert a.post('/api/v3/materials/' + item + '/viewed').status_code == 200
        assert a.patch('/api/v3/settings/oko/global', json={'prompt_theses': 'first only'}).status_code == 200
        assert len(read_all_cards(a, '/api/v3/cards')) == 103
        assert len(read_all_cards(b, '/api/v3/cards')) == 104
        assert b.get('/api/v3/publication/' + item).json() == content
        assert b.get('/api/v3/settings/oko/global').json()['effective']['prompt_theses']['value'] != 'first only'
    prepare(third)
    with TestClient(create_app(third, api_only=True, token='test'), headers=HEADERS) as c:
        assert len(read_all_cards(c, '/api/v3/cards')) == 104
        assert c.get('/api/v3/publication/' + item).json() == content


def test_failed_template_build_is_not_reused_and_cleanup_removes_sources(tmp_path):
    templates = LibraryTemplates()
    directory = Path(templates.directory.name)
    attempts = []

    def build(root):
        attempts.append(root)
        (root / 'fixture').write_text(str(len(attempts)))
        if len(attempts) == 1:
            raise RuntimeError('incomplete fixture')
        return {'items': ['original']}

    try:
        with pytest.raises(RuntimeError, match='incomplete fixture'):
            templates.copy(tmp_path / 'failed', 'same', build)
        assert not attempts[0].exists()
        first = templates.copy(tmp_path / 'first', 'same', build)
        first['items'].clear()
        second = templates.copy(tmp_path / 'second', 'same', build)
        assert len(attempts) == 2
        assert second == {'items': ['original']}
        assert (tmp_path / 'second/fixture').read_text() == '2'
        with pytest.raises(ValueError, match='destination must be empty'):
            templates.copy(tmp_path / 'second', 'same', build)
    finally:
        templates.close()
    assert not directory.exists()
    assert (tmp_path / 'second/fixture').read_text() == '2'
