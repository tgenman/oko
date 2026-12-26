"""Synchronous acceptance boundary for synthetic storage fixtures."""

from typing import Any

from oko.application.collection_effects import CollectionApplication
from oko.collection.adapters import AdapterErrorKind, AdapterIssue, PublicationContent
from oko.domain.job import Job
from oko.storage.transaction import transaction
from tests.support.job_claim import retry_job
from tests.support.storage import Store


def discovered(
    store: Store,
    publications: list[PublicationContent],
    cursor: str,
    job: Job,
    feed: str = 'fixture',
    namespace: str = '',
    **options: Any,
) -> None:
    with transaction(store.db):
        jobs = store.jobs
        if not jobs.queue.valid(job):
            return
        jobs.queue.begin_collection(job)
        effects = store.discovery.accept(publications, cursor, feed, namespace, **options)
        CollectionApplication(store.jobs, store.processing).apply(effects, job=job)
        jobs.finish(job)


def save(store: Store, job: Job, material: PublicationContent) -> None:
    with transaction(store.db):
        jobs = store.jobs
        if not jobs.queue.valid(job):
            return
        jobs.queue.begin_collection(job)
        error, effects = store.collected_publication.accept_content(job.item, material)
        CollectionApplication(store.jobs, store.processing).apply(effects, job=job)
        if error:
            retry_job(
                store,
                job,
                store.clock(),
                error.label,
                issue=error.adapter_issue
                or AdapterIssue(
                    error.code or 'fetch-failed',
                    error.label,
                    AdapterErrorKind.temporary if error.retryable else AdapterErrorKind.permanent,
                ),
            )
        else:
            jobs.finish(job)


def running_collection_job(store: Store, kind: str, target: str, *, bind: bool = True) -> Job:
    """Prepare a synthetic running collection attempt in the caller's transaction."""
    row = store.db.execute(
        """INSERT INTO jobs(kind,item,status,generation) VALUES (%s,%s,'running',1)
        ON CONFLICT(kind,item) DO UPDATE SET status='running',generation=jobs.generation+1
        RETURNING id,generation""",
        (kind, target),
    ).fetchone()
    assert row is not None
    job = Job(row['id'], kind, target, row['generation'])
    if bind:
        store.queue.begin_collection(job)
    return job


def apply_simulated_collection(store: Store, effects: Any, *, job: Job) -> None:
    CollectionApplication(store.jobs, store.processing).apply(effects, job=job)
    store.jobs.finish(job)
