"""Collection cron owns source/media attempts and their adapter calls."""

import asyncio
import secrets
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from typing import Any

import httpx

from oko.collection.adapter_errors import source_error
from oko.collection.adapters import (
    AdapterErrorKind,
    AdapterException,
    AdapterIssue,
    ExternalKey,
    ExternalReference,
    FeedAdapter,
    Platform,
    PublicationContent,
)
from oko.collection.contracts import (
    CaptionsClient,
    DiscoveryResult,
    SourceDeferred,
    SourceError,
    SourceObservation,
    SourceSkipped,
    SourceUnavailable,
)
from oko.collection.http import SourceHTTP
from oko.collection.rebuild_types import PreparedFile, PreparedReplacement
from oko.collection.request_observation import Capture
from oko.collection.rss_adapter import RSSAdapter
from oko.collection.sources import FeedRuntime, Sources
from oko.collection.telegram.adapter import TelegramWebAdapter
from oko.collection.telegram.http import TelegramHTTP
from oko.collection.youtube.access import CaptionsBlocked, CaptionsDeferred, proxy_url
from oko.collection.youtube.adapter import YouTubeAdapter
from oko.collection.youtube.history import HistoryClient
from oko.collection.youtube.source import LocalCaptions
from oko.diagnostics import (
    Journal,
    capture_scope,
    diagnostic_materials,
    diagnostic_source,
    exception_details,
    record_caught,
)
from oko.domain.job import Job
from oko.domain.publication import PublicationIdentityConflict, PublicationOwnershipConflict
from oko.execution import ActionError, Execution
from oko.observability import event
from oko.storage.database import INTEGRITY_ERRORS
from oko.storage.library import files, publication_links
from oko.storage.library.media import MediaDownload, MediaOutput
from oko.storage.media_paths import existing_file
from oko.storage.processing.rebuild import RebuildRepository
from oko.storage.store import Store
from oko.storage.transaction import lock_graph
from oko.storage.work import transitions
from oko.storage.work.job_repository import JobRepository
from oko.subscriptions.telegram import TelegramConflict
from oko.workers.control import JobControl, _CollectionAttempt
from oko.workers.feed_discovery import discover_rss, discover_telegram, discover_youtube
from oko.workers.rebuild import collect

_HISTORY_UNCAPTURED = object()


