"""Application actions and reader state; background scheduling stays outside."""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any, Literal

import httpx

from oko.collection.contracts import SourceError
from oko.collection.rss import RSSHTTP, feed_title, normalized
from oko.collection.sources import FeedRuntime
from oko.collection.telegram.http import TelegramHTTP
from oko.collection.telegram.web import preview
from oko.diagnostics import diagnostic_source, record_caught
from oko.domain.job import TELEGRAM_ONLY
from oko.execution import ActionError, Execution, _ExternalCheck
from oko.observability import Snapshot
from oko.processing.codex import CodexClient
from oko.processing.codex import status as codex_status
from oko.processing.config import ProcessorConfig
from oko.processing.contracts import ProcessingError
from oko.processing.execution import CodexSettings
from oko.processing.llamacpp import LlamaCpp
from oko.storage.database import INTEGRITY_ERRORS
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library.reader_versions import ReaderVersions
from oko.storage.reading.composition import FolderContents, ReadingComposition
from oko.storage.reading.reader_facts import ReaderFacts
from oko.storage.snapshot import reading_snapshot
from oko.storage.store import Store
from oko.storage.transaction import lock_graph, read_snapshot, transaction
from oko.storage.work.youtube import readable_timestamp
from oko.subscriptions.history import InitialHistory
from oko.subscriptions.subscriptions import AddFeed, FeedPatch, FeedURL, FolderConflict, Overrides, identify
from oko.subscriptions.telegram import TelegramConflict, locator
from oko.workers.control import JobControl


