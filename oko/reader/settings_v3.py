"""Settings boundary: one typed operation for all inheritance levels."""

from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, Request

from oko.application.reader import ReaderApplication
from oko.reader import snapshots as facts
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute
from oko.reader.projection_v3 import subscription, timestamp
from oko.subscriptions.subscriptions import FeedPatch, Overrides


def snapshot(
    scope: Literal['oko', 'folder', 'feed'],
    owner: str,
    value: facts.EffectiveSettings,
    binding: dict[str, object] | None = None,
    activity: wire.FeedActivity | None = None,
) -> wire.EffectiveSettingsSnapshot:
    def origin(level: str, identity: str | None) -> wire.SettingOrigin:
        return wire.SettingOrigin.model_validate(
            {'scope': level, **({'owner': identity} if level != 'default' else {})}
        )

    def processor(value: str) -> wire.ProcessorSelection:
        return wire.ProcessorSelection.model_validate(value)

    effective = value.effective
    values = wire.EffectiveSettingsValues(
        originals=wire.EffectiveToggle(
            value=effective.originals.value, origin=origin(effective.originals.scope, effective.originals.owner)
        ),
        theses=wire.EffectiveToggle(
            value=effective.theses.value, origin=origin(effective.theses.scope, effective.theses.owner)
        ),
        prompt_theses=wire.EffectivePrompt(
            value=effective.prompt_theses.value,
            origin=origin(effective.prompt_theses.scope, effective.prompt_theses.owner),
        ),
        prompt_filters=wire.EffectivePrompt(
            value=effective.prompt_filters.value,
            origin=origin(effective.prompt_filters.scope, effective.prompt_filters.owner),
        ),
        filter_enabled=wire.EffectiveToggle(
            value=effective.filter_enabled.value,
            origin=origin(effective.filter_enabled.scope, effective.filter_enabled.owner),
        ),
        processor=wire.EffectiveProcessor(
            value=processor(effective.processor.value),
            origin=origin(effective.processor.scope, effective.processor.owner),
        ),
    )
    saved = value.overrides.model_dump(exclude_unset=True)
    if isinstance(saved.get('processor'), str):
        saved['processor'] = processor(saved['processor']).model_dump(mode='json')
    saved.pop('feed_refresh_minutes', None)
    overrides = wire.StoredOverrides.model_validate(saved)
    if scope == 'oko':
        return wire.EffectiveSettingsSnapshot(
            wire.OkoSettingsSnapshot(scope='oko', owner='global', effective=values, overrides=overrides)
        )
    if scope == 'folder':
        return wire.EffectiveSettingsSnapshot(
            wire.FolderSettingsSnapshot(
                scope='folder', owner=wire.OpaqueId(owner), effective=values, overrides=overrides
            )
        )

    if not isinstance(value.feed, facts.SubscriptionFeed):
        raise ValueError('Feed settings require a feed')
    return wire.EffectiveSettingsSnapshot(
        wire.FeedSettingsSnapshot(
            scope='feed',
            owner=wire.OpaqueId(owner),
            effective=values,
            overrides=overrides,
            feed=subscription(value.feed, binding),
            activity=activity,
        )
    )


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    from oko.reader.api_v3 import no_query

    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])
    from oko.reader.api_v3 import ApiError

    def activity_for(scope: str, owner: str) -> wire.FeedActivity | None:
        if scope != 'feed':
            return None

        result = runtime.subscriptions.details.snapshot(owner)
        for field in ('created', 'modified', 'updated', 'marked_read'):
            if result[field] is not None:
                result[field] = timestamp(result[field])
        return wire.FeedActivity.model_validate(result)

    def target(scope: Literal['oko', 'folder', 'feed'], owner: str) -> wire.SettingsTarget:
        if scope == 'oko' and owner != 'global':
            raise ApiError(
                400,
                wire.ErrorEnvelope(
                    code='setting_scope_invalid',
                    message='Для Око используется global',
                    diagnostic_id=None,
                    details=None,
                ),
            )
        try:
            result = wire.SettingsTarget.model_validate({'scope': scope, 'owner': owner})
        except ValueError:
            from oko.reader.api_v3 import invalid

            raise ApiError(422, invalid()) from None
        try:
            runtime.subscriptions.check_visible_owner(scope, owner)
        except LookupError:
            raise ApiError(
                404,
                wire.ErrorEnvelope(
                    code='resource_not_found', message='Настройки не найдены', diagnostic_id=None, details=None
                ),
            ) from None
        return result

    @router.get('/api/v3/settings/feed-refresh', response_model=wire.EffectiveFeedRefreshMinutes)
    async def feed_refresh_settings() -> wire.EffectiveFeedRefreshMinutes:
        with runtime.execution.read_access():
            value = runtime.subscriptions.effective('oko', 'global')['effective']['feed_refresh_minutes']
            return wire.EffectiveFeedRefreshMinutes.model_validate(
                {
                    'value': value['value'],
                    'origin': {'scope': value['scope'], **({'owner': 'global'} if value['scope'] == 'oko' else {})},
                }
            )

    @router.get('/api/v3/settings/telegram-http', response_model=wire.EffectiveTelegramHttpRps)
    async def telegram_http_settings() -> wire.EffectiveTelegramHttpRps:
        with runtime.execution.read_access():
            return wire.EffectiveTelegramHttpRps.model_validate(runtime.subscriptions.telegram_http_settings())

    @router.get('/api/v3/settings/retries', response_model=wire.RetrySettings)
    async def retry_settings() -> wire.RetrySettings:
        with runtime.execution.read_access():
            return wire.RetrySettings.model_validate(runtime.subscriptions.retry_settings())

    @router.get('/api/v3/settings/{scope}/{owner}', response_model=wire.EffectiveSettingsSnapshot)
    async def settings(scope: Literal['oko', 'folder', 'feed'], owner: str) -> wire.EffectiveSettingsSnapshot:
        with runtime.snapshot():
            target(scope, owner)
            return snapshot(
                scope,
                owner,
                facts.EffectiveSettings.model_validate(runtime.subscriptions.effective(scope, owner)),
                runtime.subscriptions.telegram.binding(owner) if scope == 'feed' else None,
                activity_for(scope, owner),
            )

    @router.patch('/api/v3/settings/{scope}/{owner}', response_model=wire.EffectiveSettingsSnapshot)
    async def patch(
        scope: Literal['oko', 'folder', 'feed'], owner: str, body: wire.SettingsPatch
    ) -> wire.EffectiveSettingsSnapshot:

        with runtime.execution.read_access():
            target(scope, owner)
            retry_keys = {'retry_initial_seconds', 'retry_max_seconds'} & body.model_fields_set
            if retry_keys and scope != 'oko':
                raise ApiError(
                    400,
                    wire.ErrorEnvelope(
                        code='setting_scope_invalid',
                        message='Задержки повторов задаются только в Настройках Око',
                        diagnostic_id=None,
                        details=None,
                    ),
                )
            if retry_keys:
                try:
                    runtime.subscriptions.validate_retry_settings(body.model_dump(exclude_unset=True))
                except ValueError:
                    from oko.reader.api_v3 import invalid

                    raise ApiError(422, invalid()) from None
            if scope != 'oko' and 'feed_refresh_minutes' in body.model_fields_set:
                raise ApiError(
                    400,
                    wire.ErrorEnvelope(
                        code='setting_scope_invalid',
                        message='Интервал обновления задаётся только в Настройках Око',
                        diagnostic_id=None,
                        details=None,
                    ),
                )
            if scope != 'oko' and 'telegram_http_rps' in body.model_fields_set:
                raise ApiError(
                    400,
                    wire.ErrorEnvelope(
                        code='setting_scope_invalid',
                        message='Лимит Telegram задаётся только в Настройках Око',
                        diagnostic_id=None,
                        details=None,
                    ),
                )
        result = await runtime.update_settings(
            scope, owner, Overrides.model_validate(body.model_dump(exclude_unset=True))
        )
        with runtime.execution.read_access():
            return snapshot(
                scope,
                owner,
                facts.EffectiveSettings.model_validate(result),
                runtime.subscriptions.telegram.binding(owner) if scope == 'feed' else None,
                activity_for(scope, owner),
            )

    async def immutable_access(request: Request, identity: str) -> None:
        # Check immutable bindings before request DTO rejection; no write occurs.
        try:
            payload = await request.json()
        except ValueError:
            return
        if not isinstance(payload, dict) or not set(payload).intersection(
            ('access', 'account', 'peer', 'profile', 'telegram_account', 'telegram_peer', 'role')
        ):
            return
        with runtime.execution.read_access():
            feeds = runtime.subscriptions.feeds(identity)
        if feeds and feeds[0]['kind'] == 'telegram':
            raise ApiError(
                409,
                wire.ErrorEnvelope(
                    code='access_immutable',
                    message='Привязку Telegram нельзя менять настройкой фида',
                    diagnostic_id=None,
                    details=None,
                ),
            )

    @router.patch(
        '/api/v3/feeds/{identity}', response_model=wire.SubscriptionFeed, dependencies=[Depends(immutable_access)]
    )
    async def patch_feed(identity: str, body: wire.FeedPatchRequest) -> wire.SubscriptionFeed:

        with runtime.execution.read_access():
            target('feed', identity)
            if 'title' in body.model_fields_set and (
                not isinstance(body.title, str) or not 1 <= len(body.title.strip()) <= 200
            ):
                from oko.reader.api_v3 import invalid

                raise ApiError(422, invalid())
            feed = facts.SubscriptionFeed.model_validate(runtime.subscriptions.feeds(identity)[0])
            if feed.kind == 'telegram' and 'transport' in body.model_fields_set:
                raise ApiError(
                    409,
                    wire.ErrorEnvelope(
                        code='access_immutable',
                        message='Способ доступа Telegram нельзя менять настройкой фида',
                        diagnostic_id=None,
                        details=None,
                    ),
                )
        result = await runtime.patch_feed(identity, FeedPatch.model_validate(body.model_dump(exclude_unset=True)))
        with runtime.execution.read_access():
            return subscription(
                facts.SubscriptionFeed.model_validate(result), runtime.subscriptions.telegram.binding(identity)
            )

    app.include_router(router)
