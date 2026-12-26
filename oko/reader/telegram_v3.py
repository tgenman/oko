"""Telegram connection HTTP actions over ReaderApplication, with canonical typed errors."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI

from oko.application.reader import ReaderApplication
from oko.reader.connections_v3 import selection
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute
from oko.subscriptions.history import InitialHistory
from oko.subscriptions.telegram import TelegramConflict


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    from oko.reader.api_v3 import ApiError, no_query

    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])

    @asynccontextmanager
    async def operation() -> AsyncIterator[None]:
        try:
            yield
        except TelegramConflict as error:
            raise ApiError(
                error.status,
                wire.ErrorEnvelope.model_validate(
                    dict(
                        code=error.code,
                        message=str(error),
                        details=error.details if error.code == 'duplicate_source' else None,
                        diagnostic_id=None,
                    )
                ),
            ) from None
        except ValueError:
            raise ApiError(
                400,
                wire.ErrorEnvelope(
                    code='source_connection_invalid',
                    message='Неверный адрес Telegram',
                    diagnostic_id=None,
                    details=None,
                ),
            ) from None

    @router.post('/api/v3/telegram/connect', response_model=wire.TelegramConnectResult)
    async def connect(body: wire.TelegramConnectRequest) -> wire.TelegramConnectResult:
        history = (
            selection(body.initial_history)
            if isinstance(body.initial_history, wire.HistoryCountSelection)
            else InitialHistory()
        )
        feed_id = body.feed_id.root if isinstance(body.feed_id, wire.OpaqueId) else None
        async with operation():
            result = await runtime.connect_telegram_binding(body.source_locator, body.folder, history, feed_id)
            with runtime.execution.read_access():
                binding = runtime.subscriptions.telegram.binding(result['id'])
            return wire.TelegramConnectResult(
                feed_id=wire.OpaqueId(result['id']), access=wire.TelegramWebAccess.model_validate(binding)
            )

    @router.delete('/api/v3/feeds/{identity}', response_model=wire.RemoveFeedResult)
    async def remove(identity: str) -> wire.RemoveFeedResult:
        async with operation():
            try:
                await runtime.remove_feed(identity)
            except LookupError:
                raise ApiError(
                    404,
                    wire.ErrorEnvelope(
                        code='resource_not_found', message='Фид не найден', diagnostic_id=None, details=None
                    ),
                ) from None
            return wire.RemoveFeedResult(feed_id=wire.OpaqueId(identity), state='deleted')

    app.include_router(router)
