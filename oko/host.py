"""Technical composition and process lifetime; no pipeline selection or acceptance."""

import asyncio
import errno
from collections.abc import Callable
from pathlib import Path
from oko.storage.database import DATABASE_ERRORS
import time

import httpx
import psycopg

from oko.collection.adapters import FeedAdapter
from oko.processing.codex import CodexClient, LocalCodex
from oko.storage.store import Store
from oko.storage.transaction import transaction
from oko.collection.contracts import CaptionsClient
from oko.collection.youtube.history import HistoryClient
from oko.diagnostics import Journal, active_journal, record_caught

from oko.execution import Execution, ActionError

from oko.workers.collection import CollectionWorker
from oko.workers.processing import FilterWorker, SummaryWorker

# Long enough to show the reason and to bound a restart loop during a real outage.
STORAGE_RESTART_SECONDS = 30.0
STORAGE_UNAVAILABLE = 'Хранилище недоступно или повреждено. Состояние сохранено; сбор остановлен.'


def transient_storage_failure(error: BaseException) -> bool:
    """Failures that can pass by themselves; damage and schema mismatches need a person."""
    if isinstance(error, psycopg.OperationalError):
        # Lost connection has no SQLSTATE; then connection, resources (full disk) and
        # operator intervention (shutdown). System I/O errors stay for a person.
        return error.sqlstate is None or error.sqlstate[:2] in ('08', '53', '57')
    return isinstance(error, OSError) and error.errno == errno.ENOSPC


