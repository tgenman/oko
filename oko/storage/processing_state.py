"""Saved processing inputs and results, without execution or task ownership."""

import json
from typing import Any, Literal, TYPE_CHECKING
from dataclasses import dataclass
from oko.storage import processing_input as publication_input
from oko.processing.contracts import ProcessingRequest, FilterResult, Theses
from oko.processing.execution import CodexSettings

if TYPE_CHECKING:
    from oko.storage.store import Store

from oko.domain.processing import Kind, ProcessingInput, ProcessingPreparation


class ProcessingRepository:
    def __init__(self, store: 'Store') -> None:
        self.store = store

    def candidates(self, kind: Kind, *, item: str) -> list[tuple[str, str | None]]:
        # Reconciliation is publication-owned; there is no stage queue to scan.
        query = "SELECT i.id FROM publications i WHERE i.id=%s AND i.platform IS NOT NULL AND i.feed_id IS NOT NULL AND i.content ? 'blocks'"
        parameters: tuple[str | int, ...] = (item,)
        rows = self.store.db.execute(query, parameters).fetchall()
        operation = self.store.filters if kind == 'filter' else self.store.processing.theses
        return [(row[0], operation.input_hash(row[0])) for row in rows]

    def prepare(self, item: str, kind: Kind) -> ProcessingPreparation:
        row = self.store.db.execute('SELECT i.* FROM publications i WHERE i.id = %s', (item,)).fetchone()
        if row is None or row['feed_id'] is None:
            return ProcessingPreparation('disabled', reason='not_eligible')
        enabled = publication_input.stage_enabled(self.store, item, kind)
        if not enabled:
            return ProcessingPreparation('disabled', reason='stage_disabled')
        selected = publication_input.content(self.store, item)
        if (
            row['status'] == 'pending_collection'
            or 'blocks' not in row['content']
            or publication_input.awaiting_input(self.store, item, selected)
            or publication_input.awaiting_linked_input(self.store, item, selected)
        ):
            return ProcessingPreparation('waiting', reason='input_pending')
        if kind == 'theses':
            filtered = self.store.filters.read(item)
            if filtered['hidden']:
                return ProcessingPreparation('disabled', reason='filter_out')
            if filtered['status'] not in ('off', 'done'):
                return ProcessingPreparation('waiting', reason='filter_pending')
        operation = self.store.filters if kind == 'filter' else self.store.processing.theses
        prepared = operation.request(item)
        if prepared is None:
            return ProcessingPreparation('waiting', reason='input_not_reconciled')
        request, input_hash, public_ai = prepared
        from oko.processing.config import loopback

        config = self.store.processor_config() if request.processor.startswith('llamacpp') else None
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
        operation = self.store.filters if value.kind == 'filter' else self.store.processing.theses
        # The Job owner checks generation before acceptance; input_hash is scoped
        # to this stage so unrelated settings do not invalidate an active call.
        row = self.store.db.execute('SELECT id FROM publications WHERE id=%s', (value.item,)).fetchone()
        if row is None:
            return False
        try:
            return tuple(publication_input.sources(self.store, value.item, value.kind)) == tuple(
                value.request.sources
            ) and (
                not value.public_processor
                or not value.public_ai
                or publication_input.live_settings(self.store, value.item)['public_ai']
            )
        except (LookupError, ValueError):
            return False

    def apply(
        self, value: ProcessingInput, result: FilterResult | Theses | None, origin: dict[str, Any] | None
    ) -> None:
        if value.no_input:
            self.store.publications.complete_empty(value.item, value.kind, value.input_hash)
        else:
            assert result is not None
            self.store.publications.accept_result(
                value.item, value.kind, value.input_hash, result.model_dump(), origin, prompt=value.request.prompt
            )

    def satisfied(self, item: str, kind: Kind) -> bool:
        return (
            self.store.filters.read(item)['status'] == 'done'
            if kind == 'filter'
            else self.store.processing.theses.read(item) is not None
        )

    def codex_config(self) -> CodexSettings | None:
        return self.store.codex_config()

    def refresh(self, item: str) -> None:
        self.store.publications.status(item)

    def regenerate(self, item: str, kind: Kind) -> bool:
        row = self.store.db.execute('SELECT processing_metadata FROM publications WHERE id = %s', (item,)).fetchone()
        if row and json.loads(row[0]).get('filter' if kind == 'filter' else 'summary', {}).get('reason') == 'no_input':
            return False
        return True

    def reconcile(self) -> None:
        self.store.processing.sync()

    def public_allowed(self, item: str) -> bool:
        return bool(publication_input.live_settings(self.store, item)['public_ai'])

    def feed(self, item: str) -> str:
        return publication_input.processing_feed(self.store, item)

    def revision(self, item: str) -> str:
        return publication_input.revision(self.store, item)
