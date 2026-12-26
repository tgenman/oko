"""Current Publication summaries, their provenance and processing work."""

import json
from dataclasses import dataclass
from typing import Any

from oko.storage.database import Connection
from oko.storage.library import material_read
from oko.storage.snapshot import reading_value


@dataclass(eq=False)
class SummaryResults:
    db: Connection

    @reading_value
    def read(self, item: str) -> dict[str, Any] | None:
        row = material_read.item(self.db, item)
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
            if (record := material_read.item(self.db, identity)) is not None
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