class Host:
    clear_feed_checks: Callable[[], None]

    async def _cancel_work(self) -> None:
        """Cleanup must remain possible after a failed rollback closes SQL."""
        try:
            await self.jobs.cancel()
        except DATABASE_ERRORS as error:
            record_caught('Отмена работы после отказа хранилища')
            if self.execution._error is None:
                self._refuse_storage(error)
            # Stop intent/error and the cancellation epoch reject late results.
            # An unusable SQL connection cannot participate in that cleanup.
            await self.jobs.cancel(invalidate=False)

    def __init__(
        self,
        root: Path,
        source: FeedAdapter | None,
        clock: Callable[[], float],
        fault: Callable[[str], None],
        shutdown: Callable[[], None],
        source_feed: str,
        rss_enabled: bool,
        rss_transport: httpx.AsyncBaseTransport | None,
        ai_transport: httpx.AsyncBaseTransport | None = None,
        codex_client: CodexClient | None = None,
        youtube_captions: CaptionsClient | None = None,
        youtube_history: HistoryClient | None = None,
        wall_clock: Callable[[], float] = time.time,
        database_url: str | None = None,
        supervised: bool = False,
    ) -> None:
        self._database_url = database_url
        # Something outside restarts this process after it exits.
        self._supervised = supervised
        self._restart_at: float | None = None
        self.execution = Execution()
        self.codex = codex_client or LocalCodex()
        self.collection = CollectionWorker(
            self.execution,
            source,
            clock,
            fault,
            source_feed,
            rss_enabled,
            rss_transport,
            youtube_captions,
            youtube_history,
            wall_clock,
        )
        self.jobs = self.collection.jobs
        self.filters = FilterWorker(self.execution, self.jobs, clock, self.codex, ai_transport)
        self.summaries = SummaryWorker(self.execution, self.jobs, clock, self.codex, ai_transport)
        self._root, self._source, self._source_feed = root, source, source_feed
        self._fault, self._clock, self._wall_clock = fault, clock, wall_clock
        self._shutdown = shutdown
        self._reader_advanced = float('-inf')
        self._closed = False

    def _refuse_storage(self, error: BaseException, message: str = STORAGE_UNAVAILABLE) -> None:
        """Refuse work; a supervised process also schedules one clean restart."""
        self.execution._error = message
        if self._supervised and transient_storage_failure(error):
            self._restart_at = time.monotonic() + STORAGE_RESTART_SECONDS

    @property
    def diagnostics(self) -> Journal | None:
        return self.execution.diagnostics

    @diagnostics.setter
    def diagnostics(self, value: Journal | None) -> None:
        self.execution.diagnostics = value

    @property
    def stopped(self) -> bool:
        return self.execution._stop_requested.is_set()

    def require_store(self) -> Store:
        """Existing read interface; callers do not own its lifetime."""
        if self.stopped:
            raise ActionError('conflict', 'Око остановлено')
        if self.execution._error or self.execution._store is None:
            raise ActionError('unavailable', self.execution._error or 'Хранилище не готово')
        return self.execution._store

    async def stop(self) -> None:
        # Stop intent closes admission immediately, even with queued actions.
        # The owned cleanup and storage close still run in serial order.
        self.execution._stop_requested.set()
        async with self.execution._actions:
            if not self._closed:
                await self._cancel_work()

    def require_work(self) -> None:
        self.require_store()
        if not self.execution.enabled:
            raise ActionError('conflict', 'Око выключено; сначала включите Око', expected=True, code='runtime_disabled')

    async def set_power(self, enabled: bool) -> None:
        async with self.execution._actions:
            current = self.require_store()
            with transaction(current.db):
                current.set_work_enabled(enabled)
            self.execution.enabled = enabled
            if not enabled:
                self.clear_feed_checks()
                await self._cancel_work()

    async def run(self) -> None:
        journal_context = active_journal.set(self.execution.diagnostics)
        try:
            self.execution._store = Store(
                self._root,
                self._fault,
                wall_clock=self._wall_clock,
                clock=self._clock,
                database_url=self._database_url,
                defer_recovery=True,
            )
            self.execution.enabled = self.execution._store.work_enabled()
            self.collection.initialize()
            viewed = {
                row['id'] for row in self.execution._store.db.execute("SELECT item AS id FROM jobs WHERE kind='delete'")
            }
            if viewed and self.execution.diagnostics:
                self.execution.diagnostics.forget_materials(viewed)
        except (*DATABASE_ERRORS, OSError, ValueError) as error:
            record_caught('runtime.run')
            self._refuse_storage(error, str(error) if str(error).startswith('Telegram:') else STORAGE_UNAVAILABLE)
        crons: list[asyncio.Task[None]] = []
        recovering = self.execution._store is not None and self.execution._error is None
        initial_recovery = recovering
        next_recovery_check = 0.0
        try:
            while not self.stopped and (self._restart_at is None or time.monotonic() < self._restart_at):
                async with self.execution._actions:
                    if (
                        self.execution._store is not None
                        and self.execution._error is None
                        and not self.stopped
                        and (recovering or time.monotonic() >= next_recovery_check)
                    ):
                        try:
                            assert self.execution._store is not None
                            if recovering or self.execution._store.processing.pending():
                                with transaction(self.execution._store.db):
                                    recovering = self.execution._store.recover_step()
                            next_recovery_check = time.monotonic() + 0.25
                            if initial_recovery and not recovering:
                                crons = [
                                    asyncio.create_task(worker.run())
                                    for worker in (self.collection, self.filters, self.summaries)
                                ]
                                initial_recovery = False
                        except (*DATABASE_ERRORS, OSError, ValueError) as error:
                            record_caught('Восстановление хранилища')
                            self._refuse_storage(error)
                            recovering = False
                    now = self._clock()
                    if (
                        self.execution._store
                        and self.execution._error is None
                        and self.execution.reader_advance
                        and now - self._reader_advanced >= 0.25
                    ):
                        self.execution.reader_advance()
                        self._reader_advanced = now
                await asyncio.sleep(0.001 if recovering else 0.02)
        finally:
            self.execution._stop_requested.set()
            try:
                for task in crons:
                    task.cancel()
                await asyncio.gather(*crons, return_exceptions=True)
                async with self.execution._actions:
                    try:
                        await self._cancel_work()
                    finally:
                        current = self.execution._store
                        try:
                            if current is not None:
                                current.close_recovery()
                                if self.execution.reader_finish and self.execution._error is None:
                                    await self.execution.reader_finish()
                        except (*DATABASE_ERRORS, OSError, ValueError):
                            record_caught('Завершение читателя после отказа хранилища')
                        finally:
                            try:
                                if current is not None:
                                    current.db.close()
                            finally:
                                self.execution._store = None
                                self._closed = True
            finally:
                try:
                    try:
                        await self.collection._source_http.close()
                    finally:
                        await self.collection._telegram_http.close()
                finally:
                    try:
                        self._shutdown()
                    finally:
                        active_journal.reset(journal_context)
