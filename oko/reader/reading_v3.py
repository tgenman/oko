"""Typed reading projection and HTTP adapter over the existing reading lifecycle."""

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Body, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from oko.application.reader import ReaderApplication
from oko.diagnostics import record_caught
from oko.execution import ActionError
from oko.reader import projection_v3 as project
from oko.reader import snapshots as facts
from oko.reader.api_v3 import ApiError, invalid, no_query, scalar_boolean
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute
from oko.reader.media_response import OpenMediaResponse
from oko.storage.snapshot import reading_snapshot, stable_reader_time


def card_source_url(value: object) -> object:
    if not isinstance(value, str) or len(value) > 4000 or not value.startswith(('http://', 'https://', 'tg://')):
        raise ValueError('invalid source URL')
    return wire.SourceUrl(value).root


def missing() -> ApiError:
    return ApiError(
        404,
        wire.ErrorEnvelope(code='resource_not_found', message='Объект недоступен', diagnostic_id=None, details=None),
    )


def identity(value: str) -> wire.OpaqueId:
    try:
        return wire.OpaqueId(value)
    except ValueError:
        raise ApiError(422, invalid()) from None


def preview(value: facts.CompletionPreview) -> wire.CompletionPreview:
    return wire.CompletionPreview(cards_count=value.cards, publications_count=value.originals, token=value.token)


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])

    def feeds() -> dict[str, wire.SubscriptionFeed]:
        saved = runtime.subscriptions
        rows = saved.feeds_with_history()
        bindings = saved.telegram.bindings([row['id'] for row in rows])
        return {
            v['id']: project.subscription(facts.SubscriptionFeed.model_validate(v), bindings.get(v['id'])) for v in rows
        }

    def composition() -> wire.ReadingComposition:
        value = facts.Navigation.model_validate(runtime.reading.navigation())
        owners = feeds()
        return wire.ReadingComposition(
            count=value.count,
            folders=[
                wire.ReadingFolder(
                    id=wire.OpaqueId(f.id),
                    title=f.title,
                    position=f.position if isinstance(f.position, int) else 0,
                    count=f.count,
                )
                for f in value.folders
            ],
            feeds=[
                wire.NavigationFeed(feed=owners[f.id], count=f.count, has_unviewed=f.has_unviewed) for f in value.feeds
            ],
        )

    @router.get('/api/v3/navigation')
    async def navigation_view(request: Request) -> Response:
        with runtime.snapshot(), reading_snapshot():
            snapshot = runtime.reading.navigation()
            groups = [
                dict(id=folder['id'], title=folder['title'], count=folder['count'], feeds=[])
                for folder in snapshot['folders']
            ]
            by_id = {folder['id']: folder for folder in groups}
            bindings = runtime.subscriptions.telegram.bindings(
                [feed['id'] for feed in snapshot['feeds'] if feed['kind'] == 'telegram']
            )
            for feed in snapshot['feeds']:
                group = by_id.get(feed['folder_id'])
                if group is None:
                    continue
                connection = 'ready' if feed.get('connection') == 'connected' else feed.get('connection', 'unavailable')
                access = None
                if feed['kind'] == 'telegram':
                    binding = bindings.get(feed['id'])
                    if binding and binding['kind'] == 'web':
                        access = binding['kind']
                    else:
                        access = 'unconfigured'
                        connection = 'needs_connection'
                group['feeds'].append(
                    dict(
                        id=feed['id'],
                        title=feed['title'],
                        avatar_url=feed.get('avatar_url'),
                        count=feed['count'],
                        kind=feed['kind'],
                        has_unviewed=feed['has_unviewed'],
                        connection=connection,
                        telegram_access=access,
                    )
                )
            for group in groups:
                group['feeds'].sort(key=lambda feed: (feed['title'].casefold(), feed['id']))
            body = wire.NavigationResponse.model_validate(dict(total=snapshot['count'], folders=groups)).model_dump(
                mode='json'
            )
            response = JSONResponse(body)
            etag = '"' + hashlib.sha256(runtime.versions.identity.encode() + b'\0' + response.body).hexdigest() + '"'
            if request.headers.get('if-none-match') == etag:
                return Response(status_code=304, headers={'ETag': etag, 'X-Oko-Storage-Id': runtime.versions.identity})
            response.headers.update({'ETag': etag, 'X-Oko-Storage-Id': runtime.versions.identity})
            return response

    @router.get('/api/v3/reading-composition', response_model=wire.ReadingComposition)
    async def navigation() -> wire.ReadingComposition:
        with runtime.snapshot(), reading_snapshot():
            return composition()

    @router.get('/api/v3/folders', response_model=list[wire.ReadingFolder])
    async def folders() -> list[wire.ReadingFolder]:
        with runtime.snapshot(), reading_snapshot():
            return composition().folders

    @app.get('/api/v3/cards', response_model=wire.CardPage)
    async def cards(request: Request) -> Response:
        with runtime.execution.read_access():
            allowed = {'folder', 'feed', 'sort', 'show_hidden', 'show_read', 'cursor', 'limit'}
            for key in request.query_params:
                if key not in allowed or len(request.query_params.getlist(key)) != 1:
                    raise ApiError(422, invalid())
            folder, feed = request.query_params.get('folder'), request.query_params.get('feed')
            if folder is not None and feed is not None:
                raise ApiError(422, invalid())
            for key, value in (('folder', folder), ('feed', feed), ('cursor', request.query_params.get('cursor'))):
                if value is not None:
                    try:
                        wire.OpaqueId(value) if key == 'folder' else wire.OpaqueId(
                            value
                        ) if key == 'feed' else wire.OpaqueId(value)
                    except ValueError:
                        raise ApiError(422, invalid()) from None
            sort = request.query_params.get('sort', 'newest')
            if sort not in ('newest', 'oldest'):
                raise ApiError(422, invalid())
            raw_limit = request.query_params.get('limit', '40')
            if (
                len(raw_limit) > 3
                or not raw_limit.isascii()
                or not raw_limit.isdecimal()
                or not 1 <= int(raw_limit) <= 200
            ):
                raise ApiError(422, invalid())
            limit = int(raw_limit)
            target = (
                dict(scope='folder', folder_id=folder)
                if folder is not None
                else dict(scope='feed', feed_id=feed)
                if feed is not None
                else dict(scope='all')
            )
            options = dict(
                target=target,
                sort=sort,
                show_hidden=scalar_boolean(request, 'show_hidden'),
                show_read=scalar_boolean(request, 'show_read'),
            )
            current = runtime.facts
            now, wall = current.clock(), current.wall_clock()
            with runtime.snapshot(), stable_reader_time(wall - now, now, wall), reading_snapshot():
                page = runtime.reading.page(options, request.query_params.get('cursor'), limit)
                if page is None:
                    raise ApiError(
                        409,
                        wire.ErrorEnvelope(
                            code='cursor_expired', message='Список изменился', details=None, diagnostic_id=None
                        ),
                    )
                identities, total = page
                shown = identities[:limit]
                versions = current.card_validators(shown)
                signature = [
                    runtime.versions.identity,
                    options,
                    request.query_params.get('cursor'),
                    limit,
                    total,
                    identities,
                    [(item, versions.get(item)) for item in shown],
                ]
                tag = (
                    '"'
                    + hashlib.sha256(json.dumps(signature, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    + '"'
                )
                headers = {'ETag': tag, 'Cache-Control': 'private, no-cache'}
                if request.headers.get('if-none-match') == tag:
                    return Response(status_code=304, headers=headers)
                items = []
                with current.inputs(set(shown), cards_only=True):
                    for item in shown:
                        card_data = current.card(item)
                        if card_data is None:
                            continue
                        try:
                            card_source_url(card_data['source_url'])
                            if card_data['published_at'] is not None:
                                card_data['published_at'] = project.timestamp(card_data['published_at']).root
                            projected = wire.CardListItem.model_validate(card_data)
                        except (ValueError, OverflowError, OSError, TypeError):
                            record_caught('reader.card')
                            try:
                                source = card_source_url(card_data['source_url'])
                            except (ValueError, TypeError):
                                source = None
                            published = card_data['published_at']
                            try:
                                date = (
                                    published
                                    if isinstance(published, str)
                                    else project.timestamp(published).root
                                    if published is not None
                                    else None
                                )
                            except (ValueError, OverflowError, OSError, TypeError):
                                date = None
                            projected = wire.CardListItem.model_validate(
                                dict(
                                    id=item,
                                    feed_id=card_data['feed_id'],
                                    title='Публикация недоступна',
                                    published_at=date,
                                    source_url=source,
                                    preview_url=None,
                                    loading=False,
                                    hidden=bool(card_data['hidden']),
                                    external_attachment_kinds=[],
                                )
                            )
                        items.append(projected.model_dump(mode='json'))
                return JSONResponse(
                    wire.CardPage.model_validate(
                        dict(
                            items=items, total=total, next_cursor=identities[limit] if len(identities) > limit else None
                        )
                    ).model_dump(mode='json'),
                    headers=headers,
                )

    @app.post('/api/v3/cards/read', status_code=204, dependencies=[Depends(no_query)])
    async def read_cards(body: wire.CardReadRequest) -> Response:
        await runtime.viewed_many([item.root for item in body.ids])
        return Response(status_code=204)

    @app.post('/api/v3/cards/unread', status_code=204, dependencies=[Depends(no_query)])
    async def unread_cards(body: wire.CardReadRequest) -> Response:
        await runtime.unviewed_many([item.root for item in body.ids])
        return Response(status_code=204)

    def read_media(item: str, kind: Literal['images', 'media'], name: str) -> Response:
        identity(item)
        current = runtime.facts
        value = current.media.visible_file(item, name) if kind == 'media' else None
        if value is None:
            raise ApiError(
                404,
                wire.ErrorEnvelope(
                    code='media_unavailable', message='Вложение недоступно', diagnostic_id=None, details=None
                ),
            )
        path, mime = value
        return OpenMediaResponse(path.open('rb'), mime)

    @router.get('/api/v3/materials/{item}/images/{name}')
    async def image(item: str, name: str) -> Response:
        with runtime.execution.read_access():
            return read_media(item, 'images', name)

    @router.get('/api/v3/materials/{item}/media/{name}')
    async def attachment(item: str, name: str) -> Response:
        with runtime.execution.read_access():
            return read_media(item, 'media', name)

    @router.post('/api/v3/feeds/{feed}/completion/preview', response_model=wire.CompletionPreview)
    async def preview_feed_completion(feed: str) -> wire.CompletionPreview:
        try:
            wire.OpaqueId(feed)
        except ValueError:
            raise ApiError(422, invalid()) from None
        try:
            return preview(facts.CompletionPreview.model_validate(await runtime.preview_completion(feed, 'feed')))
        except ActionError as error:
            if error.kind == 'missing':
                raise missing() from None
            raise

    @contextmanager
    def composition_changes() -> Iterator[None]:
        try:
            yield
        except ActionError as error:
            # A stopped reader is also a conflict, but carries plain text.
            if not isinstance(error.detail, dict):
                raise
            value = facts.CompletionConflict.model_validate(error.detail)
            raise ApiError(
                409,
                wire.ErrorEnvelope(
                    code='composition_changed',
                    message=value.message,
                    diagnostic_id=None,
                    details=wire.FailureDetails(preview=preview(value.preview)),
                ),
            ) from None

    @router.post('/api/v3/feeds/{feed}/completion', response_model=wire.Acknowledgement)
    async def complete_feed(feed: str, body: wire.CompletionRequest) -> wire.Acknowledgement:
        with composition_changes():
            await runtime.complete(feed, body.token, 'feed')
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/folders/{folder}/completion/preview', response_model=wire.CompletionPreview)
    async def preview_completion(folder: str) -> wire.CompletionPreview:
        try:
            wire.OpaqueId(folder)
        except ValueError:
            raise ApiError(422, invalid()) from None
        try:
            return preview(facts.CompletionPreview.model_validate(await runtime.preview_completion(folder, 'folder')))
        except ActionError as error:
            if error.kind == 'missing':
                raise missing() from None
            raise

    @router.post('/api/v3/folders/{folder}/completion', response_model=wire.Acknowledgement)
    async def complete_folder(folder: str, body: wire.CompletionRequest) -> wire.Acknowledgement:
        with composition_changes():
            await runtime.complete(folder, body.token, 'folder')
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/collect', response_model=wire.Acknowledgement)
    async def collect(
        body: wire.CollectionTarget = Body(default=wire.CollectionTarget(wire.AllCollectionTarget(scope='all'))),
    ) -> wire.Acknowledgement:
        feed = body.root.feed_id.root if isinstance(body.root, wire.FeedCollectionTarget) else None
        folder = body.root.folder_id.root if isinstance(body.root, wire.FolderCollectionTarget) else None
        await runtime.collect(feed, folder=folder)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/materials/{item}/viewed', response_model=wire.Acknowledgement)
    async def viewed(item: str) -> wire.Acknowledgement:
        await runtime.viewed(identity(item).root)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/materials/{item}/regenerate', response_model=wire.Acknowledgement)
    async def regenerate(item: str) -> wire.Acknowledgement:
        await runtime.regenerate(identity(item).root)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/materials/{item}/retry', response_model=wire.Acknowledgement)
    async def retry_material(item: str) -> wire.Acknowledgement:
        await runtime.retry_material(identity(item).root)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/materials/{item}/rebuild', response_model=wire.Acknowledgement)
    async def rebuild_publication(item: str) -> wire.Acknowledgement:
        await runtime.rebuild_publication(identity(item).root)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/materials/{item}/theses/retry', response_model=wire.Acknowledgement)
    async def retry_theses(item: str) -> wire.Acknowledgement:
        await runtime.retry_theses(identity(item).root)
        return wire.Acknowledgement(ok=True)

    @router.post('/api/v3/materials/{item}/filter/retry', response_model=wire.Acknowledgement)
    async def retry_filter(item: str) -> wire.Acknowledgement:
        await runtime.retry_filter(identity(item).root)
        return wire.Acknowledgement(ok=True)

    app.include_router(router)
