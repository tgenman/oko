"""Read YouTube's original subtitle file as transient processing/reader text."""

from pathlib import Path
from typing import Any

from oko.storage.library.material_read import current
from oko.storage.library.media import MediaFiles
from oko.storage.library.publication_document import subtitle_id as subtitle_id
from oko.storage.media_paths import existing_file
from oko.storage.snapshot import reading_value, saved_bytes


@reading_value
def subtitle_path(media: MediaFiles, identity: str | None) -> Path | None:
    inputs = current(media.db)
    if inputs is not None and identity is not None and identity in inputs.subtitles:
        key = inputs.subtitles[identity]
        owner = inputs.subtitle_owners.get(identity)
    else:
        row = media.db.execute(
            "SELECT storage_key,publication_id FROM media_files WHERE id=%s AND status='ready'", (identity,)
        ).fetchone()
        key = row[0] if row else None
        owner = row[1] if row else None
    path = existing_file(media.root, key)
    if path:
        return path
    if owner:
        media.repair(owner)
    return None


def subtitle_state(media: MediaFiles, content: dict[str, Any], item: str) -> str:
    identity = subtitle_id(content)
    if identity is None:
        return 'not_requested'
    resource = next((value for value in media.publication_rows(item) if value['id'] == identity), None)
    if resource is None:
        return 'not_requested'
    if resource['status'] == 'ready':
        return 'available' if existing_file(media.root, resource.get('storage_key')) is not None else 'error'
    if resource.get('reader_job_id') is None or resource.get('reader_job_status') == 'cancelled':
        return 'not_requested'
    if resource.get('reader_code') == 'subtitles_absent' and resource.get('reader_job_status') == 'done':
        return 'unavailable'
    if resource.get('reader_job_status') in ('running', 'pending', 'blocked'):
        return 'running' if resource['reader_job_status'] == 'running' else 'pending'
    return 'error'


def add_input(media: MediaFiles, content: dict[str, Any]) -> dict[str, Any]:
    if 'youtube' not in content.get('extra', {}):
        return content
    identity = subtitle_id(content)
    if identity is None:
        return content

    inputs = current(media.db)
    owner = inputs.media_owners.get(identity) if inputs is not None else None
    if owner is None:
        row = media.db.execute('SELECT publication_id FROM media_files WHERE id=%s', (identity,)).fetchone()
        owner = row[0] if row else None
    state = subtitle_state(media, content, owner) if owner else 'not_requested'
    path = subtitle_path(media, identity) if state in ('available', 'error') else None
    if path:
        try:
            text = saved_bytes(path).decode('utf-8')
        except (OSError, UnicodeError):
            return content
        index = next(i for i, block in enumerate(content['blocks']) if block.get('media_id') == identity)
        content['blocks'].append(
            dict(type='text', role='body', text=text, source_media_id=identity, source_block_index=index)
        )
    return content
