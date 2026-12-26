"""Reconcile affected settings in bounded read phases and batched writes."""

import json

from oko.domain.processing import Kind
from oko.storage.library import material_read, publication_links, records
from oko.storage.processing.processing_state import ProcessingRepository
from oko.storage.reader_status import changed as status_changed
from oko.storage.snapshot import reading_snapshot
from oko.storage.transaction import lock_graph
from oko.storage.work import transitions


def reconcile_settings(
    repository: ProcessingRepository, identities: list[str], *, preserve_cancelled: bool = False
) -> None:
    """Update stage Jobs and publication statuses in the settings transaction."""
    if not repository.db.in_transaction:
        raise RuntimeError('Settings reconciliation requires an owned transaction')

    lock_graph(repository.db)
    ordered = sorted(set(identities))
    for start in range(0, len(ordered), 400):
        batch = ordered[start : start + 400]
        for kind in ('filter', 'theses'):
            _stage(repository, batch, kind, preserve_cancelled=preserve_cancelled)
        with material_read.material_inputs(repository.db, set(batch)), reading_snapshot():
            changes = [(item, status) for item in batch if (status := repository._status_change(item)) is not None]
        if changes:
            status_changed(repository.db)
            records.status_batch(repository.db, [r[0] for r in changes], [r[1] for r in changes])


def confirm_settled(repository: ProcessingRepository, identities: list[str]) -> list[str]:
    """Return the publications that need their own reconciliation."""
    if not repository.db.in_transaction:
        raise RuntimeError('Recovery check requires an owned transaction')

    lock_graph(repository.db)
    changed: list[str] = []
    with material_read.material_inputs(repository.db, set(identities)), reading_snapshot():
        for item in identities:
            row = material_read.item(repository.db, item)
            if row is None:
                continue
            admitted = (
                not row['viewed']
                and row['platform'] is not None
                and row['feed_id'] is not None
                and 'blocks' in row['content']
            )
            # Identifiers ascend: a linked publication changed earlier in this batch
            # can still alter this input, as it did when each had its own step.
            linked = any(child['id'] in changed for child in publication_links.children(repository.db, item))
            if (
                linked
                or not repository.settled(item)
                or admitted
                and not all(_job_settled(repository, item, kind) for kind in ('filter', 'theses'))
            ):
                changed.append(item)
    return changed


def _job_settled(repository: ProcessingRepository, item: str, kind: Kind) -> bool:
    row = material_read.jobs(repository.db, item).get(kind)
    job = (
        dict(status=row['status'], payload=row['payload'], input_hash=(row['input_snapshot'] or {}).get('input_hash'))
        if row
        else None
    )
    return (
        repository.transition(
            kind,
            item,
            job,
            repository.inputs.input_hash(item, kind),
            repository.satisfied(item, kind),
            repository.inputs.revision(item),
        )
        is None
    )


def _stage(repository: ProcessingRepository, batch: list[str], kind: Kind, *, preserve_cancelled: bool = False) -> None:
    unblock: list[str] = []
    block: list[str] = []
    cancel: list[str] = []
    upsert: list[tuple[str, str, str, str]] = []
    with material_read.material_inputs(repository.db, set(batch)), reading_snapshot():
        for item in batch:
            row = material_read.item(repository.db, item)
            if not row or row['platform'] is None or row['feed_id'] is None or 'blocks' not in row['content']:
                continue
            input_hash = repository.inputs.input_hash(item, kind)
            revision = repository.inputs.revision(item)
            jobs = material_read.jobs(repository.db, item)
            job = jobs.get(kind)
            if job and job['payload'].get('preserved_source_revision') == revision and repository.satisfied(item, kind):
                continue
            previous = (job['input_snapshot'] or {}).get('input_hash') if job else None
            state = dict(status=job['status'], payload=job['payload'], input_hash=previous) if job else None
            action = repository.transition(
                kind,
                item,
                state,
                input_hash,
                repository.satisfied(item, kind),
                revision,
                preserve_cancelled=preserve_cancelled,
            )
            # A settings change can also unblock an attempt withheld before claim.
            if (
                action is None
                and job
                and job['status'] == 'pending'
                and previous is not None
                and previous == input_hash
                and job['payload'].get('input_revision') == revision
                and (
                    job['reason_code'] == 'ai-permission'
                    and repository.inputs.live_settings(item)['public_ai']
                    or job['reason_code'] in ('ai-permission', 'processor-config')
                    and repository.inputs.can_start(item, repository.inputs.processing_feed(item))
                )
            ):
                action = 'unblock'
            if action == 'unblock':
                unblock.append(item)
            elif action == 'block':
                block.append(item)
            elif action == 'cancel':
                cancel.append(item)
            elif action in ('done', 'pending', 'blocked'):
                upsert.append(
                    (item, action, json.dumps(dict(input_revision=revision)), json.dumps(dict(input_hash=input_hash)))
                )
    transitions.batch(repository.db, kind, unblock, block, cancel, upsert, repository.wall_clock)
