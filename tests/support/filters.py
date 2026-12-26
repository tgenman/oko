from tests.support.codex import allow_codex
from tests.support.codex import CodexService
from oko.collection.contracts import DiscoveryResult

from tests.support.presence import presence
from tests.support.source import publication
from tests.support.synthetic_material import material as Material
from tests.support.models import summary_model
from tests.support.reader import wait_for


class FilterSource:
    changes = None

    async def discover(self, cursor):
        return DiscoveryResult(
            tuple(
                [publication(f'https://example.org/filter/{i}', 1800000000 - i) for i in range(3)]
                if cursor is None
                else []
            ),
            '3',
        )

    async def fetch(self, publication):
        texts = ['Реклама: купите курс.', 'Открылась библиотека. Реклама: купите курс.', 'Изменён закон о выборах.']
        return Material(
            'Материал ' + publication.url.rstrip('/').rsplit('/', 1)[-1],
            texts[int(publication.url.rstrip('/').rsplit('/', 1)[-1])],
        )


def filter_model(calls, *, theses=False):
    native = summary_model(calls)

    def respond(task):
        if task['operation'] != 'filter':
            assert theses and task['operation'] == 'theses', (
                f'Filter model does not support operation: {task["operation"]}'
            )
            return native.handler(task)
        calls.append(task)
        text = task['sources'][0]['text']
        result = dict(
            hidden=text.startswith('Реклама:'),
            reason='Реклама' if 'Реклама:' in text else '',
            removed=['Реклама: купите курс.'] if text.startswith('Открылась') else [],
        )
        return result

    return CodexService(respond)


def setup_filters(client, *, permit=True):
    client.patch('/api/v3/settings/oko/global', json={'theses': False, 'prompt_filters': ''})
    presence(client, 'reader')
    wait_for(
        client, lambda: len(c := client.get('/api/v3/cards').json()['items']) == 3 and all(not x['loading'] for x in c)
    )
    if permit:
        allow_codex(client)
    client.patch(
        '/api/v3/settings/oko/global',
        json={'prompt_filters': 'Убирай рекламу. Сохраняй законы.'},
    )
