"""Current Publication summaries, their provenance and processing work."""

import json
from typing import Any, TYPE_CHECKING
from oko.storage import material_read
from oko.storage.reading import reading_value
from oko.storage import processing_input as publication_input
from oko.processing.contracts import ProcessingRequest

if TYPE_CHECKING:
    from oko.storage.store import Store


class SummaryResults:
    def __init__(self, store: 'Store') -> None:
        self.store = store

    @reading_value
    def input_hash(self, item: str) -> str | None:
        return publication_input.input_hash(self.store, item, 'theses')

    def request(self, item: str) -> tuple[ProcessingRequest, str, bool] | None:
        input_hash = self.input_hash(item)
        row = self.store.db.execute(
            "SELECT input_snapshot->>'input_hash' FROM jobs WHERE kind='theses' AND item=%s", (item,)
        ).fetchone()
        if not input_hash or not row or row[0] != input_hash:
            return None
        values, public_ai = publication_input.request_settings(self.store, item)
        request = ProcessingRequest(
            sources=publication_input.sources(self.store, item, 'theses'),
            prompt=values['prompt_theses']['value'],
            processor=values['processor']['value'],
            generation=0,
        )
        return request, input_hash, public_ai

    @reading_value
    def status(self, item: str) -> dict[str, Any] | None:
        if not self.input_hash(item):
            return None
        job = material_read.jobs(self.store.db, item).get('theses')
        if not publication_input.stage_enabled(self.store, item, 'theses') and (not job or job['status'] != 'running'):
            if job and job['reason_message']:
                return dict(status='off', error=job['reason_message'])
            return dict(status='done', error=None) if self.read(item) is not None else None
        return (
            dict(status='pending' if job['status'] == 'blocked' else job['status'], error=job['reason_message'])
            if job
            else dict(status='pending', error=None)
        )

    @reading_value
    def read(self, item: str) -> dict[str, Any] | None:
        row = material_read.item(self.store.db, item)
        metadata = json.loads(row['processing_metadata']).get('summary', {}) if row else {}
        if (
            not metadata
            or not row
            or row['summarized_content'] == '{}'
            or (
                not (row['viewed'] or metadata.get('preserve_stale'))
                and (metadata.get('source_url_stale') or metadata.get('source_title_stale'))
            )
        ):
            return None
        assert row is not None
        result = json.loads(row['summarized_content'])
        identities = {identity for point in result['points'] for identity in point['source_publication_ids']}
        urls = {
            identity: record['url']
            for identity in identities
            if (record := material_read.item(self.store.db, identity)) is not None
        }
        return dict(
            points=[
                dict(
                    text=p['text'],
                    sources=[dict(id=identity, url=urls[identity]) for identity in p['source_publication_ids']],
                )
                for p in result['points']
            ]
        )

    def provenance(self, item: str) -> dict[str, Any] | None:
        return self.store.publications.provenance(item, 'theses') if self.read(item) is not None else None