class CollectionWorker:
    clean_collection: Callable[[dict[str, Any]], dict[str, Any]]
    _collection_interval: float

    def __init__(
        self,
        execution: Execution,
        source: FeedAdapter | None,
        clock: Callable[[], float],
        fault: Callable[[str], None],
        source_feed: str,
        rss_enabled: bool,
        rss_transport: httpx.AsyncBaseTransport | None,
        youtube_captions: CaptionsClient | None,
        youtube_history: HistoryClient | None,
        wall_clock: Callable[[], float],
    ) -> None:
        self.execution = execution
        self._youtube_captions = youtube_captions or LocalCaptions()
        self._youtube_history = youtube_history
        self._wall_clock = wall_clock
        self._captions_active: 'CaptionAttempt | None' = None
        self._started = False
        self._source_revision: int | None = None
        self._dependency_feeds: list[str] = []
        self._source, self._clock, self._fault = source, clock, fault
        self._source_feed = source_feed
        self._telegram_http = TelegramHTTP(
            rss_transport,
            clock,
            wall_clock,
            self._telegram_wait,
            self._save_telegram_http_wait,
            lambda: self._live() and not self.jobs._cancelling,
            lambda: self.execution._epoch,
            self._telegram_http_delay,
        )
        self._source_http = SourceHTTP(
            rss_transport,
            wall_clock,
            self._source_wait,
            self._save_source_http_wait,
            lambda: self._live() and not self.jobs._cancelling,
            lambda: self.execution._epoch,
        )
        self._collection = Sources(
            source,
            source_feed,
            rss_enabled,
            rss_transport,
            self._youtube_captions,
            self._youtube_history,
            self._telegram_http,
            self._source_http,
        )
        self._sources = self._collection.sources
        self.jobs = JobControl(self.execution, clock)
        self._telegram_web_feeds: set[str] = set()
        self._last_collection = clock()
        # Recover unfinished file cleanup on startup, then run it hourly.
        self._last_media_cleanup = clock() - 3600

    @property
    def diagnostics(self) -> Journal | None:
        return self.execution.diagnostics

    @diagnostics.setter
    def diagnostics(self, value: Journal | None) -> None:
        self.execution.diagnostics = value

    async def _save_source_http_wait(self, scope: str, server_delay: float | None, generation: int) -> float:
        async with self.execution._actions:
            if not self._live() or self.jobs._cancelling or generation != self.execution._epoch:
                raise asyncio.CancelledError
            current = self.execution.require_store()
            with current.queue.transaction(self._live):
                delay = max(current.subscriptions.retry_settings()['initial_seconds'], server_delay or 0)
                until = max(current.source_waits.source_until(scope), current.wall_clock() + delay)
                current.source_waits.save_source(scope, until)
                return until

    async def _save_telegram_http_wait(self, group: str, server_delay: float | None, generation: int) -> float:
        async with self.execution._actions:
            if not self._live() or self.jobs._cancelling or generation != self.execution._epoch:
                raise SourceDeferred('Запрос Telegram прерван', code='source_unavailable')
            current = self.execution.require_store()
            with current.queue.transaction(self._live):
                state = current.source_waits.telegram_state(group)
                strikes = min(int(state.get('strikes', 0)) + 1, 7)
                settings = current.subscriptions.retry_settings()
                delay = max(
                    float(min(settings['initial_seconds'] * 2 ** (strikes - 1), settings['max_seconds'])),
                    server_delay or 0,
                )
                until = max(float(state.get('until', 0)), current.wall_clock() + delay)
                current.source_waits.save_telegram(group, until, strikes)
                return until

    def _live(self) -> bool:
        return self.execution._live()

    def _sync_sources(self) -> None:
        if not self.execution._store:
            return
        with self.execution._store.db.access_lock:
            revision = self.execution._store.subscriptions.source_revision()
        if revision == self._source_revision:
            return
        current = self.execution._store
        with current.queue.transaction(self._live):
            snapshot = current.collection.configuration()
        self._dependency_feeds = snapshot.dependencies
        settings = [
            setting for setting in snapshot.settings if not (setting.feed == self._source_feed and self._source)
        ]
        updates = self._collection.configure(settings)
        if updates.created:
            with current.queue.transaction(self._live):
                for identity in sorted(updates.created):
                    current.collection_jobs.enqueue_discovery(identity)
        if updates.captions:
            with current.queue.transaction(self._live):
                for identity, want_captions in updates.captions:
                    current.jobs.prepare_youtube(identity, want_captions)
        self._telegram_web_feeds = {
            setting.feed for setting in snapshot.settings if setting.telegram and setting.feed in self._sources
        }
        self._source_revision = snapshot.revision

    @property
    def stopped(self) -> bool:
        return self.execution._stop_requested.is_set()

    def _telegram_wait(self, group: str) -> dict[str, Any]:
        current = self.execution.require_store()
        with current.db.access_lock:
            return current.source_waits.telegram_state(group)

    def _source_wait(self, scope: str) -> float:
        current = self.execution.require_store()
        with current.db.access_lock:
            return current.source_waits.source_until(scope)

    def _telegram_http_delay(self) -> float:
        current = self.execution.require_store()
        with current.db.access_lock:
            return float(current.subscriptions.telegram_http_settings()['value'])

    def _finish_collection(self, job: Job, error: BaseException | None = None) -> None:
        current = self.execution.require_store()
        attempt = self.jobs._collection_active.get(job.id)
        if not attempt or attempt.job.generation != job.generation:
            return
        capture = attempt.capture
        details = capture.error or (exception_details(error) if error else None)
        if isinstance(error, SourceError) and error.remote_type:
            details = dict(
                error_type=error.remote_type,
                message=error.remote_message,
                traceback=error.remote_traceback,
                origin='worker',
            )
        observation = self.clean_collection(
            dict(error=details, requests=capture.requests, request_count=capture.request_count)
        )
        elapsed = max(0.0, self._clock() - attempt.started)
        current.collection_status.finish(job, attempt.feed, deepcopy(attempt.saved), elapsed, observation)

        def committed() -> None:
            if self.jobs._collection_active.get(job.id) is attempt:
                del self.jobs._collection_active[job.id]
            if self.jobs.metrics:
                self.jobs.metrics.attempt(job.kind, 'error' if error else 'returned', elapsed)
                event(
                    'job_finished',
                    job_id=job.id,
                    kind=job.kind,
                    level='error' if error else 'info',
                    error=error,
                    elapsed=elapsed,
                )

        current.db.after_commit(committed)

    def _defer_collection_attempt(self, job: Job) -> None:
        current = self.execution.require_store()
        changed = transitions.defer_attempt(current.db, job.id, job.generation)
        if changed.rowcount:
            attempt = self.jobs._collection_active.get(job.id)
            if attempt and attempt.job.generation == job.generation:
                current.collection_status.interrupt(
                    job, attempt.feed, deepcopy(attempt.saved), max(0.0, self._clock() - attempt.started)
                )

    def _defer_paused_fetch(self, job: Job) -> bool:
        current = self.execution.require_store()

        lock_graph(current.db)
        if current.db.execute(
            """SELECT 1 FROM history_members m JOIN initial_history h ON h.feed=m.feed
               WHERE m.item=%s AND (h.paused=1 OR h.scan_complete=0) FOR UPDATE OF m,h""",
            (job.item,),
        ).fetchone():
            self._defer_collection_attempt(job)
            return True
        return False

    def _admit_discovery_result(self, job: Job, feed: str, revision: object) -> bool:
        current = self.execution.require_store()

        lock_graph(current.db)
        if revision is _HISTORY_UNCAPTURED or current.subscriptions.history.discovery_token(feed) == revision:
            return True
        # A re-add may still accept ordinary publications from a running
        # discovery. DiscoveryRepository keeps its page out of the new run.
        if current.db.execute(
            """SELECT 1 FROM jobs j JOIN initial_history h ON h.feed=%s
               WHERE j.id=%s AND j.payload->>'restore_discover'='true' AND h.restore_unread""",
            (feed, job.id),
        ).fetchone():
            return True
        self._source_revision = None
        self._defer_collection_attempt(job)
        return False

    async def _execute(self, job: Job) -> None:
        capture = Capture()
        with capture.scope():
            await self._execute_observed(job, capture)

    async def _execute_observed(self, job: Job, capture: Capture) -> None:
        if job.kind == 'download_media':
            await self._execute_media(job, capture)
            return
        if job.kind == 'rebuild':
            await self._execute_rebuild(job)
            return
        diagnostic_materials.set((job.item,) if job.kind == 'fetch' else ())
        capture_scope.set(secrets.token_hex(16))
        current: Store | None = None
        feed = ''
        collection_error: BaseException | None = None
        discovery_token: object = _HISTORY_UNCAPTURED
        try:
            async with self.execution._actions:
                current = self.execution._store
                if not current or not current.queue.valid(job) or not self._live():
                    return
                with current.db.access_lock:
                    feed = job.item if job.kind == 'discover' else current.media.item_feed(job.item)
                    if job.kind in ('discover', 'fetch'):
                        with current.queue.transaction(self._live):
                            if job.kind == 'fetch' and self._defer_paused_fetch(job):
                                return
                            saved = current.collection_status.start(job, feed)
                        self.jobs._collection_active[job.id] = _CollectionAttempt(
                            job, feed, self._clock(), capture, saved
                        )
                        if self.jobs.metrics:
                            event('job_started', job_id=job.id, kind=job.kind)
                    diagnostic_source.set('Сбор · ' + feed + ' · ' + job.kind)
                    linked = job.kind == 'fetch' and publication_links.feedless(current.db, job.item)
                    source = self._sources.get(feed)
                    if job.kind == 'discover':
                        with current.queue.transaction(self._live):
                            lock_graph(current.db)
                            discovery_token = current.subscriptions.history.discovery_token(feed)
                            if source is not None and source.kind != 'injected':
                                configured = source.settings.initial_history
                                source_token = (
                                    {k: v for k, v in configured.items() if k != 'count'} if configured else None
                                )
                                if source_token != discovery_token:
                                    self._source_revision = None
                                    self._defer_collection_attempt(job)
                                    return
                    publication = current.collection.reference(job.item) if job.kind == 'fetch' else None
                    revision = current.collection.revision(job.item) if job.kind == 'fetch' else ''
                    namespace = 'telegram-web' if feed in self._telegram_web_feeds else ''
                    cursor = current.subscriptions.cursor(feed) if job.kind == 'discover' else None
                    access = None if linked else self._collection.telegram_access(feed)
            if not source and not linked:
                return
            if access is not None:
                with current.db.access_lock:
                    saved_binding = current.subscriptions.telegram.binding(feed)
                if not saved_binding or saved_binding['kind'] != 'web':
                    raise SourceError('Недоступная привязка Telegram', code='identity-unconfirmed')

            if job.kind == 'discover':
                assert source is not None

                if isinstance(source, FeedRuntime) and isinstance(source.adapter, RSSAdapter):
                    outcome = await discover_rss(
                        source.adapter, source.settings.url, source.settings.initial_history or {}, cursor
                    )
                elif isinstance(source, FeedRuntime) and isinstance(source.adapter, TelegramWebAdapter):
                    assert source.settings.telegram and source.settings.telegram.username
                    outcome = await discover_telegram(
                        source.adapter, source.settings.telegram.username, source.settings.initial_history or {}, cursor
                    )
                elif isinstance(source, FeedRuntime) and isinstance(source.adapter, YouTubeAdapter):
                    outcome = await discover_youtube(
                        source.adapter, source.settings.url, source.settings.initial_history or {}, cursor
                    )
                elif source.kind == 'injected':
                    reference = ExternalReference(
                        ExternalKey(Platform.other_web, source.settings.url), source.settings.url
                    )
                    page = await source.adapter.discover(reference, cursor or '', 50)
                    outcome = DiscoveryResult(
                        page.publications, page.next_cursor, continuation=0 if page.has_more else None
                    )
                else:
                    raise ValueError('Feed adapter unavailable')
                async with self.execution._actions:
                    if self.execution._store is current and self._live() and current.queue.valid(job):
                        collection_error = outcome.retry_error
                        with current.queue.transaction(self._live):
                            if not self._live() or not current.queue.valid(job):
                                return
                            if not self._admit_discovery_result(job, feed, discovery_token):
                                return
                            if outcome.observation.identity:
                                current.subscriptions.telegram.refresh(feed, outcome.observation.identity.as_info())
                            current.queue.begin_collection(job)
                            publications = list(outcome.publications)
                            for discovered in publications:
                                ref = (
                                    discovered.metadata.reference
                                    if isinstance(discovered, PublicationContent)
                                    else discovered.adapter_reference
                                )
                                if ref is None or not ref.key.external_id:
                                    raise ValueError('Adapter did not return a publication external key')
                            effects = current.discovery.accept(
                                publications,
                                outcome.cursor,
                                feed,
                                namespace,
                                description=outcome.observation.description,
                                successful=outcome.retry_error is None,
                            )
                            current.jobs.apply_collection(effects, job=job)
                            current.fault('collection_after_result')
                            current.jobs.finish(job)
                            if current.queue.consume_restored_discovery(job):
                                current.collection_jobs.enqueue_discovery(feed)
                            current.fault('collection_after_finish')
                            self._finish_collection(job, collection_error)
                            if outcome.continuation is not None:
                                delay = outcome.continuation
                                current.collection_jobs.enqueue_discovery(feed, self._clock() + delay if delay else 0)
                                current.fault('collection_after_continuation')
                            current.subscriptions.feed_status(
                                feed, error=None, gap=outcome.observation.gap, changes=outcome.observation.changes
                            )
            elif publication:
                adapter = self._collection.article_adapter() if linked else self._collection.publication_adapter(feed)
                if adapter is None:
                    raise SourceError('Адаптер публикации недоступен', retryable=False)
                try:
                    value = await adapter.fetch(publication)
                except AdapterException as error:
                    raise source_error(error) from error
                observation = SourceObservation(changes=self._collection.description(feed))
                collection_error = None
                async with self.execution._actions:
                    if self.execution._store is current and self._live() and current.queue.valid(job):
                        with current.queue.transaction(self._live):
                            if not self._live() or not current.queue.valid(job):
                                return
                            if self._defer_paused_fetch(job):
                                return
                            if not current.collection.current(job.item, revision):
                                current.jobs.cancel(job)
                                return
                            if observation.identity:
                                current.subscriptions.telegram.refresh(feed, observation.identity.as_info())
                            current.queue.begin_collection(job)
                            collection_error, effects = current.collected_publication.accept_content(job.item, value)
                            current.jobs.apply_collection(effects, job=job)
                            current.fault('collection_after_result')
                            if collection_error:
                                current.jobs.retry(
                                    job,
                                    self._clock(),
                                    collection_error.label,
                                    issue=collection_error.adapter_issue
                                    or AdapterIssue(
                                        collection_error.code or 'fetch-failed',
                                        collection_error.label,
                                        AdapterErrorKind.temporary
                                        if collection_error.retryable
                                        else AdapterErrorKind.permanent,
                                    ),
                                )
                            else:
                                current.jobs.finish(job)
                            current.fault('collection_after_finish')
                            self._finish_collection(job, collection_error)
                            current.subscriptions.feed_status(
                                feed, error=None, gap=observation.gap, changes=observation.changes
                            )
        except CaptionsDeferred:
            async with self.execution._actions:
                if current and self.execution._store is current and not self.stopped:
                    with current.queue.transaction(lambda: not self.stopped):
                        self._finish_collection(job)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            collection_error = error
            record_caught('runtime._execute')
            async with self.execution._actions:
                if current and self.execution._store is current and self._live() and current.queue.valid(job):
                    with current.db.access_lock:
                        if job.kind == 'fetch' and not current.collection.current(job.item, revision):
                            with current.queue.transaction(self._live):
                                current.jobs.cancel(job)
                            return
                    if isinstance(error, SourceSkipped) and job.kind == 'fetch':
                        collection_error = None
                        with current.queue.transaction(self._live):
                            if self._defer_paused_fetch(job):
                                return
                            current.mutations.viewed(job.item)
                            self._finish_collection(job)
                        return
                    if isinstance(error, SourceUnavailable) and job.kind == 'fetch':
                        collection_error = None
                        with current.queue.transaction(self._live):
                            if self._defer_paused_fetch(job):
                                return
                            current.jobs.retry(
                                job,
                                self._clock(),
                                error.label,
                                terminal=True,
                                issue=error.adapter_issue
                                or AdapterIssue('source-unavailable', error.label, AdapterErrorKind.unavailable),
                            )
                            current.processing.notify_parents(job.item)
                            self._finish_collection(job)
                        return
                    label = (
                        error.label
                        if isinstance(error, SourceError)
                        else str(error)
                        if isinstance(
                            error, (TelegramConflict, PublicationOwnershipConflict, PublicationIdentityConflict)
                        )
                        else 'Ошибка сбора'
                    )
                    if isinstance(error, SourceError):
                        code = error.code or 'source-unavailable'
                    elif isinstance(error, TelegramConflict):
                        code = error.code
                    elif isinstance(error, PublicationOwnershipConflict):
                        code = 'publication-ownership-conflict'
                    elif isinstance(error, PublicationIdentityConflict):
                        code = 'publication-identity-conflict'
                    elif job.kind == 'fetch' and isinstance(error, FileNotFoundError):
                        code = 'material-read-failed'
                    elif job.kind == 'fetch' and isinstance(error, OSError):
                        code = 'material-save-failed'
                    else:
                        code = job.kind + ':' + type(error).__name__
                    label = self.execution.diagnostics.clean(label) if self.execution.diagnostics else label
                    with current.queue.transaction(self._live):
                        if job.kind == 'fetch' and self._defer_paused_fetch(job):
                            return
                        if job.kind == 'discover' and not self._admit_discovery_result(job, feed, discovery_token):
                            return
                        current.jobs.retry(
                            job,
                            self._clock(),
                            label,
                            error.delay if isinstance(error, SourceError) else 1,
                            code=code,
                            terminal=isinstance(error, SourceError)
                            and not error.retryable
                            or job.kind in ('discover', 'fetch')
                            and (isinstance(error, ValueError) or isinstance(error, INTEGRITY_ERRORS)),
                            issue=error.adapter_issue if isinstance(error, SourceError) else None,
                        )
                        if job.kind == 'fetch':
                            current.processing.notify_parents(job.item)
                        if job.kind == 'discover':
                            current.subscriptions.history.discovery_state(
                                feed,
                                dict(
                                    history_waiting=True,
                                    history_error=label,
                                    history_retry_at=current.queue.retry_at(job),
                                ),
                            )
                        if isinstance(error, SourceError):
                            current.subscriptions.feed_status(feed, error=label, gap=None)
                        self._finish_collection(job, error)

        finally:
            attempt = self.jobs._collection_active.get(job.id)
            if attempt and attempt.job.generation == job.generation:
                del self.jobs._collection_active[job.id]

    async def _execute_rebuild(self, job: Job) -> None:
        import os
        import shutil
        from pathlib import Path
        from uuid import uuid4

        current = None
        staging: Path | None = None
        created: list[Path] = []
        active: set[Path] = set()
        committed = [False]
        try:
            async with self.execution._actions:
                current = self.execution._store
                if not current or not self._live() or not current.queue.valid(job):
                    return
                with current.db.access_lock:
                    feed = current.media.item_feed(job.item)
                    reference = current.collection.reference(job.item)
                    revision = current.collection.revision(job.item)
                    adapter = self._collection.publication_adapter(feed)
                    if reference is None or adapter is None:
                        raise ValueError('Rebuild adapter unavailable')
                    staging = (
                        current.root / 'staging' / job.item / ('rebuild-' + str(job.id) + '-' + str(job.generation))
                    )
                    active = current.media.active_paths
                    active.add(staging)

            def admitted() -> bool:
                return bool(current and self.execution._store is current and self._live() and current.queue.valid(job))

            async def reuse_saved(child: ExternalReference) -> bool:
                async with self.execution._actions:
                    if not admitted():
                        return False
                    with current.db.access_lock:
                        return current.collection.saved_reference(child)

            staged = await collect(
                adapter, self._collection.article_adapter(), reference, staging, admitted, active, reuse_saved
            )
            if staged[0].value.metadata.reference.key != reference.key:
                raise ValueError('Rebuild returned another publication identity')
            async with self.execution._actions:
                if not admitted():
                    return
                with current.db.access_lock:
                    snapshots = []
                    for index, value in enumerate(staged):
                        ref = value.value.metadata.reference
                        row = current.db.execute(
                            'SELECT id FROM publications WHERE platform=%s AND external_id=%s',
                            (ref.key.platform.value, ref.key.external_id),
                        ).fetchone()
                        identity = job.item if index == 0 else row['id'] if row else str(uuid4())
                        if row and row['id'] != identity:
                            raise ValueError('Rebuild identity changed')
                        old = current.media.publication_rows(identity) if row else []
                        snapshots.append((identity, old, current.collection.revision(identity) if row else None))
            replacements = []
            for value, (identity, old, _) in zip(staged, snapshots, strict=True):
                previous = {row['resource_key']: row for row in old}
                prepared = []
                for staged_file in value.files:
                    media = staged_file.media
                    existing = previous.get(media.key)
                    if existing and media.source_url is None and existing['source_locator'] == media.locator:
                        media = replace(media, source_url=existing['source_url'])
                    old_path = existing_file(current.root, existing['storage_key']) if existing else None
                    same = bool(
                        staged_file.path
                        and existing
                        and existing['status'] == 'ready'
                        and old_path
                        and files.file_digest(staged_file.path) == files.file_digest(old_path)
                    )
                    media_id = existing['id'] if same and existing else str(uuid4())
                    path = old_path if same else None
                    size = staged_file.path.stat().st_size if staged_file.path else None
                    if staged_file.path and not same:
                        directory = current.root / 'media' / identity
                        directory.mkdir(parents=True, exist_ok=True)
                        path = directory / media_id
                        active.add(path)
                        with staged_file.path.open('rb') as stream:
                            os.fsync(stream.fileno())
                        os.link(staged_file.path, path)
                        created.append(path)
                        files.fsync_directory(directory)
                    prepared.append(
                        PreparedFile(
                            media.key,
                            media_id,
                            str(path.relative_to(current.root)) if path else None,
                            media,
                            size,
                            staged_file.issue,
                        )
                    )
                replacements.append(PreparedReplacement(identity, value.value, tuple(prepared)))
            async with self.execution._actions:
                if not admitted():
                    return
                with current.db.access_lock:
                    if current.collection.revision(job.item) != revision:
                        raise AdapterException(
                            AdapterIssue(
                                'rebuild-stale', 'Публикация изменилась во время пересборки', AdapterErrorKind.temporary
                            )
                        )
                    for replacement, (_, _, old_revision) in zip(replacements[1:], snapshots[1:], strict=True):
                        if (
                            old_revision is not None
                            and current.collection.revision(replacement.identity) != old_revision
                        ):
                            raise AdapterException(
                                AdapterIssue(
                                    'rebuild-stale',
                                    'Связанная публикация изменилась во время пересборки',
                                    AdapterErrorKind.temporary,
                                )
                            )
                repository = RebuildRepository(
                    inputs=current.inputs,
                    db=current.db,
                    publications=current.publications,
                    capture=current.queue,
                    clock=current.wall_clock,
                    fault=current.fault,
                )
                with current.queue.transaction(self._live):
                    if not admitted():
                        return
                    current.db.after_commit(lambda: committed.__setitem__(0, True))
                    current.queue.begin_collection(job)
                    effects = repository.accept(job.item, tuple(replacements))
                    current.jobs.apply_collection(effects, job=job)
                    current.jobs.finish(job)
                    for replacement in replacements:
                        current.db.after_commit(partial(current.publications.preparation.prune, replacement.identity))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            record_caught('runtime._execute_rebuild')
            async with self.execution._actions:
                if current and self.execution._store is current and self._live() and current.queue.valid(job):
                    if isinstance(error, AdapterException):
                        issue = error.issue
                    elif isinstance(error, SourceDeferred):
                        issue = error.adapter_issue or AdapterIssue(
                            error.code or 'source-wait',
                            error.label,
                            AdapterErrorKind.source_wait,
                            scope=getattr(error, 'scope', 'source:' + feed),
                            retry_at=datetime.fromtimestamp(current.wall_clock() + max(0, error.delay), timezone.utc),
                        )
                    elif isinstance(error, SourceError):
                        if error.adapter_issue:
                            issue = error.adapter_issue
                        elif error.retryable and error.delay > 0:
                            issue = AdapterIssue(
                                error.code or 'source-unavailable',
                                error.label,
                                AdapterErrorKind.source_wait,
                                scope='source:' + feed,
                                retry_at=datetime.fromtimestamp(current.wall_clock() + error.delay, timezone.utc),
                            )
                        else:
                            issue = AdapterIssue(
                                error.code or 'source-unavailable',
                                error.label,
                                AdapterErrorKind.temporary if error.retryable else AdapterErrorKind.permanent,
                            )
                    else:
                        issue = AdapterIssue(
                            'rebuild-failed',
                            str(error) or 'Ошибка пересборки',
                            AdapterErrorKind.permanent if isinstance(error, ValueError) else AdapterErrorKind.temporary,
                        )
                    with current.queue.transaction(self._live):
                        current.jobs.retry(job, self._clock(), issue.message, issue=issue)
        finally:
            if staging is not None:
                active.discard(staging)
                for path in list(active):
                    if staging in path.parents:
                        active.discard(path)
                shutil.rmtree(staging, ignore_errors=True)
            for path in created:
                active.discard(path)
                if not committed[0]:
                    path.unlink(missing_ok=True)

    def _reject_media_input(self, job: Job, download: MediaDownload) -> bool:
        current = self.execution.require_store()
        with current.db.access_lock:
            if current.media.current(job.item, download):
                return False
        with current.queue.transaction(self._live):
            if current.queue.valid(job):
                if current.media.owner(job.item) is None:
                    current.jobs.cancel(job)
                else:
                    current.queue.replace_media_input(job)
        return True

    def _media_failure(self, job: Job, issue: AdapterIssue, error: BaseException | None = None) -> None:
        current = self.execution.require_store()
        with current.queue.transaction(self._live):
            if not self._live() or not current.queue.valid(job):
                return
            replacement = current.acceptance.failed(job.item, issue)
            if issue.kind == AdapterErrorKind.notice:
                if current.queue.valid(job):
                    if issue.code == 'subtitles-unavailable':
                        current.jobs.finish(job, reason_code='subtitles_absent', reason_message=issue.message)
                        if replacement and replacement[1] != job.item:
                            current.collection_jobs.retarget_completed_media(job, replacement[1], replacement[0])
                        if replacement:
                            current.processing.reconcile_accepted_item(replacement[0])
                    else:
                        current.jobs.finish(job)
            else:
                current.collection_jobs.fail_media(job, issue)
                if issue.kind == AdapterErrorKind.media_changed:
                    owner = current.media.owner(job.item)
                    if owner:
                        current.queue.enqueue_fetch(owner)
            self._finish_collection(job, error)

    async def _execute_media(self, job: Job, capture: Capture) -> None:
        async with self.execution._actions:
            current = self.execution._store
            if not current or not self._live() or not current.queue.valid(job):
                return
            media = current.media
            with current.db.access_lock:
                owner = media.owner(job.item)
                if owner is None:
                    with current.queue.transaction(self._live):
                        current.jobs.finish(job)
                    return
                feed = current.media.item_feed(owner)
                download = media.begin(job.item, str(job.id) + '-' + str(job.generation), current.queue.manual(job))
                if download is None:
                    with current.queue.transaction(self._live):
                        current.jobs.finish(job)
                    return
                diagnostic_materials.set((owner,))
                diagnostic_source.set('Сбор · ' + feed + ' · download_media')
                capture_scope.set(secrets.token_hex(16))
                with current.queue.transaction(self._live):
                    saved = current.collection_status.start(job, feed)
                self.jobs._collection_active[job.id] = _CollectionAttempt(job, feed, self._clock(), capture, saved)
                if self.jobs.metrics:
                    event('job_started', job_id=job.id, kind=job.kind)
                caption_attempt = (
                    CaptionAttempt(self, current.queue, job) if download.media.key == 'youtube:subtitles' else None
                )
                adapter = (
                    self._collection.article_adapter()
                    if publication_links.feedless(current.db, download.publication_id)
                    else self._collection.publication_adapter(feed, captions=caption_attempt)
                )
        try:
            if adapter is None:
                raise ValueError('Publication adapter unavailable')
            with MediaOutput(
                download.temporary,
                lambda: self.execution._store is current and self._live() and current.queue.valid(job),
            ) as output:
                actual = await adapter.download_media(download.publication, download.media, output)
            async with self.execution._actions:
                if self.execution._store is current and self._live() and current.queue.valid(job):
                    if self._reject_media_input(job, download):
                        return
                    staged = media.stage(job.item, download, actual)
                    with current.queue.transaction(self._live):
                        if not self._live() or not current.queue.valid(job):
                            return
                        if not media.current(job.item, download):
                            current.queue.replace_media_input(job)
                            return
                        current.acceptance.accept(job.item, download, actual, staged)
                        current.jobs.finish(job)
                        if staged[0] != job.item:
                            current.collection_jobs.retarget_completed_media(job, staged[0], download.publication_id)
                        if download.media.key == 'youtube:subtitles':
                            current.processing.reconcile_accepted_item(download.publication_id)
                        if caption_attempt and caption_attempt.attempted:
                            current.youtube.completed()
                        self._finish_collection(job)
                    current.fault('after_media_commit')
        except CaptionsDeferred:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as error:
            async with self.execution._actions:
                if self.execution._store is current and self._live() and current.queue.valid(job):
                    if self._reject_media_input(job, download):
                        return
                    issue = (
                        error.issue
                        if isinstance(error, AdapterException)
                        else AdapterIssue(
                            'media-download',
                            'Не удалось сохранить вложение'
                            if isinstance(error, OSError)
                            else str(error)
                            if isinstance(error, (ActionError, TelegramConflict))
                            else 'Нарушен контракт медиа',
                            AdapterErrorKind.temporary
                            if isinstance(error, (OSError, ActionError, TelegramConflict))
                            else AdapterErrorKind.permanent,
                        )
                    )
                    source_error = error.__cause__ if isinstance(error.__cause__, SourceError) else None
                    if caption_attempt and caption_attempt.blocked:
                        with current.db.access_lock:
                            issue = AdapterIssue(
                                issue.code,
                                issue.message,
                                AdapterErrorKind.source_wait,
                                download.publication,
                                download.media.key,
                                'youtube:captions',
                                caption_retry_datetime(current.youtube.ready_at()),
                            )
                    if issue.kind != AdapterErrorKind.notice:
                        record_caught('runtime._execute_media')
                    self._media_failure(
                        job, issue, None if issue.kind == AdapterErrorKind.notice else source_error or error
                    )
        finally:
            if caption_attempt is not None:
                caption_attempt.release()
            media.release(download)
            attempt = self.jobs._collection_active.get(job.id)
            if attempt and attempt.job.generation == job.generation:
                del self.jobs._collection_active[job.id]

    def initialize(self) -> None:
        if self.execution._store is not None and not self._started:
            with self.execution._store.db.access_lock:
                self._collection_interval = self.execution._store.collection.startup(
                    self._source is not None, self._source_feed
                )
            if self._source:
                with self.execution._store.queue.transaction(lambda: not self.stopped):
                    self.execution._store.collection_jobs.enqueue_discovery(self._source_feed)
            self._started = True

    async def run(self) -> None:
        while not self.execution.stopped:
            try:
                await self.tick()
            except Exception:
                record_caught('Крон сбора')
            await asyncio.sleep(0.02)

    async def tick(self) -> None:
        async with self.execution._actions:
            if not self._live() or self.execution._store is None:
                return
            self.initialize()
            now = self._clock()
            if now - self._last_media_cleanup >= 3600:
                self.execution._store.media.cleanup()
                for retired, key in self.execution._store.collection_jobs.retired_media_jobs():
                    if (
                        retired.id not in self.jobs._collection_active
                        and self.execution._store.media.retired_file_cleaned(key)
                    ):
                        with self.execution._store.queue.transaction(self._live):
                            self.execution._store.collection_jobs.finish_retired_media_cleanup(retired, key)
                self._last_media_cleanup = now
            self._sync_sources()
            if now - self._last_collection >= self._collection_interval:
                with self.execution._store.queue.transaction(self._live):
                    for feed in self._sources:
                        self.execution._store.collection_jobs.enqueue_discovery(feed)
                self._last_collection = now
            caption_feeds = self._collection.caption_feeds()
            for lane in ('common', 'media', 'captions'):
                if lane == 'captions' and not caption_feeds:
                    continue
                media_lane = lane in ('media', 'captions')
                task = self.jobs._lanes.get(lane)
                if (
                    task
                    and not task.done()
                    and lane in self.jobs._lane_jobs
                    and not self.execution._store.queue.valid(self.jobs._lane_jobs[lane])
                ):
                    task.cancel()
                    self.jobs._detach_task(task)
                    del self.jobs._lanes[lane]
                    self.jobs._lane_jobs.pop(lane, None)
                    task = None
                if task and task.done():
                    if not task.cancelled():
                        await task
                    del self.jobs._lanes[lane]
                    self.jobs._lane_jobs.pop(lane, None)
                if lane in self.jobs._lanes:
                    continue
                feeds = (
                    [feed for feed in self._sources if self._collection.publication_adapter(feed) is not None]
                    if media_lane
                    else list(self._sources)
                )
                if lane == 'captions':
                    feeds = caption_feeds
                dependencies = self._dependency_feeds if lane in ('common', 'media') else []
                if not feeds and not dependencies:
                    continue
                options: dict[str, Any] = dict(
                    feeds=feeds,
                    media_only=media_lane,
                    captions_only=lane == 'captions',
                    dependency_feeds=dependencies,
                )
                with self.execution._store.db.access_lock:
                    if not self.execution._store.jobs.has_due_job(now, **options):
                        continue
                    with self.execution._store.queue.transaction(self._live):
                        job = self.execution._store.jobs.next_job(now, **options)
                    if job:
                        self.jobs._lane_jobs[lane] = job
                        self.jobs._lane_feeds[lane] = (
                            job.item if job.kind == 'discover' else self.execution._store.media.item_feed(job.item)
                        )
                        self.jobs._lanes[lane] = asyncio.create_task(self._execute(job))


