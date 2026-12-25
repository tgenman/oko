"""Current filtered Publication content and its processing work."""

import json
from typing import Any, TYPE_CHECKING
from oko.storage import material_read
from oko.storage.reading import reading_value
from oko.storage import processing_input as publication_input
from oko.processing.contracts import ProcessingRequest

if TYPE_CHECKING:
    from oko.storage.store import Store


class FilterResults:
    def __init__(self, store: 'Store') -> None:
        self.store = store

    @reading_value
    def input_hash(self, item: str) -> str | None:
        return publication_input.input_hash(self.store, item, 'filter')

    @reading_value
    def read(self, item: str) -> dict[str, Any]:
        row = material_read.item(self.store.db, item)
        metadata = json.loads(row['processing_metadata']).get('filter', {}) if row else {}
        if (
            row is not None
            and metadata
            and row['filtered_content'] != '{}'
            and (
                row['viewed']
                or metadata.get('preserve_stale')
                or not (metadata.get('source_url_stale') or metadata.get('source_title_stale'))
            )
        ):
            result = json.loads(row['filtered_content'])
            return dict(
                status='done',
                hidden=result.get('hidden', False),
                reason=result['reason'],
                removed=[part['text'] for part in result['removed']],
                error=None,
            )
        if not self.input_hash(item):
            return dict(status='off', hidden=False, reason='', removed=[])
        job = material_read.jobs(self.store.db, item).get('filter')
        enabled = publication_input.stage_enabled(self.store, item, 'filter')
        if not enabled and (not job or job['status'] != 'running'):
            return dict(status='off', hidden=False, reason='', removed=[], error=job['reason_message'] if job else None)
        return dict(
            status=('off' if job and job['status'] == 'blocked' else job['status'])
            if job and job['status'] != 'done'
            else 'pending',
            error=job['reason_message'] if job else None,
            hidden=False,
            reason='',
            removed=[],
        )

    def request(self, item: str) -> tuple[ProcessingRequest, str, bool] | None:
        input_hash = self.input_hash(item)
        row = self.store.db.execute(
            "SELECT input_snapshot->>'input_hash' FROM jobs WHERE kind='filter' AND item=%s", (item,)
        ).fetchone()
        if not input_hash or not row or row[0] != input_hash:
            return None
        values, public_ai = publication_input.request_settings(self.store, item)
        request = ProcessingRequest(
            operation='filter',
            sources=publication_input.sources(self.store, item, 'filter'),
            prompt=values['prompt_filters']['value'],
            processor=values['processor']['value'],
            generation=0,
        )
        return request, input_hash, public_ai
