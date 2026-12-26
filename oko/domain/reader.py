"""Reader-facing summaries of ongoing work."""

from dataclasses import dataclass

from oko.domain.job import TELEGRAM_ONLY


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
        # Only known terminal outcomes for individual objects are expected.
        # Keep new codes, source-wide failures and processing errors visible.
        if self.status == 'unavailable':
            if self.kind == 'fetch':
                return self.error_code not in (
                    TELEGRAM_ONLY,
                    'source_unavailable',
                    'source-unavailable',
                    'rss-entry-unavailable',
                )
            if self.kind == 'download_media':
                return self.error_code not in (
                    'media_unavailable',
                    'media-unavailable',
                    'media-not-found',
                    'source_unavailable',
                )
        return True