class ReaderApplication:
    def __init__(
        self,
        execution: Execution,
        jobs: JobControl,
        *,
        clock: Callable[[], float],
        wall_clock: Callable[[], float],
        sources: dict[str, FeedRuntime],
        sync_sources: Callable[[], None],
        interval_changed: Callable[[float], None],
        source_description: Callable[[str], str | None],
        rss_transport: httpx.AsyncBaseTransport | None,
        ai_transport: httpx.AsyncBaseTransport | None,
        telegram_http: TelegramHTTP,
        codex: CodexClient,
        stop: Callable[[], Awaitable[None]],
        set_power: Callable[[bool], Awaitable[None]],
    ) -> None:
        self.execution, self.jobs = execution, jobs
        self._completions: dict[str, tuple[tuple[str, str], FolderContents | None]] = {}
        self._actions, self._clock, self._wall_clock = execution._actions, clock, wall_clock
        self._sources = sources
        self._sync_sources, self._interval_changed = sync_sources, interval_changed
        self._source_description = source_description
        self._rss_transport, self._ai_transport = rss_transport, ai_transport
        self._telegram_http, self._codex_client = telegram_http, codex
        self.stop, self.set_power = stop, set_power
        self._feed_checks: dict[str, str] = {}
        self._codex_status = codex_status()
        self._collection_instance = secrets.token_hex(16)
        self._collection_revision = 0

    @property
    def _store(self) -> Store | None:
        return self.execution._store

    @property
    def _error(self) -> str | None:
        return self.execution._error

    @property
    def has_storage(self) -> bool:
        return self.execution._store is not None

    @property
    def enabled(self) -> bool:
        return self.execution.enabled

    @property
    def stopped(self) -> bool:
        return self.execution.stopped

    @property
    def facts(self) -> ReaderFacts:
        return self.execution.require_store().facts

    @property
    def subscriptions(self) -> SubscriptionRepository:
        return self.execution.require_store().subscriptions

    @property
    def reading(self) -> ReadingComposition:
        return self.execution.require_store().reading

    @property
    def versions(self) -> ReaderVersions:
        return self.execution.require_store().read_versions

    @property
    def retained_versions(self) -> ReaderVersions:
        return self.execution.retained_store().read_versions

    def snapshot(self) -> AbstractContextManager[None]:
        return read_snapshot(self.execution.require_store().db)

    @property
    def retained_subscriptions(self) -> SubscriptionRepository:
        return self.execution.retained_store().subscriptions

    def check_connection(self) -> None:
        with self.execution.read_access():
            self.execution.require_store().read_versions.check_connection()

    def collection_snapshot(self, feed_id: str | None = None) -> dict[str, Any]:
        current = self.execution.require_store()
        feeds = current.subscriptions.feeds_with_history(feed_id)
        bindings = current.subscriptions.telegram.bindings([feed['id'] for feed in feeds if feed['kind'] == 'telegram'])
        for feed in feeds:
            binding = bindings.get(feed['id'])
            feed['collection_access'] = (
                'Web' if binding and binding['kind'] == 'web' else feed.get('transport') or feed['kind']
            )
        sources = current.facts.collection_snapshot(
            feeds,
            self.execution._live(),
            'Oko is stopped' if not self.enabled else 'Work is paused',
            {
                identity: dict(
                    generation=attempt.job.generation,
                    elapsed_seconds=max(0.0, self._clock() - attempt.started),
                    stage=attempt.capture.stage,
                )
                for identity, attempt in self.jobs._collection_active.items()
            },
            details=feed_id is not None,
        )
        self._collection_revision += 1
        return dict(
            instance_id=self._collection_instance,
            revision=self._collection_revision,
            observed_at=self._wall_clock(),
            work_allowed=self.execution._live(),
            sources=self._clean_collection(sources),
        )

    def status_snapshot(self) -> dict[str, Any]:
        database_snapshot = read_snapshot(self._store.db) if self._store else nullcontext()
        with database_snapshot, reading_snapshot():
            return self._status()

    def _status(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        state['youtube'] = self.youtube_status() if self._store and not self.stopped else None
        now = self._wall_clock()
        current: list[dict[str, Any]] = []
        if self._error:
            current = [
                dict(
                    id='runtime:storage',
                    code='storage-unavailable',
                    operation='producer:storage',
                    title='Хранилище недоступно',
                    consequence='Сбор и обработка остановлены.',
                    next_step='Проверьте доступность хранилища; состояние не сбрасывается.',
                    objects=[],
                    created_at=now,
                    next_at=None,
                    state='current',
                )
            ]
        elif self._store:
            current = self._store.problems.current(now)
        state['problems'] = dict(current=current, updated_at=now)
        source_states = self._store.facts.source_statuses() if self._store else []
        names = {f['id']: f['title'] for f in self._store.subscriptions.feeds()} if self._store else {}
        source_states = [
            dict(s, title=names.get(s['feed_id'], s['feed_id']), changes=self._source_description(s['feed_id']))
            for s in source_states
            if s['feed_id'] in self._sources and s['feed_id'] in names
        ]
        return dict(
            **state,
            initial_histories=[
                dict(feed_id=f['id'], **f['initial_history'])
                for f in self._store.subscriptions.feeds_with_history()
                if f['initial_history']
            ]
            if self._store
            else [],
            sources=source_states,
            error=self._error,
            ready_sources=self._store.facts.ready_sources([feed for feed in self._sources if feed in names])
            if self._store and not self.stopped
            else 0,
            total_sources=sum(feed in names for feed in self._sources),
        )

    async def collect(self, feed: str | None = None, *, folder: str | None = None) -> None:
        async with self._actions:
            self.execution.require_work()
            self._sync_sources()
            with self.execution.read_access():
                if feed is not None:
                    if not any(entry['id'] == feed for entry in self.subscriptions.feeds()):
                        raise ActionError('missing', 'Фид недоступен')
                if folder is not None and not any(f['id'] == folder for f in self.subscriptions.folders()):
                    raise ActionError('missing', 'Папка недоступна')
                selected = {f['id'] for f in self.subscriptions.feeds() if folder is None or f['folder_id'] == folder}
            self.jobs.refresh_feeds([name for name in selected if feed is None or name == feed])

    def _require_visible_material(self, item: str) -> None:
        row = self.facts.item(item)
        if row is None or row['feed_id'] is None or not self.subscriptions.feeds(row['feed_id']):
            raise ActionError('missing', 'Материал недоступен')

    async def rebuild_publication(self, item: str) -> None:
        async with self._actions:
            self.execution.require_work()
            current = self.execution.require_store()
            with transaction(current.db):
                self._require_visible_material(item)
                if not current.collection_jobs.enqueue_rebuild(item):
                    raise ActionError('missing', 'Публикация не найдена')

    async def retry_material(self, item: str) -> None:
        async with self._actions:
            self.execution.require_work()
            current = self.execution.require_store()
            with transaction(current.db):
                self._require_visible_material(item)
                if not current.jobs.retry_material(item):
                    raise ActionError('missing', 'Материал недоступен')
                affected = {current.media.item_feed(item)}
                self.jobs.invalidate(affected)
            await self.jobs.cancel(affected, invalidate=False)

    def youtube_status(self) -> dict[str, Any]:
        result = self.execution.require_store().youtube.status(self._wall_clock())
        if not readable_timestamp(result['next_at']):
            result = dict(result, next_at=None, time_unknown=True)
        return result

    async def configure_youtube(self, body: Any) -> dict[str, Any]:
        async with self._actions:
            current = self.execution.require_store()
            try:
                with transaction(current.db):
                    current.youtube.configure(body)
                    self.jobs.invalidate()
            except ValueError:
                raise ActionError(
                    'invalid',
                    'Некорректные настройки прокси: нужен HTTP/HTTPS-адрес без учётных данных, пути и параметров',
                    code='source_connection_invalid',
                    expected=True,
                ) from None
            await self.jobs.cancel(invalidate=False)
            with current.db.access_lock:
                return self.youtube_status()

    async def viewed(self, item: str) -> None:
        async with self._actions:
            current = self.execution.require_store()
            with transaction(current.db):
                if not current.mutations.viewed(item):
                    raise ActionError('missing', 'Материал не найден')

    async def viewed_many(self, identities: list[str]) -> None:
        async with self._actions:
            current = self.execution.require_store()
            with transaction(current.db):
                members = current.reading.unviewed(identities)
                if members and not current.mutations.viewed_set(sorted(members)):
                    raise RuntimeError('Selected material disappeared during viewing')

    async def unviewed_many(self, identities: list[str]) -> None:
        async with self._actions:
            current = self.execution.require_store()
            with transaction(current.db):
                current.mutations.unviewed_set(identities)

    def _contents(self, owner: str, scope: Literal['folder', 'feed']) -> FolderContents:
        reading = self.reading
        try:
            return reading.contents(owner, scope)
        except LookupError as error:
            raise ActionError('missing', str(error)) from None

    def _preview(self, owner: str, scope: Literal['folder', 'feed']) -> dict[str, Any]:
        contents = self._contents(owner, scope)
        token = secrets.token_urlsafe(32)
        if len(self._completions) >= 128:
            del self._completions[next(iter(self._completions))]
        self._completions[token] = ((scope, owner), contents)
        return dict(token=token, cards=len(contents.cards), originals=len(contents.members))

    def _complete(self, owner: str, token: str, scope: Literal['folder', 'feed']) -> None:
        saved = self._completions.get(token)
        if not saved or saved[0] != (scope, owner):
            raise ActionError(
                'conflict',
                dict(
                    message='Подтверждение устарело. Проверьте количество снова.', preview=self._preview(owner, scope)
                ),
            )
        contents = saved[1]
        if contents is None:
            return
        if self._contents(owner, scope) != contents:
            raise ActionError(
                'conflict',
                dict(
                    message='Состав фида изменился. Подтвердите новое количество.'
                    if scope == 'feed'
                    else 'Состав папки изменился. Подтвердите новое количество.',
                    preview=self._preview(owner, scope),
                ),
            )
        self.execution.require_store().mutations.viewed_set([identity for identity, _ in contents.members])

    async def preview_completion(self, owner: str, scope: Literal['folder', 'feed']) -> dict[str, Any]:
        async with self._actions:
            with self.execution.read_access():
                return self._preview(owner, scope)

    async def complete(self, owner: str, token: str, scope: Literal['folder', 'feed']) -> None:
        async with self._actions:
            current = self.execution.require_store()
            with transaction(current.db):
                self._complete(owner, token, scope)
            self._completions[token] = ((scope, owner), None)

    async def change_history(self, identity: str, selection: InitialHistory | None) -> dict[str, Any]:
        async with self._actions:
            self.execution.require_work()
            current = self.execution.require_store()
            try:
                with transaction(current.db):
                    result = current.subscriptions.change_history(identity, selection)
                    if selection is None:
                        current.queue.cancel_history(identity)
                    self.jobs.invalidate()
                    current.collection_jobs.enqueue_discovery(identity)
            except LookupError as error:
                raise ActionError('missing', str(error)) from None
            except ValueError as error:
                raise ActionError('conflict', str(error), expected=True) from None
            await self.jobs.cancel(invalidate=False)
            self._sync_sources()
            return result

    async def rename_folder(self, identity: str, title: str) -> dict[str, Any]:
        async with self._actions:
            try:
                with transaction(self.execution.require_store().db):
                    return self.subscriptions.rename_folder(identity, title)
            except LookupError as error:
                raise ActionError('missing', str(error), expected=True) from None
            except FolderConflict as error:
                raise ActionError('conflict', str(error), code=error.code, expected=True) from None

    async def remove_folder(self, identity: str) -> None:
        async with self._actions:
            try:
                with transaction(self.execution.require_store().db):
                    self.subscriptions.remove_folder(identity)
            except LookupError as error:
                raise ActionError('missing', str(error), expected=True) from None
            except FolderConflict as error:
                raise ActionError('conflict', str(error), code=error.code, expected=True) from None

    async def patch_feed(self, identity: str, body: FeedPatch) -> dict[str, Any]:
        async with self._actions:
            current = self.execution.require_store()
            try:
                with transaction(current.db):
                    result, changed = current.effects.patch_feed(identity, body)
                    if changed:
                        self.jobs.invalidate({identity})
            except LookupError as error:
                record_caught('runtime.patch_feed')
                raise ActionError('invalid', str(error)) from None
            except ValueError as error:
                record_caught('runtime.patch_feed')
                raise ActionError('invalid', str(error)) from None
            if changed:
                await self.jobs.cancel({identity}, invalidate=False)
            else:
                await self.jobs.cancel_stale_ai()
            if 'transport' in body.model_fields_set:
                self._sync_sources()
            return result

    async def add_feed(self, body: AddFeed) -> dict[str, Any]:
        async with self._actions:
            self.execution.require_work()
            try:
                current = self.execution.require_store()
                if not self.execution._live():
                    raise ActionError(
                        'conflict',
                        'Откройте читатель для добавления фида',
                        expected=True,
                        code='source_connection_invalid',
                    )
                url = normalized(body.url)
                if self._feed_checks.get(body.verification) != url:
                    raise ActionError(
                        'invalid', 'Сначала проверьте текущий URL фида', expected=True, code='verification_expired'
                    )
                with transaction(current.db):
                    lock_graph(current.db)
                    return current.subscriptions.add_feed(body.model_copy(update={'url': url}))
            except ValueError as error:
                record_caught('runtime.add_feed')
                raise ActionError('invalid', str(error), code='source_connection_invalid') from error

    async def verify_feed(self, body: FeedURL) -> dict[str, Any]:
        async with self._actions:
            self.execution.require_work()
            check = _ExternalCheck(self.execution)
            if not self.execution._live():
                raise ActionError('conflict', 'Откройте читатель для проверки фида', code='source_connection_invalid')
            try:
                url = normalized(body.url)
                _, kind, _ = identify(url)
                if kind not in ('rss', 'youtube'):
                    raise ValueError('Для Telegram используйте подключение Telegram-источника')
                diagnostic_source.set('Проверка фида · ' + url)
                with self.execution.read_access():
                    existing = self.subscriptions.existing_feed(url)
            except (ValueError, SourceError) as error:
                raise ActionError(
                    'invalid',
                    error.label if isinstance(error, SourceError) else str(error),
                    code='source_connection_invalid',
                ) from error

            async def download_title() -> str:
                async with asyncio.timeout(25):
                    raw, _, _ = await RSSHTTP(self._rss_transport).download(url)
                    return feed_title(raw)

            pending = check.start(download_title()) if not existing else None
        try:
            title = existing['title'] if existing else await pending if pending else ''
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if caller and caller.cancelling():
                raise
            raise ActionError(
                'conflict',
                'Проверка фида прервана; повторите действие',
                expected=True,
                code='source_connection_invalid',
            ) from None
        except (SourceError, TimeoutError, httpx.InvalidURL) as error:
            raise ActionError(
                'invalid',
                error.label
                if isinstance(error, SourceError)
                else 'Неверный URL фида'
                if isinstance(error, httpx.InvalidURL)
                else 'Проверка фида не завершилась за 25 секунд',
                code='source_unavailable'
                if isinstance(error, (SourceError, TimeoutError))
                else 'source_connection_invalid',
            ) from error
        async with check.accept():
            verification = secrets.token_urlsafe(24)
            self._feed_checks[verification] = url
            if len(self._feed_checks) > 100:
                del self._feed_checks[next(iter(self._feed_checks))]
            with self.execution.read_access():
                return dict(
                    url=url,
                    title=title,
                    kind=kind,
                    verification=verification,
                    existing=self.subscriptions.existing_feed(url),
                )

    async def update_settings(self, scope: str, owner: str, body: Overrides) -> dict[str, Any]:
        async with self._actions:
            try:
                current = self.execution.require_store()
                with transaction(current.db):
                    change = current.effects.update_settings(scope, owner, body)
                    current.fault('settings_after_jobs')
                self._interval_changed(change.interval)
                if change.changed:
                    await self.jobs.cancel_stale_ai()
                return change.value
            except LookupError as error:
                record_caught('runtime.update_settings')
                raise ActionError('missing', str(error)) from None
            except ValueError as error:
                record_caught('runtime.update_settings')
                raise ActionError('invalid', str(error)) from None

    async def configure_processor(self, config: ProcessorConfig) -> None:
        async with self._actions:
            current = self.execution.require_store()
            with transaction(current.db):
                changed = current.effects.configure_processor(config)
            if changed:
                await self.jobs.cancel_stale_ai()

    async def check_processor(self) -> dict[str, Any]:
        async with self._actions:
            self.execution.require_work()
            check = _ExternalCheck(self.execution)
            if not self.execution._live():
                raise ActionError('conflict', 'Откройте читатель для подключения', code='processor_unavailable')
            with self.execution.read_access():
                config = self.subscriptions.processor_config()
            if not config:
                raise ActionError('conflict', 'llama.cpp не настроен', code='processor_unavailable')
            pending = check.start(LlamaCpp(config, self._ai_transport).check())
        try:
            result = await pending
        except ProcessingError as error:
            record_caught('runtime.check_processor')
            raise ActionError('conflict', error.label, code='processor_unavailable') from None
        except asyncio.CancelledError:
            raise ActionError('conflict', 'Проверка прервана', expected=True, code='processor_unavailable') from None
        async with check.accept():
            return result

    def codex_status(self) -> dict[str, Any]:
        config = self.subscriptions.codex_config()
        return dict(self._codex_status, config=config.model_dump() if config else None)

    async def codex_models(self) -> list[dict[str, Any]]:
        async with self._actions:
            self.execution.require_work()
            check = _ExternalCheck(self.execution)
            if not self.execution._live():
                raise ActionError('conflict', 'Откройте читатель для подключения', code='processor_unavailable')
            pending = check.start(self._codex_client.catalog())
        try:
            result = await pending
        except ProcessingError as error:
            raise ActionError('conflict', error.label, code='processor_unavailable') from None
        except asyncio.CancelledError:
            raise ActionError(
                'conflict', 'Загрузка каталога прервана', expected=True, code='processor_unavailable'
            ) from None
        async with check.accept():
            return result

    async def configure_codex(self, config: CodexSettings) -> None:
        # Validate against fresh catalog outside the action lock. Saving cannot
        # stop the in-flight generation or increase any freshness generation.
        current = self.execution.require_store()
        models = await self.codex_models()
        try:
            config.validate_catalog(models)
        except ProcessingError as error:
            raise ActionError('invalid', error.label, code='processor_choice_invalid') from None
        async with self._actions:
            if self._store is not current or not self.execution._live():
                raise ActionError(
                    'conflict', 'Сохранение настроек прервано', expected=True, code='processor_unavailable'
                )
            with transaction(current.db):
                current.effects.configure_codex(config)

    async def check_codex(self) -> dict[str, Any]:
        async with self._actions:
            self.execution.require_work()
            check = _ExternalCheck(self.execution)
            if not self.execution._live():
                raise ActionError('conflict', 'Откройте читатель для подключения', code='processor_unavailable')
            pending = check.start(self._codex_client.check())
        try:
            result = await pending
        except asyncio.CancelledError:
            raise ActionError(
                'conflict', 'Проверка Codex прервана', expected=True, code='processor_unavailable'
            ) from None
        async with check.accept():
            self._codex_status = result
            if self.jobs.metrics:
                self.jobs.metrics.observe_codex(bool(result.get('available')))
        return result

    async def retry_filter(self, item: str) -> None:
        async with self._actions:
            self.execution.require_work()
            with transaction(self.execution.require_store().db):
                self._require_visible_material(item)
                if not self.jobs.retry_processing(item, 'filter'):
                    raise ActionError('missing', 'Фильтрация не включена')
            await self.jobs.cancel_stale_ai()

    async def retry_theses(self, item: str) -> None:
        async with self._actions:
            self.execution.require_work()
            with transaction(self.execution.require_store().db):
                self._require_visible_material(item)
                if not self.jobs.retry_processing(item, 'theses'):
                    raise ActionError('missing', 'Тезисы для материала не включены')

    async def regenerate(self, item: str) -> None:
        async with self._actions:
            self.execution.require_work()
            with transaction(self.execution.require_store().db):
                self._require_visible_material(item)
                if not self.jobs.retry_processing(item, 'theses'):
                    raise ActionError('missing', 'Результат недоступен для пересоздания')

    async def connect_telegram_binding(
        self, source: str, folder: str, history: InitialHistory | None, feed_id: str | None = None
    ) -> dict[str, Any]:

        kind, address = locator(source)
        async with self._actions:
            self.execution.require_work()
            connection = _ExternalCheck(self.execution)
            if not self.execution._live():
                raise ActionError('conflict', 'Откройте читатель для подключения', expected=True)
            with self.execution.read_access():
                subscriptions = self.subscriptions
                duplicates = subscriptions.telegram.owners([(kind, str(address))], active_only=True)
                if any(identity != feed_id for identity in duplicates):
                    raise TelegramConflict(
                        'duplicate_source', subscriptions.telegram.duplicates(duplicates), 'Источник уже подключён'
                    )
                previous = subscriptions.telegram.binding(feed_id) if feed_id else None
                if feed_id and not previous:
                    raise TelegramConflict(
                        'access_immutable', dict(feed_id=feed_id), 'Фид не найден или не имеет привязки Telegram'
                    )
                if feed_id and not subscriptions.feed(feed_id):
                    raise TelegramConflict(
                        'access_immutable',
                        dict(feed_id=feed_id),
                        'Этот сохранённый фид ещё не поддерживает смену доступа',
                    )
        if kind != 'username':
            raise ValueError('Веб-доступ требует публичный username')

        async with connection.accept(require_work=True):
            pending = connection.start(preview(str(address), self._telegram_http))
        try:
            info = await pending
        except SourceError as error:
            raise TelegramConflict('source_unavailable', dict(retry_at=None), error.label, 503) from None
        binding = dict(kind='web', username=info['username'], preview_url=info['preview_url'])
        async with connection.accept() as current:
            if feed_id:
                with current.db.access_lock:
                    binding_changed = current.subscriptions.telegram.binding(feed_id) != previous
                if binding_changed:
                    raise TelegramConflict(
                        'source_identity_conflict',
                        dict(feed_id=feed_id),
                        'Привязка изменилась во время проверки; повторите действие',
                    )
                try:
                    with transaction(current.db):
                        result = current.subscriptions.change_telegram_access(feed_id, binding, info)
                        current.collection_jobs.change_adapter(feed_id)
                        self.jobs.invalidate({feed_id})
                except INTEGRITY_ERRORS:
                    raise TelegramConflict(
                        'source_identity_conflict', dict(feed_id=feed_id), 'Внешний ключ уже принадлежит другому фиду'
                    ) from None
                await self.jobs.cancel({feed_id}, invalidate=False)
                self._sources.pop(feed_id, None)
            else:
                with transaction(current.db):
                    result = current.subscriptions.connect_telegram(binding, info, source, folder, history)
            self._sync_sources()
            return result

    async def remove_feed(self, identity: str) -> None:
        async with self._actions:
            current = self.execution.require_store()
            with transaction(current.db):
                current.subscriptions.remove_feed(identity)

    def _clean_collection(self, value: Any) -> Any:
        diagnostics = self.execution.diagnostics
        strings: dict[str, str] = {}

        def clean(value: Any) -> Any:
            if isinstance(value, str):
                if value not in strings:
                    strings[value] = diagnostics.clean(value) if diagnostics else value
                return strings[value]
            if isinstance(value, list):
                return [clean(item) for item in value]
            if isinstance(value, dict):
                result = {key: clean(item) for key, item in value.items()}
                if 'url' in value and result['url'] != value['url']:
                    result['redacted'] = True
                return result
            return value

        return clean(value)

    def metrics_snapshot(self) -> Snapshot:
        current = self.execution.require_store()
        with current.db.access_lock:
            jobs = current.facts.work_summary(include_problems=True)
            return Snapshot(
                current.subscriptions.work_enabled(),
                [
                    (j.kind, j.status, j.count, j.error_code not in (None, 'youtube-admission', TELEGRAM_ONLY))
                    for j in jobs
                ],
                False,
                False,
            )
