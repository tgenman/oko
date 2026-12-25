"""Reconcile affected settings in bounded read phases and batched writes."""

import json
from typing import TYPE_CHECKING

from oko.domain.processing import Kind
from oko.storage import material_read, processing_input
from oko.storage.job_writes import execute as job_write
from oko.storage.processing_state import ProcessingRepository
from oko.storage.reading import reading_snapshot

if TYPE_CHECKING:
    from oko.storage.store import Store


def reconcile_settings(store: 'Store', identities: list[str], *, preserve_cancelled: bool = False) -> None:
    """Update stage Jobs and publication statuses in the settings transaction."""
    if not store.db.in_transaction:
        raise RuntimeError('Settings reconciliation requires an owned transaction')
    from oko.storage import memberships

    memberships.lock_graph(store.db)
    ordered = sorted(set(identities))
    affected: list[int] = []
    for start in range(0, len(ordered), 400):
        affected.extend(
            row['id']
            for row in store.db.execute(
                "SELECT id FROM jobs WHERE kind IN ('filter','theses') AND item=ANY(%s) AND (processor_visible OR reason_code='processor-config')",
                (ordered[start : start + 400],),
            )
        )
    processor_previous = store.problems.prepare_processor_change(affected, store.wall_clock())
    for start in range(0, len(ordered), 400):
        batch = ordered[start : start + 400]
        for kind in ('filter', 'theses'):
            _stage(store, batch, kind, preserve_cancelled=preserve_cancelled)
        with material_read.material_inputs(store.db, set(batch)), reading_snapshot():
            changes = [
                (item, status) for item in batch if (status := store.publications._status_change(item)) is not None
            ]
        if changes:
            store.db.execute(
                """UPDATE publications i SET status=v.status FROM unnest(%s::text[],%s::text[]) AS v(id,status)
                WHERE i.id=v.id AND i.status IS DISTINCT FROM v.status""",
                ([r[0] for r in changes], [r[1] for r in changes]),
            )
    if affected:
        store.problems.finish_processor_change(affected, processor_previous, store.wall_clock())


def confirm_settled(store: 'Store', identities: list[str]) -> list[str]:
    """Return the publications that need their own reconciliation.

    The rest already match their current inputs: only their shared problem
    records are refreshed, once per batch instead of once per publication.
    """
    if not store.db.in_transaction:
        raise RuntimeError('Recovery check requires an owned transaction')
    from oko.storage import memberships, publication_links

    memberships.lock_graph(store.db)
    changed: list[str] = []
    settled: list[str] = []
    with material_read.material_inputs(store.db, set(identities)), reading_snapshot():
        for item in identities:
            row = material_read.item(store.db, item)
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
            linked = any(child['id'] in changed for child in publication_links.children(store, item))
            if (
                linked
                or not store.publications.settled(item)
                or admitted
                and not all(_job_settled(store, item, kind) for kind in ('filter', 'theses'))
            ):
                changed.append(item)
            elif admitted:
                settled.append(item)
    if settled:
        affected = [
            row['id']
            for row in store.db.execute(
                "SELECT id FROM jobs WHERE kind IN ('filter','theses') AND item=ANY(%s) AND (processor_visible OR reason_code='processor-config')",
                (settled,),
            )
        ]
        previous = store.problems.prepare_processor_change(affected, store.wall_clock())
        if affected:
            store.problems.finish_processor_change(affected, previous, store.wall_clock())
        store.incomplete_draft.mark_materials(settled)
    return changed


def _job_settled(store: 'Store', item: str, kind: Kind) -> bool:
    repository = ProcessingRepository(store)
    operation = store.filters if kind == 'filter' else store.processing.theses
    row = material_read.jobs(store.db, item).get(kind)
    job = (
        dict(status=row['status'], payload=row['payload'], input_hash=(row['input_snapshot'] or {}).get('input_hash'))
        if row
        else None
    )
    return (
        store.jobs.transition(
            kind, item, job, operation.input_hash(item), repository.satisfied(item, kind), repository.revision(item)
        )
        is None
    )


