"""Single-source connections and archive controls over the reader runtime."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import Response
from pydantic import ValidationError

from oko.application.reader import ReaderApplication
from oko.execution import ActionError
from oko.reader import projection_v3 as project
from oko.reader import snapshots as facts
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute
from oko.subscriptions.history import InitialHistory
from oko.subscriptions.subscriptions import AddFeed, FeedURL


def selection(value: wire.HistoryCountSelection) -> InitialHistory:
    from oko.reader.api_v3 import ApiError, invalid

    try:
        return InitialHistory(mode='count', count=int(value.count.root))
    except (ValidationError, ValueError):
        raise ApiError(422, invalid()) from None


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    from oko.reader.api_v3 import ApiError, no_query

    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])

    @router.get('/api/v3/subscriptions', response_model=wire.SubscriptionCatalog)
    async def subscriptions() -> wire.SubscriptionCatalog:
        with runtime.execution.read_access():
            saved = runtime.facts
            return wire.SubscriptionCatalog(
                folders=[wire.SubscriptionFolder.model_validate(v) for v in saved.subscriptions.folders()],
                feeds=[
                    project.subscription(facts.SubscriptionFeed.model_validate(feed), binding)
                    for feed, binding in saved.feed_resources().values()
                ],
            )

    @router.get('/api/v3/feeds/{feed}/avatar/{revision}')
    async def feed_avatar(feed: str, revision: str) -> Response:
        with runtime.execution.read_access():
            current = runtime.facts
            row = current.avatar(feed, revision)
            if not row:
                raise ApiError(
                    404,
                    wire.ErrorEnvelope(
                        code='resource_not_found', message='Аватар недоступен', diagnostic_id=None, details=None
                    ),
                )
            return Response(row[0], media_type=row[1])

    def folder_id(folder: str) -> wire.OpaqueId:
        from oko.reader.api_v3 import invalid

        try:
            return wire.OpaqueId(folder)
        except ValueError:
            raise ApiError(422, invalid()) from None

    @router.patch('/api/v3/folders/{folder}', response_model=wire.SubscriptionFolder)
    async def rename_folder(folder: str, body: wire.RenameFolderRequest) -> wire.SubscriptionFolder:
        folder_id(folder)
        return wire.SubscriptionFolder.model_validate(await runtime.rename_folder(folder, body.title))

    @router.delete('/api/v3/folders/{folder}', response_model=wire.Acknowledgement)
    async def remove_folder(folder: str) -> wire.Acknowledgement:
        folder_id(folder)
        await runtime.remove_folder(folder)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/feeds/verify', response_model=wire.FeedVerification)
    async def verify(body: wire.FeedUrlRequest) -> wire.FeedVerification:
        result = facts.FeedVerification.model_validate(await runtime.verify_feed(FeedURL(url=body.url.root)))
        if isinstance(result.existing, facts.SubscriptionFeed):
            return wire.FeedVerification(
                wire.ExistingFeedVerification(state='existing', existing_feed=project.subscription(result.existing))
            )
        return wire.FeedVerification(
            wire.NewFeedVerification(
                state='new',
                verification=result.verification,
                candidate=wire.FeedCandidate(url=wire.SourceUrl(result.url), title=result.title, kind=result.kind),
            )
        )

    @router.post('/api/v3/feeds', response_model=wire.SubscriptionFeed)
    async def add(body: wire.AddFeedRequest) -> wire.SubscriptionFeed:
        history = (
            selection(body.initial_history)
            if isinstance(body.initial_history, wire.HistoryCountSelection)
            else InitialHistory()
        )
        result = await runtime.add_feed(
            AddFeed(
                url=body.url.root,
                verification=body.verification,
                title=body.title,
                folder=body.folder,
                initial_history=history,
            )
        )
        return project.subscription(facts.SubscriptionFeed.model_validate(result))

    @router.get('/api/v3/youtube', response_model=wire.YouTubeState)
    async def youtube() -> wire.YouTubeState:
        with runtime.execution.read_access():
            return project.youtube(facts.YouTube.model_validate(runtime.youtube_status()))

    @router.patch('/api/v3/youtube', response_model=wire.YouTubeState)
    async def configure(body: wire.YouTubePatchRequest) -> wire.YouTubeState:
        values: dict[str, str | bool] = {}
        if 'mode' in body.model_fields_set and isinstance(body.mode, str):
            values['mode'] = body.mode
        if 'address' in body.model_fields_set and isinstance(body.address, str):
            values['address'] = body.address
        if isinstance(body.credentials, wire.CredentialsChange):
            credentials = body.credentials.root
            if isinstance(credentials, wire.CredentialsClear):
                values['clear_credentials'] = True
            elif isinstance(credentials, wire.CredentialsReplace):
                values.update(username=credentials.username, password=credentials.password)
        return project.youtube(facts.YouTube.model_validate(await runtime.configure_youtube(values)))

    def history(identity: str, result: object) -> wire.FeedHistoryState:
        return project.history(
            facts.InitialHistoryStatus.model_validate(
                dict(facts.History.model_validate(result).model_dump(), feed_id=identity)
            )
        )

    @asynccontextmanager
    async def archive(identity: str) -> AsyncIterator[None]:
        try:
            yield
        except ActionError as error:
            if runtime.stopped or error.kind == 'unavailable' or error.code == 'runtime_disabled':
                raise
            with runtime.execution.read_access():
                saved = runtime.subscriptions.feeds_with_history(identity)
            if not saved:
                raise ApiError(
                    404,
                    wire.ErrorEnvelope(
                        code='resource_not_found', message=str(error.detail), diagnostic_id=None, details=None
                    ),
                ) from None
            raise ApiError(
                409,
                wire.ErrorEnvelope(
                    code='history_conflict', message=str(error.detail), diagnostic_id=None, details=None
                ),
            ) from None

    @router.post('/api/v3/feeds/{identity}/history', response_model=wire.FeedHistoryState)
    async def start(identity: str, body: wire.HistoryCountSelection) -> wire.FeedHistoryState:
        selected = selection(body)
        async with archive(identity):
            return history(identity, await runtime.change_history(identity, selected))

    @router.delete('/api/v3/feeds/{identity}/history', response_model=wire.FeedHistoryState)
    async def cancel(identity: str) -> wire.FeedHistoryState:
        async with archive(identity):
            return history(identity, await runtime.change_history(identity, None))

    app.include_router(router)