def caption_retry_datetime(value: float) -> datetime | None:
    """Unrepresentable admission deadlines remain explicitly unknown."""
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


class CaptionAttempt:
    """One collection-owned caption call; waiting releases the collection slot."""

    def __init__(self, worker: CollectionWorker, queue: JobRepository, job: Job) -> None:
        self.worker, self.queue, self.job = worker, queue, job
        with queue.db.access_lock:
            publication = (
                worker.execution.retained_store().media.owner(job.item) if job.kind == 'download_media' else job.item
            )
        assert publication is not None
        self.publication = publication
        self.attempted = False
        self.blocked = False
        self.network_finished = False

    def current(self) -> bool:
        return (
            self.worker.execution._store is not None
            and self.worker.execution._store.queue is self.queue
            and self.worker._live()
            and self.queue.valid(self.job)
        )

    async def fetch(self, video: str) -> str | None:
        worker, queue, job = self.worker, self.queue, self.job
        async with worker.execution._actions:
            if not self.current():
                raise asyncio.CancelledError
            with queue.db.access_lock:
                delay = worker.execution.require_store().youtube.ready_at() - worker._wall_clock()
                active = worker._captions_active
                if active is not None and active.network_finished and not active.current():
                    worker._captions_active = None
                if delay > 0 or worker._captions_active:
                    with queue.transaction(worker._live):
                        queue.defer_captions(
                            job, worker._clock(), max(delay, 0.1), 'Ожидание допуска получения субтитров'
                        )
                    raise CaptionsDeferred
                config = worker.execution.require_store().youtube.config()
            client = (
                LocalCaptions(proxy_url(config))
                if isinstance(worker._youtube_captions, LocalCaptions)
                else worker._youtube_captions
            )
            with queue.transaction(worker._live):
                worker.execution.require_store().youtube.start(worker._wall_clock())
            self.attempted = True
            worker._captions_active = self
        try:
            try:
                text = await client.fetch(video)
            finally:
                self.network_finished = True
        except CaptionsBlocked as error:
            async with worker.execution._actions:
                if not self.current():
                    raise asyncio.CancelledError
                with queue.transaction(worker._live):
                    worker.execution.require_store().youtube.blocked(worker._wall_clock(), error.retry_after)
                self.blocked = True
            raise
        async with worker.execution._actions:
            if not self.current():
                raise asyncio.CancelledError
        return text

    def release(self) -> None:
        if self.worker._captions_active is self:
            self.worker._captions_active = None
