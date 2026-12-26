"""Reader-facing summaries of ongoing work."""

from dataclasses import dataclass

from oko.domain.job import TELEGRAM_ONLY

_OBJECT_UNAVAILABLE = frozenset(
    {
        TELEGRAM_ONLY,
        'source_unavailable',
        'source-unavailable',
        'rss-entry-unavailable',
        'media_unavailable',
        'media-unavailable',
        'media-not-found',
    }
)


@dataclass(frozen=True)
class WorkSummary:
    kind: str
    status: str
    feed: str | None
    count: int
    error_code: str | None
    retry_at: float | None

    @property
    def requires_attention(self) -> bool:
        if self.error_code in (None, 'youtube-admission'):
            return False
        # One object its source does not serve is expected, also while Oko keeps
        # retrying it. New codes, whole sources and processing errors stay visible.
        return not (
            self.kind in ('fetch', 'download_media')
            and self.status != 'failed'
            and self.error_code in _OBJECT_UNAVAILABLE
        )
