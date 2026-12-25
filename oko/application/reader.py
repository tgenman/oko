from oko.storage.database import INTEGRITY_ERRORS

"""Application actions and reader state; background scheduling stays outside."""
from oko.storage.reading import reading_snapshot
import asyncio
from dataclasses import dataclass
from contextlib import nullcontext
from collections.abc import Awaitable, Callable
import secrets
from typing import Any, Literal
import httpx
from oko.collection.rss import RSSHTTP, feed_title, normalized
from oko.collection.contracts import SourceError
from oko.collection.sources import FeedRuntime
from oko.processing.llamacpp import LlamaCpp
from oko.processing.config import ProcessorConfig
from oko.processing.contracts import ProcessingError
from oko.processing.execution import CodexSettings
from oko.processing.codex import Codex, CodexClient, status as codex_status
from oko.collection.telegram.http import TelegramHTTP
from oko.storage.store import Store
from oko.subscriptions.subscriptions import AddFeed, FeedURL, Overrides, FeedPatch, FolderConflict, identify
from oko.subscriptions.history import InitialHistory
from oko.subscriptions.telegram import TelegramConflict
from oko.diagnostics import Journal, diagnostic_source, record_caught
from oko.execution import Execution, ActionError, _ExternalCheck
from oko.workers.control import JobControl
from oko.storage.transaction import transaction, read_snapshot
from oko.application.subscription_service import subscription_service
from oko.application.reader_queries import reader_queries
from oko.services.reading import ReadingService
from oko.storage.reading_mutations import ReadingMutations
from oko.storage.reader_facts import ReaderFacts
from oko.services.connections import ConnectionService
from oko.storage.connection_repositories import TelegramConnections, ProcessorConnections
from oko.services.commands import CommandJournal


