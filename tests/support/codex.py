import inspect
import json
from collections.abc import Awaitable, Callable
from tests.support.presence import presence
from pathlib import Path
from typing import Any
from fastapi.testclient import TestClient
from oko.processing.codex import CodexClient
from oko.processing.execution import CodexChoice


class CodexService(CodexClient):
    def __init__(
        self,
        handler: Callable[[Any], Any] | None = None,
        *,
        check: Callable[[], Awaitable[None]] | None = None,
        models: tuple[str, ...] = ('synthetic', 'synthetic-second', 'synthetic-third'),
    ) -> None:
        self.handler = handler
        self.before_check = check
        self.models = models
        self.choices: list[CodexChoice] = []
        self.inputs: list[str] = []

    async def check(self) -> dict[str, Any]:
        if self.before_check:
            await self.before_check()
        return dict(available=True, auth='chatgpt', version='0.136.0', reason='', limits_checked=True)

    async def catalog(self) -> list[dict[str, Any]]:
        return [
            dict(
                model=name,
                display_name=name.title(),
                default=index == 0,
                reasoning_efforts=['low'],
                default_reasoning_effort='low',
                fast_supported=False,
            )
            for index, name in enumerate(self.models)
        ]

    async def complete(self, prompt: str, schema: dict[str, Any], directory: Path, choice: CodexChoice) -> str:
        self.inputs.append(prompt)
        request = json.loads(prompt.split('\n', 1)[1])
        self.choices.append(choice)
        if self.handler:
            result = self.handler(request)
            if inspect.isawaitable(result):
                result = await result
            return result if isinstance(result, str) else json.dumps(result)
        source = request['sources'][0]
        return json.dumps(
            {
                'points': [
                    {'text': 'Просмотрено удаляет содержимое.', 'sources': [{'id': source['id'], 'url': source['url']}]}
                ]
            }
        )


def configure_codex(client: TestClient, model: str = 'synthetic') -> None:
    presence(client, 'reader')
    config = {kind: dict(model=model, reasoning_effort='low', fast=False) for kind in ('filter', 'theses')}
    response = client.put('/api/v3/processors/codex', json=config)
    assert response.status_code == 200, response.text


def allow_codex(client: TestClient, feed: str = 'fixture', *, model: str = 'synthetic') -> None:
    configure_codex(client, model)
    response = client.patch('/api/v3/feeds/' + feed, json={'public_ai': True})
    assert response.status_code == 200, response.text


class Models(CodexService):
    async def catalog(self) -> list[dict[str, Any]]:
        return [
            dict(
                model='test-small',
                display_name='Small',
                default=True,
                reasoning_efforts=['low', 'high'],
                default_reasoning_effort='low',
                fast_supported=True,
            ),
            dict(
                model='test-large',
                display_name='Large',
                default=False,
                reasoning_efforts=['high'],
                default_reasoning_effort='high',
                fast_supported=False,
            ),
        ]


def configuration(model: str = 'test-small', effort: str = 'low', fast: bool = False) -> dict[str, dict[str, Any]]:
    return {kind: dict(model=model, reasoning_effort=effort, fast=fast) for kind in ('filter', 'theses')}
