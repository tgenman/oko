"""Relevant publication inputs and feed rules, independent of downloaded bytes."""

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from oko.collection.contracts import ReplyPreview
from oko.domain.processing import Kind
from oko.processing.config import loopback
from oko.processing.contracts import InputSource, ProcessingError, ProcessingRequest
from oko.storage.database import Connection, expect_row
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import material_read, publication_links, youtube_media
from oko.storage.library.media import MediaFiles
from oko.storage.media_paths import existing_file
from oko.storage.snapshot import reading_value, saved_content


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def blocks(content: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        block
        for block in content.get('blocks', [])
        if block['type'] == 'quote' or block['type'] == 'text' and block['role'] == 'body'
    ]


def filtered(content: dict[str, Any], item: str, result: dict[str, Any]) -> dict[str, Any]:
    output = deepcopy(content)
    output.pop('extra', None)
    for block in output['blocks']:
        block.setdefault('source_publication_id', item)
    removed = []
    for fragment in result['removed']:
        for index, block in enumerate(output['blocks']):
            if block['type'] == 'text' and block['role'] == 'body' and fragment in block['text']:
                block['text'] = block['text'].replace(fragment, '')
                removed.append(
                    dict(
                        publication_id=block['source_publication_id'],
                        block_index=block.get('source_block_index', index),
                        text=fragment,
                    )
                )
                break
        else:
            raise ProcessingError('Фрагмент фильтра отсутствует в собственном блоке публикации')
    output.update(reason=result['reason'], removed=removed, hidden=result['hidden'])
    if result['hidden']:
        output['blocks'] = []
    return output