def _stage(store: 'Store', batch: list[str], kind: Kind, *, preserve_cancelled: bool = False) -> None:
    repository = ProcessingRepository(store)
    unblock: list[str] = []
    block: list[str] = []
    cancel: list[str] = []
    upsert: list[tuple[str, str, str, str]] = []
    with material_read.material_inputs(store.db, set(batch)), reading_snapshot():
        for item in batch:
            row = material_read.item(store.db, item)
            if not row or row['platform'] is None or row['feed_id'] is None or 'blocks' not in row['content']:
                continue
            operation = store.filters if kind == 'filter' else store.processing.theses
            input_hash = operation.input_hash(item)
            revision = repository.revision(item)
            jobs = material_read.jobs(store.db, item)
            job = jobs.get(kind)
            if (
                job
                and job['payload'].get('preserved_source_revision')
                == processing_input.source_revision_hash(store, item)
                and repository.satisfied(item, kind)
            ):
                continue
            snapshot = job['input_snapshot'] if job else None
            previous = snapshot.get('input_hash') if isinstance(snapshot, dict) else None
            if job and job['status'] == 'running' and job['payload'].get('input_revision') == revision:
                continue
            if job and job['status'] == 'done' and repository.satisfied(item, kind):
                continue
            enabled = processing_input.stage_enabled(store, item, kind) if input_hash is not None else False
            if (
                preserve_cancelled
                and job
                and job['status'] == 'cancelled'
                and (previous is None or previous == input_hash)
            ):
                continue
            if job and job['status'] == 'done' and previous is not None and previous == input_hash:
                continue
            if (
                previous is not None
                and previous == input_hash
                and job
                and job['payload'].get('input_revision') == revision
            ):
                if job['status'] == 'blocked' and enabled:
                    if job['payload'].get('preclaim_blocked') and not processing_input.can_start(
                        store, item, processing_input.processing_feed(store, item, kind)
                    ):
                        continue
                    unblock.append(item)
                elif (
                    job['status'] == 'pending'
                    and enabled
                    and (
                        job['reason_code'] == 'ai-permission'
                        and processing_input.live_settings(store, item)['public_ai']
                        or job['reason_code'] in ('ai-permission', 'processor-config')
                        and processing_input.can_start(store, item, processing_input.processing_feed(store, item, kind))
                    )
                ):
                    unblock.append(item)
                elif job['status'] == 'pending' and not enabled:
                    block.append(item)
                continue
            if input_hash is None and previous is None and (job is None or job['status'] == 'cancelled'):
                continue
            if input_hash is None:
                filtering = jobs.get('filter')
                if (
                    kind == 'theses'
                    and job
                    and job['status'] == 'blocked'
                    and processing_input.stage_enabled(store, item, 'theses')
                    and filtering
                    and filtering['status'] in ('pending', 'running')
                ):
                    continue
                cancel.append(item)
            else:
                satisfied = repository.satisfied(item, kind)
                status = 'done' if satisfied else 'pending' if enabled else 'blocked'
                upsert.append(
                    (item, status, json.dumps(dict(input_revision=revision)), json.dumps(dict(input_hash=input_hash)))
                )
    changed = set(unblock) | set(block) | set(cancel) | {row[0] for row in upsert}
    from oko.storage.collection_diagnostics import CollectionDiagnostics
    from oko.storage.publication_links import capture_processing_problems, capture_source_groups

    effects = CollectionDiagnostics()
    if changed:
        capture_processing_problems(store, effects, changed, kinds=(kind,))
    if changed:
        capture_source_groups(store, effects, changed, kinds=(kind,))
    if unblock:
        job_write(
            store.db,
            """UPDATE jobs SET status='pending',
            reason_code=CASE WHEN reason_code IN ('ai-permission','processor-config') OR payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_code END,
            reason_message=CASE WHEN reason_code IN ('ai-permission','processor-config') OR payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_message END,
            next=CASE WHEN reason_code IN ('ai-permission','processor-config') AND wait_scope IS NULL THEN 0 ELSE next END,
            payload=(payload-'preclaim_blocked') WHERE kind=%s AND item=ANY(%s) AND status IN ('blocked','pending')""",
            (kind, unblock),
        )
    if block:
        job_write(
            store.db,
            "UPDATE jobs SET status='blocked' WHERE kind=%s AND item=ANY(%s) AND status='pending'",
            (kind, block),
        )
    if cancel:
        job_write(
            store.db,
            "UPDATE jobs SET status='cancelled',generation=generation+1,reason_code=NULL,reason_message=NULL,input_snapshot=NULL WHERE kind=%s AND item=ANY(%s)",
            (kind, cancel),
        )
    if upsert:
        wall = store.wall_clock()
        job_write(
            store.db,
            """INSERT INTO jobs(kind,item,status,payload,input_snapshot)
            SELECT %s,v.item,v.status,v.payload::jsonb,v.snapshot::jsonb
            FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[]) AS v(item,status,payload,snapshot)
            ON CONFLICT(kind,item) DO UPDATE SET status=excluded.status,payload=excluded.payload,input_snapshot=excluded.input_snapshot,
                generation=jobs.generation+1,
                next=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,
                reason_code=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,
                reason_message=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END""",
            (kind, *([row[index] for row in upsert] for index in range(4)), wall, wall, wall),
        )

    if changed:
        store.incomplete_draft.mark_materials(sorted(changed))
    if effects.processing_problems_before:
        store.problems.sync_processing_problems(effects.processing_problems_before, store.wall_clock())
    if effects.source_groups_before:
        store.jobs.sync_captured_source_groups(effects)
