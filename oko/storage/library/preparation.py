"""Latest Publication and results in the database; files belong to MediaFile.

All supported sources use the same current storage.
"""

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

from oko.collection.adapters import ExternalReference, PublicationContent
from oko.domain.publication import PublicationIdentityConflict
from oko.storage.database import Connection
from oko.storage.library.media import MediaFiles
from oko.storage.media_paths import existing_file
from oko.storage.snapshot import saved_content


@dataclass
class PreparedPublication:
    title: str
    content: dict[str, Any]
    media: list[dict[str, Any]]
    links: tuple[ExternalReference, ...]


@dataclass
class DiscoveryProjection:
    item: str
    content: PreparedPublication | None = None


@dataclass(eq=False)
class Preparation:
    db: Connection
    media: MediaFiles

    def plan(self, feed: str, publication: PublicationContent) -> DiscoveryProjection:
        ref = publication.metadata.reference
        members = tuple(publication.content.get('extra', {}).get('telegram', {}).get('members', ()))
        described = publication if 'blocks' in publication.content else None
        existing = self.db.execute(
            'SELECT id FROM publications WHERE platform=%s AND external_id=%s',
            (ref.key.platform.value, ref.key.external_id),
        ).fetchall()
        if ref.key.platform.value == 'telegram' and members:
            overlap = self.db.execute(
                """SELECT i.id,i.platform,i.external_id FROM publications i
                CROSS JOIN LATERAL jsonb_array_elements_text(COALESCE(i.content #> '{extra,telegram,members}','[]'::jsonb)) AS member(value)
                WHERE i.feed_id=%s AND i.platform='telegram' AND i.id<>%s AND member.value=ANY(%s)
                ORDER BY i.id LIMIT 1""",
                (feed, existing[0]['id'] if existing else '', [str(member) for member in members]),
            ).fetchone()
            if overlap:
                raise PublicationIdentityConflict(
                    publication_id=overlap['id'],
                    old_platform=overlap['platform'],
                    old_external_id=overlap['external_id'],
                    new_platform=ref.key.platform.value,
                    new_external_id=ref.key.external_id,
                )
        if len(existing) > 1:
            raise ValueError('Conflicting publication identity or Telegram album membership')
        item = existing[0]['id'] if existing else str(uuid4())
        plan = DiscoveryProjection(item)
        current = (
            self.db.execute('SELECT content,status FROM publications WHERE id = %s', (item,)).fetchone()
            if existing
            else None
        )
        refresh = bool(
            current and described and ('blocks' not in current['content'] or current['status'] == 'pending_collection')
        )
        if described and (not existing or refresh):
            plan.content = self.prepare_content(item, publication)
        return plan

    def prepare_content(
        self, item: str, value: PublicationContent, *, replace_all: bool = False
    ) -> PreparedPublication:
        row = self.db.execute('SELECT title,content FROM publications WHERE id=%s', (item,)).fetchone()
        title = value.metadata.title if replace_all else value.metadata.title or (row['title'] if row else '')
        if not replace_all and not any(
            block.get('type') == 'text' and block.get('role') == 'description'
            for block in value.content.get('blocks', [])
        ):
            previous_content = saved_content(row['content']) if row else {}
            descriptions = [
                deepcopy(block)
                for block in previous_content.get('blocks', [])
                if block.get('type') == 'text' and block.get('role') == 'description'
            ]
            if descriptions:
                copied = deepcopy(value.content)
                copied.setdefault('blocks', []).extend(descriptions)
                value = replace(value, content=copied)
        content = deepcopy(value.content)
        media = []
        identities = {}
        known = {row['resource_key']: row for row in self.media.publication_rows(item)}
        for ref in value.media:
            previous = known.get(ref.key)
            subtitles = any(
                block.get('ref') == {'$media': ref.key} and block.get('role') == 'subtitles'
                for block in content['blocks']
            )
            keep_caption = bool(
                subtitles
                and previous
                and previous['source_locator'] == ref.locator
                and (
                    previous['status'] == 'ready'
                    and previous['storage_key']
                    and existing_file(self.media.root, previous['storage_key']) is not None
                    or previous.get('reader_job_status') in ('done', 'failed', 'unavailable')
                )
            )
            if keep_caption and previous:
                identities[ref.key] = previous['id']
                media.append(previous)
                continue
            unchanged = bool(
                previous
                and (
                    ref.resource_identity is not None
                    and ref.resource_identity == previous['resource_identity']
                    or ref.resource_identity is None
                    and previous['resource_identity'] is None
                    and previous['source_locator'] == ref.locator
                    and (not ref.name or previous['name'] == ref.name)
                    and (ref.size_bytes is None or previous['size_bytes'] == ref.size_bytes)
                )
            )
            identity = previous['id'] if previous and unchanged else str(uuid4())
            if ref.key in identities:
                raise ValueError('Duplicate adapter media key')
            identities[ref.key] = identity
            ready = bool(
                unchanged
                and previous
                and previous['status'] == 'ready'
                and previous['storage_key']
                and existing_file(self.media.root, previous['storage_key']) is not None
            )
            media.append(
                dict(
                    id=identity,
                    publication_id=item,
                    resource_key=ref.key,
                    source_locator=ref.locator,
                    source_url=ref.source_url
                    if ref.source_url is not None
                    else previous.get('source_url')
                    if unchanged and previous
                    else None,
                    name=ref.name or (previous['name'] if ready and previous else ''),
                    mime_type=previous['mime_type'] if ready and previous else ref.mime_type,
                    size_bytes=previous['size_bytes'] if ready and previous else ref.size_bytes,
                    storage_key=previous['storage_key'] if ready and previous else None,
                    status='ready' if ready else 'pending_download',
                    reason='',
                    resource_identity=ref.resource_identity,
                )
            )
        for block in content.get('blocks', []):
            if block['type'] == 'media':
                key = block.pop('ref')['$media']
                block['media_id'] = identities[key]
                selected = next(row for row in media if row['id'] == block['media_id'])
                reference = next((ref for ref in value.media if ref.key == key), None)
                block['source_url'] = selected.get('source_url')
                block['publication_url'] = reference.publication_url if reference else None
            elif block['type'] == 'external_media' and 'poster_ref' in block:
                block['poster_media_id'] = identities.get(block.pop('poster_ref'))
        return PreparedPublication(title, content, media, value.linked_publications)

    def prune(self, item: str) -> None:
        media_directory = self.media.root / 'media' / item
        if media_directory.is_dir():
            referenced = {
                r[0] for r in self.db.execute('SELECT storage_key FROM media_files WHERE publication_id = %s', (item,))
            }
            for path in media_directory.iterdir():
                if str(path.relative_to(self.media.root)) not in referenced and path not in self.media.active_paths:
                    path.unlink()