@dataclass(eq=False)
class ProcessingInputs:
    db: Connection
    media: MediaFiles
    subscriptions: SubscriptionRepository

    def content(self, item: str) -> dict[str, Any]:
        row = material_read.item(self.db, item)
        own = youtube_media.add_input(self.media, saved_content(row['content'], mutable=True)) if row else {}
        linked = [
            row
            for row in publication_links.children(self.db, item)
            if 'blocks' in row['content'] and row['status'] != 'pending_collection'
        ]
        if not linked:
            return own
        for block in own.get('blocks', []):
            block.setdefault('source_publication_id', item)
        for row in linked:
            for index, block in enumerate(saved_content(row['content'], mutable=True).get('blocks', [])):
                block.update(source_publication_id=row['id'], source_block_index=index)
                own.setdefault('blocks', []).append(block)
        return own

    @reading_value
    def _reading_content(self, item: str) -> dict[str, Any]:
        """Borrow an assembled input only within the synchronous read snapshot."""
        return self.content(item)

    def selected_content(self, item: str, kind: str) -> dict[str, Any]:
        selected = self.content(item)
        row = material_read.item(self.db, item) if kind == 'theses' else None
        if row and row['filtered_content'] != '{}' and self.filter_result(item)['status'] == 'done':
            selected = json.loads(row['filtered_content'])
        return selected

    def sources(self, item: str, kind: str) -> tuple['InputSource', ...]:
        selected = self.selected_content(item, kind)
        groups: dict[str, list[dict[str, Any]]] = {item: []}
        for block in blocks(selected):
            groups.setdefault(block.get('source_publication_id', item), []).append(block)
        result = []
        for identity, parts in groups.items():
            record = expect_row(material_read.item(self.db, identity))
            text = '\n\n'.join(part['text'] for part in parts if part['type'] == 'text')
            quotes = [part for part in parts if part['type'] == 'quote']
            quote = (
                ReplyPreview(
                    text='\n\n'.join(part['text'] for part in quotes),
                    author=quotes[0].get('author'),
                    source_url=quotes[0].get('source_url'),
                )
                if quotes
                else None
            )
            result.append(
                InputSource(
                    id=identity,
                    version=digest(parts),
                    url=record['url'],
                    title=record['title'],
                    text=text,
                    published=record['published_at'] or 0.0,
                    reply_preview=quote,
                )
            )
        return tuple(result)

    def awaiting_input(self, item: str, content: dict[str, Any]) -> bool:
        if 'youtube' not in content.get('extra', {}):
            return False
        state = youtube_media.subtitle_state(self.media, content, item)
        if state == 'not_requested':
            row = material_read.item(self.db, item)
            return bool(row and row['feed_id'] and self.subscriptions.youtube_theses(row['feed_id']))
        return state not in ('available', 'unavailable')

    def awaiting_linked_input(self, item: str) -> bool:
        return any(
            'blocks' not in row['content'] or row['status'] == 'pending_collection'
            for row in publication_links.children(self.db, item)
        )

    @reading_value
    def processing_feed(self, item: str) -> str:
        row = material_read.item(self.db, item)
        if row is None:
            raise ValueError('Publication not found')
        return str(row['feed_id']) if row['feed_id'] is not None else self.media.item_feed(item)

    def can_start(self, item: str, feed: str) -> bool:
        rules = self.live_settings(item, feed)
        processor = rules['values']['processor']
        if processor == 'codex':
            return bool(rules['public_ai'] and self.subscriptions.codex_config())

        config = self.subscriptions.processor_config()
        return bool(
            config
            and processor in ('llamacpp', 'llamacpp:' + config.model)
            and (config.local_execution and loopback(config.endpoint) or rules['public_ai'])
        )

    @reading_value
    def live_settings(self, item: str, feed: str | None = None) -> dict[str, Any]:
        feed = feed or self.processing_feed(item)
        current = self.subscriptions.effective('feed', feed, details=False)
        allowed = current['feed']['public_ai']
        inputs = material_read.current(self.db)
        owners = (
            inputs.owners[item]
            if inputs is not None and item in inputs.owners
            else {
                row[0]
                for row in self.db.execute(
                    'SELECT DISTINCT m . feed_id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m WHERE m.id = %s OR m.id IN ( SELECT target_publication_id FROM publication_links WHERE source_publication_id = %s )',
                    (item, item),
                )
            }
        )
        for owner in owners:
            allowed = allowed and self.subscriptions.effective('feed', owner, details=False)['feed']['public_ai']
        rules = dict(
            feed_id=feed,
            public_ai=allowed,
            importance=current['feed']['importance'],
            values={
                key: value['value']
                for key, value in current['effective'].items()
                if key in ('prompt_filters', 'theses', 'prompt_theses', 'processor')
            },
        )
        return rules

    @reading_value
    def stage_enabled(self, item: str, kind: str) -> bool:
        row = material_read.item(self.db, item)
        if row is None or row['feed_id'] is None:
            return False
        values = self.subscriptions.effective('feed', self.processing_feed(item), details=False)['effective']
        if kind == 'filter':
            return bool(values['filter_enabled']['value'] and values['prompt_filters']['value'].strip())
        if kind == 'theses':
            return bool(values['theses']['value'])
        raise ValueError('Unknown processing stage')

    @reading_value
    def input_hash(self, item: str, kind: str) -> str | None:
        row = material_read.item(self.db, item)
        if not row or row['feed_id'] is None or row['status'] == 'pending_collection' or 'blocks' not in row['content']:
            return None
        feed = self.processing_feed(item)
        current = self.subscriptions.effective('feed', feed, details=False)
        values = {key: value['value'] for key, value in current['effective'].items()}
        youtube = row['platform'] == 'youtube'
        if kind == 'filter' and not values['prompt_filters'].strip():
            return None
        selected_content = (
            youtube_media.add_input(self.media, saved_content(row['content'], mutable=True))
            if youtube
            else self._reading_content(item)
        )
        if (
            youtube
            and youtube_media.subtitle_state(self.media, selected_content, item) == 'available'
            and not youtube_media.subtitle_path(self.media, youtube_media.subtitle_id(selected_content))
        ):
            return None
        if self.awaiting_input(item, selected_content) or self.awaiting_linked_input(item):
            return None
        if kind == 'theses':
            filtered = self.filter_result(item)
            if filtered['status'] not in ('off', 'done') or filtered['hidden']:
                return None
        return self.stage_input_hash(item, kind)

    def stage_input_hash(self, item: str, kind: str) -> str:
        """SHA-256 of canonical UTF-8 JSON: ordered sources with their model-visible facts."""
        return digest([source.model_dump(mode='json') for source in self.sources(item, kind)])

    def request(self, item: str, kind: Kind) -> tuple[ProcessingRequest, str, bool] | None:
        signature = self.input_hash(item, kind)
        row = self.db.execute(
            "SELECT input_snapshot->>'input_hash' FROM jobs WHERE kind=%s AND item=%s", (kind, item)
        ).fetchone()
        if not signature or not row or row[0] != signature:
            return None
        settings = self.live_settings(item)
        values = settings['values']
        request = ProcessingRequest(
            operation=kind,
            sources=self.sources(item, kind),
            prompt=values['prompt_filters' if kind == 'filter' else 'prompt_theses'],
            processor=values['processor'],
            generation=0,
        )
        return request, signature, settings['public_ai']

    def revision(self, item: str) -> str:
        """Fingerprint the source facts, independently of processing settings."""
        root = material_read.item(self.db, item)
        if root is None:
            return digest(None)
        selected = self._reading_content(item)
        sources = [root, *publication_links.children(self.db, item)]
        identities = [
            dict(id=row['id'], url=row['url'], title=row['title'], published_at=row['published_at']) for row in sources
        ]
        return digest(dict(sources=identities, blocks=blocks(selected)))

    def mark_stale(self, item: str, feed: str, metadata: dict[str, Any]) -> None:
        """Mark saved processing results against current source and prompt rules."""
        effective = self.subscriptions.effective('feed', feed, details=False)['effective']
        for section, kind, setting in (('filter', 'filter', 'prompt_filters'), ('summary', 'theses', 'prompt_theses')):
            result = metadata.get(section)
            if not isinstance(result, dict):
                continue
            source_hash = self.input_hash(item, kind)
            result['stale'] = bool(
                result.get('preserve_stale')
                or result.get('source_url_stale')
                or result.get('source_title_stale')
                or result.get('prompt') is not None
                and result['prompt'] != effective[setting]['value']
                or source_hash is not None
                and result.get('input_hash') is not None
                and result['input_hash'] != source_hash
            )

    def repair_missing_subtitles(self, item: str) -> None:
        """Retain read-time recovery when restoring a viewed publication."""

        rows = self.db.execute(
            """SELECT p.id,p.content FROM publications p WHERE p.id=%s
            UNION ALL SELECT p.id,p.content FROM publication_links l
            JOIN publications p ON p.id=l.target_publication_id WHERE l.source_publication_id=%s""",
            (item, item),
        ).fetchall()
        owners = {row['id']: saved_content(row['content']) for row in rows}
        media = {
            row['id']: row
            for row in self.db.execute(
                'SELECT id,status,storage_key FROM media_files WHERE publication_id=ANY(%s)', (list(owners),)
            )
        }
        for owner, document in owners.items():
            for block in document.get('blocks', []):
                file = (
                    media.get(block.get('media_id'))
                    if block.get('type') == 'media' and block.get('role') == 'subtitles'
                    else None
                )
                if file and file['status'] == 'ready' and existing_file(self.media.root, file['storage_key']) is None:
                    self.media.repair(owner)

    @reading_value
    def filter_result(self, item: str) -> dict[str, Any]:
        row = material_read.item(self.db, item)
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
        if not self.input_hash(item, 'filter'):
            return dict(status='off', hidden=False, reason='', removed=[])
        job = material_read.jobs(self.db, item).get('filter')
        enabled = self.stage_enabled(item, 'filter')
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