@dataclass(frozen=True)
class StatusSnapshot:
    state: dict[str, Any]
    bindings: dict[str, dict[str, Any]]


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
        self.subscriptions = subscription_service(execution.require_store)
        self.queries = reader_queries(execution.require_store)
        self.reading = ReadingService(
            access=lambda: execution.require_store().db.access_lock,
            contents=lambda: execution.require_store().reading,
            mutations=lambda: ReadingMutations(execution.require_store()),
        )
        self.connections = ConnectionService(
            access=lambda: execution.require_store().db.access_lock,
            telegram=lambda: TelegramConnections(execution.require_store()),
            processor=lambda: ProcessorConnections(execution.require_store()),
            youtube=lambda: execution.require_store().youtube,
        )
        self.commands = CommandJournal(
            access=lambda: execution.require_store().db.access_lock,
            records=lambda: execution.require_store().problems,
            facts=ReaderFacts(execution.require_store),
            clock=wall_clock,
        )
        self.final_queries = reader_queries(execution.retained_store)
        self._actions, self._clock, self._wall_clock = execution._actions, clock, wall_clock
        self._sources = sources
        self._sync_sources, self._interval_changed = sync_sources, interval_changed
        self._source_description = source_description
        self._rss_transport, self._ai_transport = rss_transport, ai_transport
        self._telegram_http, self._codex_client = telegram_http, codex
        self.stop, self.set_power = stop, set_power
        self._cancel = jobs.cancel
        self._feed_checks: dict[str, str] = {}
        self._last_problems: dict[str, Any] = dict(current=[], recent=[], count=0, updated_at=wall_clock())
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
    def diagnostics(self) -> Journal | None:
        return self.execution.diagnostics

    @property
    def reader_finish(self) -> Callable[[], Awaitable[None]] | None:
        return self.execution.reader_finish

    @reader_finish.setter
    def reader_finish(self, value: Callable[[], Awaitable[None]]) -> None:
        self.execution.reader_finish = value

    @property
    def reader_advance(self) -> Callable[[], None] | None:
        return self.execution.reader_advance

    @reader_advance.setter
    def reader_advance(self, value: Callable[[], None]) -> None:
        self.execution.reader_advance = value

    def _live(self) -> bool:
        return self.execution._live()

    def require_work(self) -> None:
        self.execution.require_work()

    def require_store(self) -> Store:
        return self.execution.require_store()

    def material_was_viewed(self, identity: str) -> bool:
        if self._store:
            return self.queries.was_viewed(identity)
        return False

    def collection_snapshot(self, feed_id: str | None = None) -> dict[str, Any]:
        current = self.require_store()
        feeds = self.queries.feeds_with_history(feed_id)
        bindings = self.queries.bindings([feed['id'] for feed in feeds if feed['kind'] == 'telegram'])
        for feed in feeds:
            binding = bindings.get(feed['id'])
            feed['collection_access'] = (
                'Web' if binding and binding['kind'] == 'web' else feed.get('transport') or feed['kind']
            )
        sources = current.collection_status.snapshot(
            feeds,
            self._live(),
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
            work_allowed=self._live(),
            sources=self._clean_collection(sources),
        )

    def status_snapshot(self) -> StatusSnapshot:
        candidates = None
        database_snapshot = read_snapshot(self._store.db) if self._store else nullcontext()
        with database_snapshot, reading_snapshot():
            if self._store and not self.stopped:
                candidates = self._store.problems.candidates(self._wall_clock())
            feeds = {f['id']: f for f in self._store.subscriptions.feeds()} if self._store else {}
            bindings = (
                self._store.subscriptions.telegram.bindings(list(feeds)) if self._store and not self.stopped else {}
            )
            state = self._status()
        if candidates is not None and self._store:
            self._last_problems = self._store.problems.reconcile(candidates, self._wall_clock(), feeds)
            damaged = {
                entry['feed_id'] for entry in state.get('initial_histories', []) if entry.get('state') == 'damaged'
            }
            still_damaged = {
                obj['id']
                for problem in self._last_problems['current']
                if problem['code'] == 'history-invalid'
                for obj in problem['objects']
                if obj['kind'] == 'feed'
            }
            if damaged - still_damaged:
                with read_snapshot(self._store.db), reading_snapshot():
                    state = self._status()
            if not self._error:
                state['problems'] = self._last_problems
        return StatusSnapshot(state, bindings)

    def _status(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        state['youtube'] = self.youtube_status() if self._store and not self.stopped else None
        state['problems'] = self._last_problems
        if self._error:
            state['problems'] = dict(
                current=[
                    dict(
                        id='runtime:storage',
                        code='storage-unavailable',
                        operation='producer:storage',
                        section='action',
                        title='Хранилище недоступно',
                        consequence='Сбор и обработка остановлены.',
                        next_step='Проверьте доступность хранилища; состояние не сбрасывается.',
                        objects=[],
                        action=None,
                        created_at=self._wall_clock(),
                        next_at=None,
                        state='current',
                        finished_at=None,
                        outcome=None,
                    )
                ],
                recent=[],
                count=1,
                updated_at=self._wall_clock(),
            )
        state['viewed_ids'] = []
        source_states = self._store.source_statuses() if self._store else []
        names = {f['id']: f['title'] for f in self._store.subscriptions.feeds()} if self._store else {}
        source_states = [
            dict(s, title=names.get(s['feed_id'], s['feed_id']), changes=self._source_description(s['feed_id']))
            for s in source_states
            if s['feed_id'] in self._sources and s['feed_id'] in names
        ]
        return dict(
            **state,
            initial_histories=[
                dict(feed_id=f['id'], state='damaged')
                if f.get('initial_history_invalid')
                else dict(feed_id=f['id'], **f['initial_history'])
                for f in self._store.subscriptions.feeds_with_history()
                if f['initial_history'] or f.get('initial_history_invalid')
            ]
            if self._store
            else [],
            sources=source_states,
            error=self._error,
            ready_sources=self._store.ready_sources([feed for feed in self._sources if feed in names])
            if self._store and not self.stopped
            else 0,
            total_sources=sum(feed in names for feed in self._sources),
        )

    async def action_started(
        self, identity: str, context: dict[str, Any], *, restart: bool = False, expected_identity: str | None = None
    ) -> None:
        async with self._actions:
            if self.has_storage and not self.stopped:
                with transaction(self.require_store().db):
                    self.commands.started(identity, context, restart, expected_identity)

    async def action_failed(self, identity: str, error_json: str) -> None:
        async with self._actions:
            if self.has_storage and not self.stopped:
                with transaction(self.require_store().db):
                    self.commands.failed(identity, error_json)

    async def action_finished(self, identity: str, succeeded: bool) -> None:
        async with self._actions:
            if self.has_storage and not self.stopped:
                with transaction(self.require_store().db):
                    self.commands.finished(identity, succeeded)

    async def report_action(self, identity: str, context: dict[str, Any], result: str) -> str:
        async with self._actions:
            with transaction(self.require_store().db):
                return self.commands.report(identity, context, result)

    async def abandon_problem(
        self, identity: str, validate_context: Callable[[Any, str, Any], bool] | None = None
    ) -> None:
        async with self._actions:
            with transaction(self.require_store().db):
                self.commands.abandon(identity, validate_context)

    async def collect(self, feed: str | None = None, *, folder: str | None = None) -> None:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            self._sync_sources()
            if feed is not None:
                saved = next((entry for entry in self.queries.feeds() if entry['id'] == feed), None)
                if saved is None:
                    raise ActionError('missing', 'Фид недоступен')
                if saved['connection'] == 'deleting':
                    raise ActionError('conflict', 'Фид удаляется', code='deletion_in_progress')
            if folder is not None and not any(f['id'] == folder for f in self.queries.folders()):
                raise ActionError('missing', 'Папка недоступна')
            selected = {
                f['id']
                for f in self.queries.feeds()
                if f['connection'] != 'deleting' and (folder is None or f['folder_id'] == folder)
            }
            for source_feed in selected:
                if feed is None or feed == source_feed:
                    self.jobs.refresh_feed(source_feed)

    def _require_visible_material(self, item: str) -> None:
        row = self.queries.item(item)
        if row is None or row['feed_id'] is None or not self.queries.feeds(row['feed_id']):
            raise ActionError('missing', 'Материал недоступен')

    async def rebuild_publication(self, item: str) -> None:
        async with self._actions:
            self.require_work()
            with transaction(self.require_store().db):
                self._require_visible_material(item)
                if not self.require_store().jobs.enqueue_rebuild(item):
                    raise ActionError('missing', 'Публикация не найдена')

    async def retry_material(self, item: str) -> None:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            with transaction(current.db):
                self._require_visible_material(item)
                if not self.jobs.retry_material(item):
                    raise ActionError('missing', 'Материал недоступен')
                affected = {current.item_feed(item)}
                self.jobs.invalidate(affected)
            await self.jobs.cancel(affected, invalidate=False)

    def youtube_status(self) -> dict[str, Any]:
        result = self.connections.youtube_status(self._wall_clock())
        from oko.storage.problems import _readable_timestamp

        if not _readable_timestamp(result['next_at']):
            result = dict(result, next_at=None, time_unknown=True)
        return result

    async def configure_youtube(self, body: Any) -> dict[str, Any]:
        async with self._actions:
            current = self.require_store()
            try:
                with transaction(current.db):
                    self.connections.configure_youtube(body)
                    self.jobs.invalidate()
            except ValueError:
                raise ActionError(
                    'invalid',
                    'Некорректные настройки прокси: нужен HTTP/HTTPS-адрес без учётных данных, пути и параметров',
                    expected=True,
                ) from None
            await self.jobs.cancel(invalidate=False)
            return self.youtube_status()

    async def viewed(self, item: str) -> None:
        async with self._actions:
            with transaction(self.require_store().db):
                self.reading.viewed(item)

    async def viewed_many(self, identities: list[str]) -> None:
        async with self._actions:
            with transaction(self.require_store().db):
                self.reading.viewed_many(identities)

    async def unviewed_many(self, identities: list[str]) -> None:
        async with self._actions:
            with transaction(self.require_store().db):
                self.reading.unviewed_many(identities)

    def _completion_preview(
        self, folder: str, current: Store, scope: Literal['folder', 'feed'] = 'folder'
    ) -> dict[str, Any]:
        return self.reading.preview(folder, scope)

    async def preview_completion(self, folder: str) -> dict[str, Any]:
        async with self._actions:
            return self._completion_preview(folder, self.require_store())

    async def preview_feed_completion(self, feed: str) -> dict[str, Any]:
        async with self._actions:
            return self._completion_preview(feed, self.require_store(), 'feed')

    async def complete_feed(self, feed: str, token: str) -> None:
        await self.complete_folder(feed, token, scope='feed')

    async def complete_folder(self, folder: str, token: str, *, scope: Literal['folder', 'feed'] = 'folder') -> None:
        async with self._actions:
            current = self.require_store()
            with transaction(current.db):
                self.reading.complete(folder, token, scope)
            self.reading.accepted(folder, token, scope)
            if current.status()['deleting']:
                raise ActionError('unavailable', 'Удаление не завершено. Око повторит попытку; ошибка видна в статусе.')

    async def pause_history(self, identity: str, paused: bool) -> dict[str, Any]:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            if paused:
                raise ActionError('conflict', 'Ручная пауза истории удалена; используйте обновление фида')
            try:
                with transaction(current.db):
                    result = self.subscriptions.pause_history(identity, False)
            except LookupError as error:
                raise ActionError('missing', str(error)) from None
            except ValueError as error:
                raise ActionError('invalid', str(error)) from None
            self._sync_sources()
            self.jobs.refresh_feed(identity)
            return result

    async def change_history(self, identity: str, selection: InitialHistory | None) -> dict[str, Any]:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            try:
                with transaction(current.db):
                    result = self.subscriptions.change_history(identity, selection)
                    if selection is None:
                        self.jobs.cancel_history(identity)
                    self.jobs.invalidate()
            except LookupError as error:
                raise ActionError('missing', str(error)) from None
            except ValueError as error:
                raise ActionError('conflict', str(error), expected=True) from None
            await self.jobs.cancel(invalidate=False)
            self._sync_sources()
            self.jobs.enqueue_discovery(identity)
            return result

    async def rename_folder(self, identity: str, title: str) -> dict[str, Any]:
        async with self._actions:
            try:
                with transaction(self.require_store().db):
                    return self.subscriptions.rename_folder(identity, title)
            except LookupError as error:
                raise ActionError('missing', str(error), expected=True) from None
            except FolderConflict as error:
                raise ActionError('conflict', str(error), code=error.code, expected=True) from None

    async def remove_folder(self, identity: str) -> None:
        async with self._actions:
            try:
                with transaction(self.require_store().db):
                    self.subscriptions.remove_folder(identity)
            except LookupError as error:
                raise ActionError('missing', str(error), expected=True) from None
            except FolderConflict as error:
                raise ActionError('conflict', str(error), code=error.code, expected=True) from None

    async def patch_feed(self, identity: str, body: FeedPatch) -> dict[str, Any]:
        async with self._actions:
            current = self.require_store()
            try:
                with transaction(current.db):
                    result, changed = self.subscriptions.patch_feed(identity, body)
                    if changed:
                        self.jobs.invalidate({identity})
            except LookupError as error:
                record_caught('runtime.patch_feed')
                raise ActionError('missing', str(error)) from None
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
            self.require_work()
            try:
                current = self.require_store()
                if not self._live():
                    raise ActionError('conflict', 'Откройте читатель для добавления фида', expected=True)
                url = normalized(body.url)
                if self._feed_checks.get(body.verification) != url:
                    raise ActionError(
                        'invalid', 'Сначала проверьте текущий URL фида', expected=True, code='verification_expired'
                    )
                with transaction(current.db):
                    return self.subscriptions.add_feed(body.model_copy(update={'url': url}))
            except ValueError as error:
                record_caught('runtime.add_feed')
                raise ActionError('invalid', str(error)) from error

    async def verify_feed(self, body: FeedURL) -> dict[str, Any]:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            if not self._live():
                raise ActionError('conflict', 'Откройте читатель для проверки фида')
            check = _ExternalCheck(self.execution, current)
            try:
                url = normalized(body.url)
                _, kind, _ = identify(url)
                if kind not in ('rss', 'youtube'):
                    raise ValueError('Для Telegram используйте подключение Telegram-источника')
                diagnostic_source.set('Проверка фида · ' + url)
                existing = self.subscriptions.existing_feed(url)
            except (ValueError, SourceError) as error:
                raise ActionError('invalid', error.label if isinstance(error, SourceError) else str(error)) from error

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
            raise ActionError('conflict', 'Проверка фида прервана; повторите действие', expected=True) from None
        except (SourceError, TimeoutError, httpx.InvalidURL) as error:
            raise ActionError(
                'invalid',
                error.label
                if isinstance(error, SourceError)
                else 'Неверный URL фида'
                if isinstance(error, httpx.InvalidURL)
                else 'Проверка фида не завершилась за 25 секунд',
                code='source_unavailable' if isinstance(error, (SourceError, TimeoutError)) else None,
            ) from error
        async with check.accept() as current:
            verification = secrets.token_urlsafe(24)
            self._feed_checks[verification] = url
            if len(self._feed_checks) > 100:
                del self._feed_checks[next(iter(self._feed_checks))]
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
                current = self.require_store()
                with transaction(current.db):
                    change = self.subscriptions.update_settings(scope, owner, body)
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
            with transaction(self.require_store().db):
                changed = self.connections.configure_processor(config)
            if changed:
                await self.jobs.cancel_stale_ai()

    async def check_processor(self) -> dict[str, Any]:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            if not self._live():
                raise ActionError('conflict', 'Откройте читатель для подключения')
            config = self.queries.processor_config()
            if not config:
                raise ActionError('conflict', 'llama.cpp не настроен')
            check = _ExternalCheck(self.execution, current)
            pending = check.start(LlamaCpp(config, self._ai_transport).check())
        try:
            result = await pending
        except ProcessingError as error:
            record_caught('runtime.check_processor')
            raise ActionError('conflict', error.label) from None
        except asyncio.CancelledError:
            raise ActionError('conflict', 'Проверка прервана', expected=True) from None
        async with check.accept():
            return result

    def codex_status(self) -> dict[str, Any]:
        self.require_store()
        config = self.connections.codex_config()
        return dict(self._codex_status, config=config.model_dump() if config else None)

    async def codex_models(self) -> list[dict[str, Any]]:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            if not self._live():
                raise ActionError('conflict', 'Откройте читатель для подключения')
            check = _ExternalCheck(self.execution, current)
            pending = check.start(self._codex_client.catalog())
        try:
            result = await pending
        except ProcessingError as error:
            raise ActionError('conflict', error.label) from None
        except asyncio.CancelledError:
            raise ActionError('conflict', 'Загрузка каталога прервана', expected=True) from None
        async with check.accept():
            return result

    async def configure_codex(self, config: CodexSettings) -> None:
        # Validate against fresh catalog outside the action lock. Saving cannot
        # stop the in-flight generation or increase any freshness generation.
        current = self.require_store()
        models = await self.codex_models()
        try:
            config.validate_catalog(models)
        except ProcessingError as error:
            raise ActionError('invalid', error.label) from None
        async with self._actions:
            if self._store is not current or not self._live():
                raise ActionError('conflict', 'Сохранение настроек прервано', expected=True)
            with transaction(current.db):
                self.connections.configure_codex(config)

    async def check_codex(self) -> dict[str, Any]:
        async with self._actions:
            self.require_work()
            current = self.require_store()
            if not self._live():
                raise ActionError('conflict', 'Откройте читатель для подключения')
            check = _ExternalCheck(self.execution, current)
            pending = check.start(self._codex_client.check())
        try:
            result = await pending
        except asyncio.CancelledError:
            raise ActionError('conflict', 'Проверка Codex прервана', expected=True) from None
        async with check.accept():
            self._codex_status = result
            if self.jobs.metrics:
                self.jobs.metrics.observe_codex(bool(result.get('available')))
        return result

    async def retry_filter(self, item: str) -> None:
        async with self._actions:
            self.require_work()
            with transaction(self.require_store().db):
                self._require_visible_material(item)
                if not self.jobs.retry_filter(item):
                    raise ActionError('missing', 'Фильтрация не включена')
            await self.jobs.cancel_stale_ai()

    async def retry_theses(self, item: str) -> None:
        async with self._actions:
            self.require_work()
            with transaction(self.require_store().db):
                self._require_visible_material(item)
                if not self.jobs.retry_theses(item):
                    raise ActionError('missing', 'Тезисы для материала не включены')

    async def regenerate(self, item: str) -> None:
        async with self._actions:
            self.require_work()
            with transaction(self.require_store().db):
                self._require_visible_material(item)
                if not self.jobs.retry_theses(item):
                    raise ActionError('missing', 'Результат недоступен для пересоздания')

    async def connect_telegram_binding(
        self, source: str, folder: str, history: InitialHistory | None, feed_id: str | None = None
    ) -> dict[str, Any]:
        from oko.subscriptions.telegram import locator, TelegramConflict

        kind, address = locator(source)
        async with self._actions:
            self.require_work()
            current = self.require_store()
            if not self._live():
                raise ActionError('conflict', 'Откройте читатель для подключения', expected=True)
            duplicates = self.connections.owners([(kind, str(address))], active_only=True)
            if any(identity != feed_id for identity in duplicates):
                raise TelegramConflict(
                    'duplicate_source', self.connections.duplicates(duplicates), 'Источник уже подключён'
                )
            previous = self.queries.binding(feed_id) if feed_id else None
            if feed_id and not previous:
                raise TelegramConflict(
                    'access_immutable', dict(feed_id=feed_id), 'Фид не найден или не имеет привязки Telegram'
                )
            if feed_id and not self.connections.supports_access_change(feed_id):
                raise TelegramConflict(
                    'access_immutable', dict(feed_id=feed_id), 'Этот сохранённый фид ещё не поддерживает смену доступа'
                )
            connection = _ExternalCheck(self.execution, current)
        if kind != 'username':
            raise ValueError('Веб-доступ требует публичный username')
        from oko.collection.telegram.web import preview

        async with connection.accept(require_work=True):
            pending = connection.start(preview(str(address), self._telegram_http))
        try:
            info = await pending
        except SourceError as error:
            raise TelegramConflict('source_unavailable', dict(retry_at=None), error.label, 503) from None
        binding = dict(kind='web', username=info['username'], preview_url=info['preview_url'])
        async with connection.accept() as current:
            if feed_id:
                if self.queries.binding(feed_id) != previous:
                    raise TelegramConflict(
                        'source_identity_conflict',
                        dict(feed_id=feed_id),
                        'Привязка изменилась во время проверки; повторите действие',
                    )
                try:
                    with transaction(current.db):
                        result = self.connections.change_access(feed_id, binding, info)
                        self.jobs.change_adapter(feed_id)
                        self.jobs.invalidate({feed_id})
                except INTEGRITY_ERRORS:
                    raise TelegramConflict(
                        'source_identity_conflict', dict(feed_id=feed_id), 'Внешний ключ уже принадлежит другому фиду'
                    ) from None
                await self.jobs.cancel({feed_id}, invalidate=False)
                self._sources.pop(feed_id, None)
            else:
                with transaction(current.db):
                    result = self.connections.connect(binding, info, source, folder, history)
            self._sync_sources()
            return result

    async def remove_feed(self, identity: str) -> None:
        async with self._actions:
            current = self.require_store()
            with transaction(current.db):
                self.subscriptions.remove_feed(identity)

    def _clean_collection(self, value: Any) -> Any:
        diagnostics = self.diagnostics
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
