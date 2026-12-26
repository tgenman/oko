"""Collection facts and writes under the shared storage lock."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from oko.collection.adapters import ExternalKey, ExternalReference, Platform, PublicationContent
from oko.collection.contracts import SourceError
from oko.collection.sources import SourceSettings, TelegramAccess
from oko.domain.collection import CollectionEffects
from oko.services.access import repository_access
from oko.storage.database import Connection
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import memberships, publication_links
from oko.storage.library.media import MediaFiles
from oko.storage.processing.collected_publication import CollectedPublicationRepository
from oko.storage.processing.processing_input import digest
from oko.storage.processing.reading_mutations import ReadingMutations
from oko.storage.snapshot import saved_content
from oko.storage.work.youtube import YouTubeAccess


@dataclass(frozen=True)
class SourceConfiguration:
    revision: int
    settings: list[SourceSettings]
    dependencies: list[str]


@dataclass(eq=False)
class CollectionRepository:
    db: Connection
    subscriptions: SubscriptionRepository
    collected_publication: CollectedPublicationRepository
    media: MediaFiles
    mutations: ReadingMutations
    youtube: YouTubeAccess

    def __post_init__(self) -> None:
        self._access: Callable[[], AbstractContextManager[Any]] = lambda: self.db.access_lock

    @repository_access
    def collected_content(self, item: str, value: PublicationContent) -> tuple[SourceError | None, CollectionEffects]:
        return self.collected_publication.accept_content(item, value)

    @repository_access
    def current(self, item: str, revision: str) -> bool:
        return self.unviewed(item) and self.revision(item) == revision

    def _require_transaction(self) -> None:
        if not self.db.in_transaction:
            raise RuntimeError('Collection source changes require an owning transaction')

    @repository_access
    def feed_status(self, /, feed: str, **state: Any) -> None:
        self.subscriptions.feed_status(feed, **state)

    @repository_access
    def telegram_http_delay(self) -> float:
        return float(self.subscriptions.telegram_http_settings()['value'])

    @repository_access
    def source_revision(self) -> int:
        return self.subscriptions.source_revision()

    @repository_access
    def configuration(self) -> SourceConfiguration:
        feeds = self.subscriptions.feeds(include_deleted=True)
        selections = self.subscriptions.history.selections([feed['id'] for feed in feeds])
        bindings = self.subscriptions.telegram.bindings()
        settings = []
        dependencies = []
        self.subscriptions.sync_feeds([feed['id'] for feed in feeds])
        for feed in feeds:
            binding = bindings.get(feed['id'])
            access = None
            if binding and binding['kind'] == 'web':
                access = TelegramAccess('web', binding.get('username', feed.get('telegram_username')))
            if feed['transport'] is not None or binding and binding['kind'] == 'web':
                dependencies.append(feed['id'])
            settings.append(
                SourceSettings(
                    feed['id'],
                    feed['transport'],
                    (feed['original_urls'] or [''])[0],
                    selections.get(feed['id']),
                    access,
                    self.subscriptions.youtube_theses(feed['id']) if feed['transport'] == 'youtube' else False,
                )
            )
        return SourceConfiguration(
            self.subscriptions.source_revision(),
            settings,
            dependencies,
        )

    @repository_access
    def binding(self, feed: str) -> dict[str, Any] | None:
        return self.subscriptions.telegram.binding(feed)

    @repository_access
    def refresh_identity(self, feed: str, info: dict[str, Any]) -> None:
        self._require_transaction()
        self.subscriptions.telegram.refresh(feed, info)

    @repository_access
    def cursor(self, feed: str) -> str | None:
        return self.subscriptions.cursor(feed)

    @repository_access
    def discovery_wait(self, feed: str, label: str, retry_at: float | None) -> None:
        self._require_transaction()
        self.subscriptions.history.discovery_state(
            feed, dict(history_waiting=True, history_error=label, history_retry_at=retry_at)
        )

    @repository_access
    def caption_ready(self) -> float:
        return self.youtube.ready_at()

    @repository_access
    def caption_config(self) -> dict[str, str]:
        return self.youtube.config()

    @repository_access
    def caption_started(self, wall: float) -> None:
        self._require_transaction()
        self.youtube.start(wall)

    @repository_access
    def caption_blocked(self, wall: float, delay: float) -> None:
        self._require_transaction()
        self.youtube.blocked(wall, delay)

    @repository_access
    def caption_completed(self) -> None:
        self._require_transaction()
        self.youtube.completed()

    @repository_access
    def startup(self, injected: bool, source_feed: str) -> float:
        if injected:
            self.subscriptions.check_owner('feed', source_feed)
        return self.subscriptions.feed_refresh_minutes() * 60

    @repository_access
    def revision(self, item: str) -> str:
        """Capture relevant input at admission without storing a duplicate hash."""

        row = self.db.execute(
            f"""SELECT i.platform,i.external_id,i.url,
            COALESCE(i.content #> '{{extra,telegram,members}}','[]'::jsonb)::text AS members,
            i.feed_id AS feed_id,f.adapter,i.title,i.content FROM publications i
            LEFT JOIN feeds f ON f.id=i.feed_id WHERE i.id=%s""",
            (item,),
        ).fetchone()
        if row is None:
            return digest(None)
        content = saved_content(row['content'])
        blocks = []
        for block in content.get('blocks', []):
            if block.get('type') == 'media':
                blocks.append(
                    {key: value for key, value in block.items() if key not in ('source_url', 'publication_url')}
                )
            else:
                blocks.append(block)
        return digest(
            [
                row['platform'],
                row['external_id'],
                row['url'],
                row['members'],
                row['feed_id'],
                row['adapter'],
                row['title'],
                blocks,
            ]
        )

    @repository_access
    def unviewed(self, item: str) -> bool:
        return memberships.exists(self.db, item)

    @repository_access
    def saved_reference(self, reference: ExternalReference) -> bool:
        row = self.db.execute(
            'SELECT content FROM publications WHERE platform=%s AND external_id=%s AND url=%s',
            (reference.key.platform.value, reference.key.external_id, reference.url),
        ).fetchone()
        return bool(row and 'blocks' in row['content'])

    @repository_access
    def feedless(self, item: str) -> bool:
        return publication_links.feedless(self.db, item)

    @repository_access
    def reference(self, item: str) -> ExternalReference | None:
        row = self.db.execute('SELECT platform,external_id,url FROM publications WHERE id=%s', (item,)).fetchone()
        return (
            ExternalReference(ExternalKey(Platform(row['platform']), row['external_id']), row['url']) if row else None
        )

    @repository_access
    def feed(self, item: str) -> str:
        return self.media.item_feed(item)

    @repository_access
    def viewed(self, item: str) -> None:
        if not self.db.in_transaction:
            raise RuntimeError('Collection changes require an owning transaction')
        self.mutations.viewed(item)
