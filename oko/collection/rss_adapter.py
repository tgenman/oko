"""RSS records are publications; an article URL is a direct linked publication."""

from datetime import datetime, timezone
from dataclasses import replace
import json
from typing import Any, BinaryIO

from bs4 import BeautifulSoup
import httpx

from oko.collection.adapter_errors import failure
from oko.collection.adapters import (
    AdapterException,
    AdapterErrorKind,
    AdapterIssue,
    DiscoveryPage,
    ExternalKey,
    ExternalReference,
    FeedMetadata,
    MediaReference,
    Platform,
    PublicationContent,
    PublicationMetadata,
)
from oko.collection.contracts import SourceError
from oko.collection.rss import entries, feed_description, feed_title, normalized, Entry
from oko.collection.rss_history import continuation_links
from oko.collection.telegram.media import Downloader
from oko.collection.web_adapter import reference, _Content


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def publication_reference(feed: str, identity: str, url: str) -> ExternalReference:
    feed = normalized(feed)
    if not identity:
        raise ValueError('RSS publication identity must not be empty')
    return ExternalReference(ExternalKey(Platform.rss, _encode([feed, identity])), url or feed)


class RSSAdapter:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.downloader = Downloader(transport)
        self._windows: dict[str, tuple[list[Entry], list[AdapterIssue]]] = {}
        self.descriptions: dict[str, str | None] = {}

    async def _read(self, url: str) -> tuple[bytes, str]:
        try:
            async with self.downloader.open(url, purpose='feed') as response:
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 4_000_000:
                        raise SourceError('Превышен размер RSS', retryable=False)
                return bytes(raw), str(response.url)
        except SourceError as error:
            if error.code == 'media-unavailable':
                error.label, error.code = 'Не удалось загрузить RSS', 'rss-unavailable'
            raise failure(error, scope='rss:' + url) from error

    async def _window(
        self, url: str, *, archives: bool = True, wanted: set[str] | None = None, before: tuple[str, int] | None = None
    ) -> tuple[bytes, list[Entry], list[AdapterIssue]]:
        pending = [url]
        visited: set[str] = set()
        batch: dict[str, Entry] = {}
        issues: list[AdapterIssue] = []
        first = b''
        try:
            while pending:
                current = pending.pop(0)
                if current in visited:
                    continue
                if len(visited) >= 1000:
                    issues.append(
                        AdapterIssue('rss-page-limit', 'Достигнут предел 1000 страниц RSS', AdapterErrorKind.notice)
                    )
                    break
                raw, base = await self._read(current)
                if not visited:
                    first = raw
                    self.descriptions[url] = feed_description(raw)
                visited.add(current)
                visited.add(base)
                diagnostics: list[str] = []
                for entry in entries(raw, base, strict=True, diagnostics=diagnostics):
                    prior = batch.get(entry.id)
                    if prior is not None and prior != entry:
                        raise SourceError(
                            'Разные записи RSS имеют один внешний ID', code='rss-identity-conflict', retryable=False
                        )
                    batch[entry.id] = entry
                issues.extend(
                    AdapterIssue(
                        code,
                        'Запись RSS без внешнего ключа пропущена'
                        if code == 'rss-missing-key'
                        else 'Неверная ссылка RSS; анонс сохранён',
                        AdapterErrorKind.notice,
                    )
                    for code in diagnostics
                )
                if not archives or wanted is not None and wanted <= batch.keys():
                    break
                if before and before[0] in batch:
                    positions = list(batch)
                    if len(positions) - positions.index(before[0]) - 1 >= before[1]:
                        break
                try:
                    links = continuation_links(raw, base)
                except (SourceError, ValueError) as error:
                    issues.append(
                        AdapterIssue(
                            'rss-history-request-failed',
                            error.label if isinstance(error, SourceError) else 'Неверная ссылка продолжения RSS',
                            AdapterErrorKind.notice,
                        )
                    )
                    break
                if any(len(targets) > 1 for targets in links.values()):
                    issues.append(
                        AdapterIssue(
                            'rss-history-ambiguous', 'Несколько ссылок продолжения RSS', AdapterErrorKind.notice
                        )
                    )
                    break
                if any(target in visited for target in links['next']):
                    issues.append(
                        AdapterIssue('rss-history-cycle', 'Повторная ссылка в истории RSS', AdapterErrorKind.notice)
                    )
                following = [target for target in links['next'] if target not in visited and target not in pending]
                pending = following + pending
                pending.extend(
                    target for target in links['prev-archive'] if target not in visited and target not in pending
                )
            values = list(batch.values())
            dates = [entry.published for entry in values]
            if any(not entry.published_known for entry in values) or dates != sorted(dates, reverse=True):
                from oko.collection.rss_history import ORDER_WARNING

                issues.append(AdapterIssue('rss-order-uncertain', ORDER_WARNING, AdapterErrorKind.notice))
            return first, values, issues
        except (SourceError, ValueError) as error:
            issue = (
                error
                if isinstance(error, SourceError)
                else SourceError('Некорректные данные RSS', code='rss-invalid-data', retryable=False)
            )
            raise failure(issue, scope='rss:' + url) from error

    @staticmethod
    def _state(feed: ExternalReference, cursor: str) -> dict[str, Any]:
        try:
            state = json.loads(cursor) if cursor else dict(feed=feed.url, keys=[], position=0, done=True)
            if (
                feed.key != ExternalKey(Platform.rss, normalized(feed.url))
                or not isinstance(state, dict)
                or state.get('feed') != feed.url
                or not isinstance(state.get('keys'), list)
                or not all(isinstance(key, str) and key for key in state['keys'])
                or len(set(state['keys'])) != len(state['keys'])
                or type(state.get('position')) is not int
                or not 0 <= state['position'] <= len(state['keys'])
                or type(state.get('done')) is not bool
            ):
                raise ValueError('cursor')
            return state
        except (ValueError, TypeError, SourceError) as error:
            raise AdapterException(
                AdapterIssue('invalid-cursor', 'Недопустимый курсор RSS', AdapterErrorKind.permanent)
            ) from error

    @staticmethod
    def _parsed_value(feed: str, entry: Entry) -> PublicationContent:
        pub = entry
        # A record without a permalink opens its real feed; this is not an article link.
        metadata = RSSAdapter._metadata(feed, entry)
        content = _Content(pub.url or feed)
        soup = BeautifulSoup(entry.excerpt, 'html.parser')
        for child in soup.children:
            content.walk(child)
        content.flush()
        for media in entry.media:
            media = replace(media, publication_url=metadata.reference.url)
            content.media.append(media)
            kind = (media.mime_type or '').split('/', 1)[0]
            content.blocks.append(
                dict(
                    type='media',
                    ref={'$media': media.key},
                    role=kind if kind in ('image', 'video', 'audio') else 'attachment',
                )
            )
        linked = (reference(pub.url),) if pub.url else ()
        return PublicationContent(metadata, {'blocks': content.blocks, 'extra': {}}, tuple(content.media), linked)

    @staticmethod
    def _metadata(feed: str, entry: Entry) -> PublicationMetadata:
        pub = entry
        return PublicationMetadata(
            publication_reference(feed, pub.id, pub.url),
            entry.title,
            datetime.fromtimestamp(pub.published, timezone.utc) if pub.published_known else None,
        )

    @staticmethod
    def _value(feed: str, entry: Entry) -> PublicationContent:
        try:
            return RSSAdapter._parsed_value(feed, entry)
        except SourceError as error:
            raise failure(error, RSSAdapter._metadata(feed, entry).reference, scope='rss:' + feed) from error

    async def resolve_feed(self, url: str) -> FeedMetadata:
        try:
            url = normalized(url)
            raw, batch, issues = await self._window(url, archives=False)
            self._windows[url] = (batch, issues)
            return FeedMetadata(
                ExternalReference(ExternalKey(Platform.rss, url), url),
                feed_title(raw),
                feed_description(raw) or '',
                _encode(
                    {
                        'feed': url,
                        'keys': [e.id for e in reversed(batch)],
                        'position': max(0, len(batch) - 1),
                        'done': False,
                    }
                ),
            )
        except SourceError as error:
            raise failure(error, scope='rss:' + url) from error

    async def cursor_before(self, feed: ExternalReference, cursor: str, offset: int) -> str:
        state = self._state(feed, cursor)
        if offset < 0:
            raise ValueError('offset must be non-negative')
        if not state['keys']:
            _, batch, issues = await self._window(feed.url)
            self._windows[feed.url] = (batch, issues)
            state['keys'] = [entry.id for entry in reversed(batch)]
            state['position'] = max(0, len(batch) - 1)
        if offset > state['position'] and state['keys']:
            position = min(state['position'], len(state['keys']) - 1)
            anchor = state['keys'][position]
            _, batch, issues = await self._window(feed.url, before=(anchor, offset - (state['position'] - position)))
            self._windows[feed.url] = (batch, issues)
            upper = state['keys'][-1]
            upper_entry = next((entry for entry in batch if entry.id == upper), None)
            if upper_entry and upper_entry.published_known:
                batch = [
                    entry
                    for entry in batch
                    if entry.id in state['keys']
                    or not entry.published_known
                    or entry.published <= upper_entry.published
                ]
                self._windows[feed.url] = (batch, issues)
            keys = [entry.id for entry in reversed(batch)]
            if anchor in keys and upper in keys:
                state['position'] = keys.index(anchor) + (state['position'] - position)
                state['keys'] = keys[: keys.index(upper) + 1]
        state['shortfall'] = max(0, offset - state['position'])
        state['position'] = max(0, state['position'] - offset)
        return _encode(state)

    async def discover(self, feed: ExternalReference, cursor: str, limit: int) -> DiscoveryPage:
        state = self._state(feed, cursor)
        if limit <= 0:
            raise ValueError('limit must be positive')
        wanted = set(state['keys'][state['position'] : state['position'] + limit])
        cached = self._windows.get(feed.url)
        if not state['done'] and cached is not None and wanted <= {entry.id for entry in cached[0]}:
            entries_, previous_issues = cached
            issues = list(previous_issues)
        else:
            _, entries_, issues = await self._window(
                feed.url, archives=not state['done'], wanted=wanted if not state['done'] else None
            )
            self._windows[feed.url] = (entries_, issues)
        batch = {e.id: e for e in entries_}
        if state['done']:
            state = {'feed': feed.url, 'keys': list(reversed(batch)), 'position': 0, 'done': False}
        keys = state['keys'][state['position'] : state['position'] + limit]
        publications = []
        for key in keys:
            if key not in batch:
                continue
            try:
                publications.append(self._value(feed.url, batch[key]))
            except AdapterException as error:
                publications.append(
                    PublicationContent(self._metadata(feed.url, batch[key]), needs_fetch=True, issues=(error.issue,))
                )
        values = tuple(publications)
        if any(key not in batch for key in keys):
            issues.append(
                AdapterIssue(
                    'rss-window-changed', 'Часть записей исчезла из доступного окна RSS', AdapterErrorKind.notice
                )
            )
        state['position'] += len(keys)
        state['done'] = state['position'] >= len(state['keys'])
        if state.pop('shortfall', 0):
            issues.append(
                AdapterIssue('history-shortfall', 'Доступно меньше публикаций, чем запрошено', AdapterErrorKind.notice)
            )
        return DiscoveryPage(values, _encode(state), not state['done'], tuple(issues))

    async def fetch(self, publication: ExternalReference) -> PublicationContent:
        try:
            key = json.loads(publication.key.external_id)
            if (
                publication.key.platform != Platform.rss
                or not isinstance(key, list)
                or len(key) != 2
                or not all(isinstance(part, str) and part for part in key)
                or normalized(key[0]) != key[0]
            ):
                raise ValueError('reference')
            feed, identity = key
        except (ValueError, TypeError, SourceError) as error:
            raise AdapterException(
                AdapterIssue(
                    'invalid-reference', 'Недопустимый внешний ключ RSS', AdapterErrorKind.permanent, publication
                )
            ) from error
        _, batch, _ = await self._window(feed, wanted={identity})
        match = next((e for e in batch if e.id == identity), None)
        if match is None:
            raise AdapterException(
                AdapterIssue(
                    'rss-entry-unavailable',
                    'Запись отсутствует в доступном RSS',
                    AdapterErrorKind.unavailable,
                    publication,
                )
            )
        return self._value(feed, match)

    async def download_media(
        self, publication: ExternalReference, media: MediaReference, output: BinaryIO
    ) -> MediaReference:
        try:
            return await self.downloader.write_media(media, output, allow_empty=media.key.startswith('rss:enclosure:'))
        except SourceError as error:
            raise failure(error, publication, media.key, scope='rss:' + publication.key.external_id) from error
