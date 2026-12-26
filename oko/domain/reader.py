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
    recent_problem: bool

    @property
    def requires_attention(self) -> bool:
        if self.error_code in (None, 'youtube-admission'):
            return False
        # New codes, whole sources and processing errors always stay visible.
        if self.kind not in ('fetch', 'download_media') or self.error_code not in _OBJECT_UNAVAILABLE:
            return True
        # One object its source does not serve is expected. While Oko still retries it,
        # a problem of the last day may be the first sign that a whole host refuses.
        return self.status == 'failed' or self.status != 'unavailable' and self.recent_problem
