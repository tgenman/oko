"""Card projection from common Publication, MediaFile and Job facts."""

from typing import Any

from oko.diagnostics import record_caught
from oko.storage.library import material_read, publication_links
from oko.storage.library.media import MediaFiles
from oko.storage.media_paths import existing_file
from oko.storage.snapshot import reader_now, saved_content


def _preview(media: MediaFiles, identity: str) -> str | None:
    owners = [material_read.item(media.db, identity), *publication_links.children(media.db, identity)]
    for owner in owners:
        if owner is None:
            continue
        files = {item['id']: item for item in media.publication_rows(owner['id'])}
        blocks = saved_content(owner['content']).get('blocks', [])
        for block in blocks:
            if block.get('type') == 'media':
                file = files.get(block.get('media_id'))
                image = block.get('role') in ('image', 'cover') or bool(
                    file and (file['mime_type'] or '').startswith('image/')
                )
            elif block.get('type') == 'external_media':
                file = files.get(block.get('poster_media_id'))
                image = True
            else:
                continue
            if (
                image
                and file
                and file['status'] == 'ready'
                and existing_file(media.root, file['storage_key']) is not None
            ):
                return media.url(owner['id'], file['id'])
    return None


def card(media: MediaFiles, identity: str) -> dict[str, Any] | None:
    row = material_read.item(media.db, identity)
    if row is None:
        return None
    hidden = bool(row['reader_hidden']) if 'reader_hidden' in row.keys() else row['status'] == 'filter_out'
    result: dict[str, Any] = dict(
        id=identity,
        feed_id=row['feed_id'],
        title='Материал загружается',
        published_at=row['published_at'],
        source_url=row['url'],
        loading=True,
        preview_url=None,
        hidden=hidden,
        viewed=bool(row['viewed']),
        external_attachment_kinds=[],
    )
    if 'blocks' not in row['content']:
        return result
    try:
        content = saved_content(row['content'])
        title = row['title']
        if not isinstance(title, str):
            raise ValueError('Invalid saved publication title')
        jobs = material_read.jobs(media.db, identity)
        fetch = jobs.get('fetch')
        result.update(
            title=title,
            loading=bool(
                fetch
                and (
                    fetch['status'] == 'running'
                    or fetch['status'] == 'pending'
                    and fetch['next'] <= reader_now(media.clock())
                )
            )
            or media.loading(identity),
            preview_url=_preview(media, identity),
            external_attachment_kinds=list(
                dict.fromkeys(
                    block['kind']
                    for block in content['blocks']
                    if block.get('type') == 'external_media'
                    and block.get('kind') in ('audio', 'video', 'image', 'document', 'unsupported')
                )
            ),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        record_caught('self.card')
        result.update(title='Публикация недоступна', loading=False, preview_url=None, external_attachment_kinds=[])
    return result
