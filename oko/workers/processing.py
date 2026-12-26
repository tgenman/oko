"""Independent filtering and summary crons sharing the existing model capacity."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace

import httpx

from oko.diagnostics import diagnostic_materials, diagnostic_source, record_caught
from oko.domain.job import Job
from oko.domain.processing import Kind, ProcessingInput
from oko.execution import Execution
from oko.observability import event
from oko.processing.codex import Codex, CodexClient
from oko.processing.contracts import ProcessingError
from oko.processing.execution import CodexChoice
from oko.processing.llamacpp import GENERATION_PARAMETERS, LlamaCpp
from oko.storage.library.publication_files import PublicationFiles
from oko.storage.processing.processing_state import StaleInput
from oko.storage.processing.scheduling import Scheduling
from oko.storage.work.job_repository import JobRejected
from oko.workers.control import JobControl


class ProcessingWorker:
    def __init__(
        self,
        kind: Kind,
        execution: Execution,
        tasks: JobControl,
        clock: Callable[[], float],
        codex: CodexClient,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        self.kind, self.execution, self.tasks, self.clock, self.codex, self.transport = (
            kind,
            execution,
            tasks,
            clock,
            codex,
            transport,
        )

    async def run(self) -> None:
        while not self.execution.stopped:
            active = False
            try:
                active = await self.tick()
            except Exception:
                record_caught('Крон ' + self.kind)
            await asyncio.sleep(0.02 if active else 0.1)

    async def tick(self) -> bool:
        async with self.execution._actions:
            store = self.execution._store
            if store is None or not self.execution._live() or self.tasks._cancelling:
                return False
            jobs = store.jobs
            if not store.processing.background:
                with jobs.queue.transaction(self.execution._live):
                    if not self.execution._live():
                        return False
                    store.processing.sync()
            if self.tasks._ai and self.tasks._ai.done():
                if not self.tasks._ai.cancelled():
                    await self.tasks._ai
                self.tasks._ai = None
                self.tasks._ai_job = None
            if self.tasks._ai or self.tasks._detached_ai:
                return True
            with store.db.access_lock:
                if not jobs.has_due_job(self.clock(), ai_only=True, processing_kind=self.kind):
                    return False
            with jobs.queue.transaction(self.execution._live):
                if not self.execution._live():
                    return False
                job = jobs.claim_processing(self.kind, self.clock())
                if job is None:
                    return False
                prepared = store.results.prepare(job.item, self.kind)
                work = prepared.input
                if work is None:
                    if prepared.reason == 'stage_disabled':
                        jobs.block(job)
                    else:
                        jobs.cancel(job)
                    return True
                # Snapshot and successful claim are committed together.
                jobs.save_input(job, work)
                request = work.request.model_copy(update={'generation': job.generation})
                origin = jobs.queue.saved_execution(job, work.input_hash)
                if origin is None or request.processor != 'codex':
                    if request.processor == 'codex':
                        codex_config = store.subscriptions.codex_config()
                        origin = (
                            dict(processor='codex', **codex_config.choice(request.operation).model_dump())
                            if codex_config
                            else None
                        )
                    else:
                        local_config = work.processor_config
                        origin = dict(
                            processor=request.processor,
                            model=local_config.model if local_config else None,
                            parameters=dict(GENERATION_PARAMETERS),
                        )
                    if origin:
                        jobs.queue.save_execution(job, work.input_hash, origin)
                if origin and origin['processor'] == 'codex':
                    request = request.model_copy(
                        update={
                            'codex_choice': CodexChoice.model_validate(
                                {k: origin[k] for k in ('model', 'reasoning_effort', 'fast')}
                            )
                        }
                    )
                work = replace(work, request=request)
                self.tasks._ai_feed = store.inputs.processing_feed(job.item)
                self.tasks._ai_job = job
            self.tasks._ai = asyncio.create_task(self.execute_attempt(jobs, store.publication_files, job, work, origin))
            return True

    def _owns(self, jobs: Scheduling) -> bool:
        current = self.execution._store
        return current is not None and current.jobs is jobs and self.execution._live()

    def current(self, jobs: Scheduling, job: Job, work: ProcessingInput) -> bool:
        return self._owns(jobs) and jobs.queue.valid(job) and jobs.processing.results.current(work)

    async def execute_attempt(
        self,
        jobs: Scheduling,
        files: PublicationFiles,
        job: Job,
        work: ProcessingInput,
        origin: dict[str, object] | None,
    ) -> None:
        started, outcome = time.monotonic(), 'stale'
        observed_error: BaseException | None = None
        if self.tasks.metrics:
            event('job_started', job_id=job.id, kind=self.kind)
        try:
            diagnostic_materials.set(tuple(source.id for source in work.request.sources))
            diagnostic_source.set('Обработка · ' + self.kind + ' · ' + job.item)
            result = None
            if not work.no_input:
                config = work.processor_config
                adapter: Codex | LlamaCpp
                if work.request.processor == 'codex':
                    if not work.public_ai:
                        raise ProcessingError(
                            'Запрещена публичная AI-обработка; выберите локальную модель', code='ai-permission'
                        )
                    adapter = Codex(self.codex)
                elif config and work.request.processor in ('llamacpp', 'llamacpp:' + config.model):
                    adapter = LlamaCpp(config, self.transport)
                else:
                    raise ProcessingError(
                        'Ожидание выбранного обработчика; llama.cpp не настроен или не выбран', code='processor-config'
                    )
                try:
                    checked = await adapter.check()
                except Exception:
                    if isinstance(adapter, Codex) and self.tasks.metrics:
                        self.tasks.metrics.observe_codex(False)
                    raise
                if isinstance(adapter, Codex) and self.tasks.metrics:
                    self.tasks.metrics.observe_codex(bool(checked.get('available')))
                async with self.execution._actions:
                    with jobs.db.access_lock:
                        if not self._owns(jobs):
                            return
                        permitted = jobs.processing.results.public_allowed(job.item)
                        work = replace(
                            work,
                            public_processor=not checked['local'],
                            public_ai=work.public_ai or (not checked['local'] and permitted),
                        )
                        denied = not checked['local'] and not permitted
                        current = not denied and self.current(jobs, job, work)
                    if denied:
                        with jobs.queue.transaction(self.execution._live):
                            if jobs.queue.valid(job):
                                jobs.fail(
                                    job,
                                    'Запрещена публичная AI-обработка; выберите локальную модель',
                                    code='ai-permission',
                                )
                        return
                    if not current:
                        if self._owns(jobs):
                            with jobs.queue.transaction(self.execution._live):
                                if jobs.queue.valid(job):
                                    jobs.cancel(job)
                        return
                    with jobs.queue.transaction(self.execution._live):
                        jobs.queue.set_public_processor(job, not checked['local'], work.public_ai)
                result = (
                    await adapter.generate(work.request, files.workspace(job.item))
                    if isinstance(adapter, Codex)
                    else await adapter.generate(work.request)
                )
            async with self.execution._actions:
                if not self._owns(jobs):
                    return
                with jobs.queue.transaction(self.execution._live):
                    if not self.current(jobs, job, work):
                        if jobs.queue.valid(job):
                            jobs.cancel(job)
                        return
                    jobs.processing.results.accept(work, result, origin)
                    jobs.queue.fault('processing_after_result')
                    jobs.finish(job)
                    jobs.processing.results.status(job.item)
                    jobs.queue.fault('processing_after_finish')
                jobs.queue.fault('processing_after_commit')
                outcome = 'accepted'
        except asyncio.CancelledError:
            outcome = 'cancelled'
            raise
        except (StaleInput, JobRejected):
            # Roll back the rejected result first, then cancel only this attempt.
            async with self.execution._actions:
                if self._owns(jobs):
                    with jobs.queue.transaction(self.execution._live):
                        if jobs.queue.valid(job):
                            jobs.cancel(job)
        except Exception as error:
            outcome, observed_error = 'error', error
            record_caught('Воркер ' + self.kind)
            async with self.execution._actions:
                if not self._owns(jobs):
                    return
                with jobs.queue.transaction(self.execution._live):
                    if self.current(jobs, job, work):
                        jobs.fail(
                            job,
                            error.label if isinstance(error, ProcessingError) else 'Ошибка AI-обработки',
                            code=error.code if isinstance(error, ProcessingError) else 'processing-failed',
                        )
                    elif jobs.queue.valid(job):
                        jobs.cancel(job)
        finally:
            if self.tasks.metrics:
                elapsed = time.monotonic() - started
                self.tasks.metrics.attempt(self.kind, outcome, elapsed)
                event(
                    'job_finished',
                    job_id=job.id,
                    kind=self.kind,
                    level='error' if outcome == 'error' else 'info',
                    error=observed_error,
                    elapsed=elapsed,
                )


class FilterWorker(ProcessingWorker):
    def __init__(
        self,
        execution: Execution,
        tasks: JobControl,
        clock: Callable[[], float],
        codex: CodexClient,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        super().__init__('filter', execution, tasks, clock, codex, transport)


class SummaryWorker(ProcessingWorker):
    def __init__(
        self,
        execution: Execution,
        tasks: JobControl,
        clock: Callable[[], float],
        codex: CodexClient,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        super().__init__('theses', execution, tasks, clock, codex, transport)
