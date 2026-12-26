"""Synthetic summary replies for the Codex client."""

from tests.support.codex import CodexService


def summary_model(calls):
    def respond(task):
        assert task['operation'] == 'theses', f'Summary model does not support operation: {task["operation"]}'
        calls.append(task)
        source = task['sources'][0]
        return dict(
            points=[dict(text='Просмотрено удаляет текст.', sources=[dict(id=source['id'], url=source['url'])])]
        )

    return CodexService(respond)
