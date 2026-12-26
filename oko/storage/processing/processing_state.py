"""Saved processing inputs and results, without execution or task ownership."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from oko.domain.processing import Kind, ProcessingInput, ProcessingPreparation
from oko.processing.config import loopback
from oko.processing.contracts import FilterResult, Theses
from oko.processing.execution import CodexSettings
from oko.storage.database import Connection, expect_row
from oko.storage.library import material_read, records
from oko.storage.processing import processing_input as publication_input
from oko.storage.processing.processing_input import ProcessingInputs
from oko.storage.processing.summary_results import SummaryResults
from oko.storage.snapshot import reading_snapshot
from oko.storage.work.job_repository import Transition


@dataclass(eq=False)
class ProcessingRepository:
    db: Connection
    inputs: ProcessingInputs
    theses: SummaryResults
    wall_clock: Callable[[], float]

    def candidates(self, kind: Kind, *, item: str) -> list[tuple[str, str | None]]:
        # Reconciliation is publication-owned; there is no stage queue to scan.
        query = "SELECT i.id FROM publications i WHERE i.id=%s AND i.platform IS NOT NULL AND i.feed_id IS NOT NULL AND i.content ? 'blocks'"
        parameters: tuple[str | int, ...] = (item,)
        rows = self.db.execute(query, parameters).fetchall()
        return [(row[0], self.inputs.input_hash(row[0], kind)) for row in rows]

    def prepare(self, item: str, kind: Kind) -> ProcessingPreparation:
        row = self.db.execute('SELECT i.* FROM publications i WHERE i.id = %s', (item,)).fetchone()
        if row is None or row['feed_id'] is None:
            return ProcessingPreparation('disabled', reason='not_eligible')
        enabled = self.inputs.stage_enabled(item, kind)
        if not enabled:
            return ProcessingPreparation('disabled', reason='stage_disabled')
        selected = self.inputs.content(item)
        if (
            row['status'] == 'pending_collection'
            or 'blocks' not in row['content']
            or self.inputs.awaiting_input(item, selected)
            or self.inputs.awaiting_linked_input(item)
        ):
            return ProcessingPreparation('waiting', reason='input_pending')
        if kind == 'theses':
            filtered = self.inputs.filter_result(item)
            if filtered['hidden']:
                return ProcessingPreparation('disabled', reason='filter_out')
            if filtered['status'] not in ('off', 'done'):
                return ProcessingPreparation('waiting', reason='filter_pending')
        prepared = self.inputs.request(item, kind)
        if prepared is None:
            return ProcessingPreparation('waiting', reason='input_not_reconciled')
        request, input_hash, public_ai = prepared

        config = self.inputs.subscriptions.processor_config() if request.processor.startswith('llamacpp') else None
        value = ProcessingInput(
            item,
            kind,
            input_hash,
            request,
            public_ai,
            not any(
                source.text.strip() or source.reply_preview and source.reply_preview.text.strip()
                for source in request.sources
            ),
            config,
            request.processor == 'codex'
            or config is None
            or not config.local_execution
            or not loopback(config.endpoint),
        )
        return ProcessingPreparation('no_input' if value.no_input else 'model', value)

    def current(self, value: ProcessingInput) -> bool:
        # The Job owner checks generation before acceptance; input_hash is scoped
        # to this stage so unrelated settings do not invalidate an active call.
        row = self.db.execute('SELECT id FROM publications WHERE id=%s', (value.item,)).fetchone()
        if row is None:
            return False
        try:
            return tuple(self.inputs.sources(value.item, value.kind)) == tuple(value.request.sources) and (
                not value.public_processor or not value.public_ai or self.inputs.live_settings(value.item)['public_ai']
            )
        except (LookupError, ValueError):
            return False

    def apply(
        self, value: ProcessingInput, result: FilterResult | Theses | None, origin: dict[str, Any] | None
    ) -> None:
        if value.no_input:
            self.complete_empty(value.item, value.kind, value.input_hash)
        else:
            assert result is not None
            self.accept_result(
                value.item, value.kind, value.input_hash, result.model_dump(), origin, prompt=value.request.prompt
            )

    def satisfied(self, item: str, kind: Kind) -> bool:
        return (
            self.inputs.filter_result(item)['status'] == 'done'
            if kind == 'filter'
            else self.theses.read(item) is not None
        )

    def codex_config(self) -> CodexSettings | None:
        return self.inputs.subscriptions.codex_config()

    def refresh(self, item: str) -> None:
        self.status(item)

    def regenerate(self, item: str, kind: Kind) -> bool:
        row = self.db.execute('SELECT processing_metadata FROM publications WHERE id = %s', (item,)).fetchone()
        if row and json.loads(row[0]).get('filter' if kind == 'filter' else 'summary', {}).get('reason') == 'no_input':
            return False
        return True

    def public_allowed(self, item: str) -> bool:
        return bool(self.inputs.live_settings(item)['public_ai'])

    def feed(self, item: str) -> str:
        return self.inputs.processing_feed(item)

    def revision(self, item: str) -> str:
        return self.inputs.revision(item)

    def accept_result(
        self,
        item: str,
        kind: str,
        input_hash: str,
        result: dict[str, Any],
        origin: dict[str, Any] | None,
        *,
        prompt: str | None = None,
    ) -> None:
        """Publish a validated result and its provenance in the caller's transaction."""
        row = expect_row(
            self.db.execute(
                'SELECT processing_metadata, title, platform FROM publications WHERE id = %s', (item,)
            ).fetchone()
        )
        content = self.inputs.content(item)
        metadata = json.loads(row[0])
        operation = 'filter' if kind == 'filter' else 'summary'
        if origin and origin.get('processor') == 'codex':
            origin = {key: value for key, value in origin.items() if key not in ('reasoning_effort', 'fast')} | {
                'parameters': {'reasoning_effort': origin.get('reasoning_effort'), 'fast': origin.get('fast')}
            }
        metadata[operation] = dict(
            input_hash=input_hash,
            input_hash_format='sources-v1',
            prompt=prompt,
            source_title=None if row['platform'] == 'youtube' else row['title'],
            completed_at=datetime.fromtimestamp(self.wall_clock(), timezone.utc).isoformat(),
            **({'processor': None, 'model': None, 'parameters': {}} | (origin or {})),
        )
        if kind == 'filter':
            filtered = publication_input.filtered(content, item, result)
            records.filter_result(
                self.db,
                json.dumps(filtered, ensure_ascii=False),
                'filter_out' if result['hidden'] else 'pending_summary',
                item,
            )
        else:
            summarized = dict(
                points=[
                    dict(text=p['text'], source_publication_ids=[r['id'] for r in p['sources']])
                    for p in result['points']
                ]
            )
            records.summary_result(self.db, json.dumps(summarized, ensure_ascii=False), item)
        records.metadata(self.db, json.dumps(metadata, ensure_ascii=False), item)

    def complete_empty(self, item: str, kind: str, input_hash: str) -> None:
        result = (
            dict(hidden=False, removed=[], reason='Нет текста для обработки') if kind == 'filter' else dict(points=[])
        )
        self.accept_result(item, kind, input_hash, result, None)
        row = expect_row(
            self.db.execute('SELECT processing_metadata FROM publications WHERE id = %s', (item,)).fetchone()
        )
        metadata = json.loads(row[0])
        metadata['filter' if kind == 'filter' else 'summary']['reason'] = 'no_input'
        records.metadata(self.db, json.dumps(metadata, ensure_ascii=False), item)
        if kind == 'filter':
            row = expect_row(
                self.db.execute('SELECT filtered_content FROM publications WHERE id = %s', (item,)).fetchone()
            )
            filtered = json.loads(row[0])
            filtered['blocks'] = []
            records.filtered(self.db, json.dumps(filtered, ensure_ascii=False), item)

    def status(self, item: str) -> None:
        status = self._status_change(item)
        if status is not None:
            records.status(self.db, status, item)

    @reading_snapshot()
    def _status_change(self, item: str) -> str | None:
        row = material_read.item(self.db, item)
        if not row or row['platform'] is None or 'blocks' not in row['content']:
            return None
        fetch = material_read.jobs(self.db, item).get('fetch')
        if (
            row['status'] == 'pending_collection'
            and fetch
            and fetch['status'] in ('pending', 'running', 'failed', 'unavailable', 'blocked')
        ):
            return None
        if row['feed_id'] is None:
            return 'ready' if row['status'] != 'ready' else None
        selected = self.inputs.content(item)
        if self.inputs.awaiting_input(item, selected) or self.inputs.awaiting_linked_input(item):
            return 'pending_collection' if row['status'] != 'pending_collection' else None
        filtered = self.inputs.filter_result(item)
        jobs = {
            kind: row['status']
            for kind, row in material_read.jobs(self.db, item).items()
            if kind in ('filter', 'theses')
        }
        if filtered['hidden']:
            status = 'filter_out'
        elif (
            filtered['status'] not in ('off', 'done')
            or self.inputs.input_hash(item, 'filter')
            and jobs.get('filter') in ('pending', 'running')
        ):
            status = 'pending_filtering'
        elif (
            self.inputs.input_hash(item, 'theses')
            and (self.inputs.stage_enabled(item, 'theses') or jobs.get('theses') == 'running')
            and self.theses.read(item) is None
            and json.loads(row['processing_metadata']).get('summary', {}).get('reason') != 'no_input'
        ):
            status = 'pending_summary'
        else:
            status = 'ready'
        return status if row['status'] != status else None

    def _result_change(self, item: str) -> tuple[bool, str | None] | None:
        """Whether saved results lost their source, and changed metadata; None without a publication."""
        # Reuse input facts only while computing; writes occur outside snapshots.
        with reading_snapshot():
            row = material_read.item(self.db, item)
            if row is None or row['platform'] is None:
                return None
            current = self.inputs.revision(item) if row['feed_id'] is not None else None
            content = self.inputs._reading_content(item) if 'blocks' in row['content'] else None
            available = bool(
                row['status'] != 'pending_collection'
                and content is not None
                and not self.inputs.awaiting_input(item, content)
                and not self.inputs.awaiting_linked_input(item)
            )
            source_hash = (
                publication_input.digest(publication_input.blocks(content))
                if available and content is not None
                else None
            )
        metadata = json.loads(row['processing_metadata'])
        preserved = current is not None and any(
            job['payload'].get('preserved_source_revision') == current
            for kind, job in material_read.jobs(self.db, item).items()
            if kind in ('filter', 'theses')
        )
        # Results carry the actual source blocks they were derived from. Keep
        # them when only settings change, but discard them on a confirmed input
        # change rather than retaining a hidden stale copy indefinitely.
        saved_filter = metadata.get('filter', {})
        saved_summary = metadata.get('summary', {})
        prior_source = saved_filter.get('input_hash')
        source_format = saved_filter.get('input_hash_format')
        if prior_source is None and row['filtered_content'] == '{}':
            prior_source = saved_summary.get('input_hash')
            source_format = saved_summary.get('input_hash_format')
        if source_hash is not None and source_format == 'sources-v1':
            source_hash = self.inputs.stage_input_hash(item, 'filter' if saved_filter else 'theses')
        saved_title = saved_filter.get('source_title', saved_summary.get('source_title'))
        title_changed = row['platform'] != 'youtube' and saved_title is not None and saved_title != row['title']
        stale_source = any(
            section.get('source_url_stale') or section.get('source_title_stale')
            for section in (saved_filter, saved_summary)
        )
        lost = bool(
            not row['viewed']
            and not preserved
            and not any(section.get('preserve_stale') for section in (saved_filter, saved_summary))
            and source_hash is not None
            and not stale_source
            and ((prior_source is not None and source_hash != prior_source) or title_changed)
        )
        if lost:
            metadata.pop('filter', None)
            metadata.pop('summary', None)
        encoded = json.dumps(metadata, ensure_ascii=False)
        return lost, encoded if encoded != row['processing_metadata'] else None

    def settled(self, item: str) -> bool:
        """Reconciling this publication now would write nothing."""
        change = self._result_change(item)
        return change is None or change == (False, None) and self._status_change(item) is None

    def reconcile(self, item: str) -> bool:
        change = self._result_change(item)
        if change is None:
            return False
        lost, encoded = change
        if lost:
            records.clear_results(self.db, item)
        if encoded is not None:
            records.metadata(self.db, encoded, item)
        with reading_snapshot():
            status = self._status_change(item)
        if status is not None:
            records.status(self.db, status, item)
        return True

    def transition(
        self,
        kind: Kind,
        item: str,
        job: Any,
        input_hash: str | None,
        satisfied: bool,
        revision: str,
        *,
        preserve_cancelled: bool = False,
    ) -> Transition | None:
        """Decide one stage Job change without writing; None means it is already current."""
        previous = job['input_hash'] if job else None
        if job and job['status'] == 'running' and job['payload'].get('input_revision') == revision:
            return None
        if job and job['status'] == 'done' and satisfied:
            return None
        if preserve_cancelled and job and job['status'] == 'cancelled' and (previous is None or previous == input_hash):
            return None
        if job and job['status'] == 'done' and previous is not None and previous == input_hash:
            return 'revision' if job['payload'].get('input_revision') != revision else None
        enabled = self.inputs.stage_enabled(item, kind) if input_hash is not None else False
        if previous is not None and previous == input_hash and job['payload'].get('input_revision') == revision:
            # Reconsider blocked work only on an input/settings event. Running
            # attempts are allowed to finish when the switch is turned off.
            if job['status'] == 'blocked' and enabled:
                if job['payload'].get('preclaim_blocked') and not self.inputs.can_start(
                    item, self.inputs.processing_feed(item)
                ):
                    return None
                return 'unblock'
            return 'block' if job['status'] == 'pending' and not enabled else None
        if input_hash is None:
            if previous is None and (job is None or job['status'] == 'cancelled'):
                return None
            if kind == 'theses' and job and job['status'] == 'blocked' and self.inputs.stage_enabled(item, 'theses'):
                filtering = material_read.jobs(self.db, item).get('filter')
                if filtering and filtering['status'] in ('pending', 'running'):
                    return None
            return 'cancel'
        return 'done' if satisfied else 'pending' if enabled else 'blocked'
