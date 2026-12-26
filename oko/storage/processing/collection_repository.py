"""Collection facts and writes under the shared storage lock."""

from dataclasses import dataclass

from oko.collection.adapters import ExternalKey, ExternalReference, Platform
from oko.collection.sources import SourceSettings, TelegramAccess
from oko.storage.database import Connection
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import memberships
from oko.storage.processing.processing_input import digest
from oko.storage.snapshot import saved_content


@dataclass(frozen=True)
class SourceConfiguration:
    revision: int
    settings: list[SourceSettings]
    dependencies: list[str]


@dataclass(eq=False)
class CollectionRepository:
    db: Connection
    subscriptions: SubscriptionRepository

    def current(self, item: str, revision: str) -> bool:
        return memberships.exists(self.db, item) and self.revision(item) == revision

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

    def startup(self, injected: bool, source_feed: str) -> float:
        if injected:
            self.subscriptions.check_owner('feed', source_feed)
        return self.subscriptions.feed_refresh_minutes() * 60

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

    def saved_reference(self, reference: ExternalReference) -> bool:
        row = self.db.execute(
            'SELECT content FROM publications WHERE platform=%s AND external_id=%s AND url=%s',
            (reference.key.platform.value, reference.key.external_id, reference.url),
        ).fetchone()
        return bool(row and 'blocks' in row['content'])

    def reference(self, item: str) -> ExternalReference | None:
        row = self.db.execute('SELECT platform,external_id,url FROM publications WHERE id=%s', (item,)).fetchone()
        return (
            ExternalReference(ExternalKey(Platform(row['platform']), row['external_id']), row['url']) if row else None
        )
