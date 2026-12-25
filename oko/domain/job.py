"""Persisted attempt identity; no repository dependencies."""

from dataclasses import dataclass

# Telegram shows the post only in its app. The Job stays unavailable and can be
# retried manually, but it is an expected outcome rather than a reported problem.
TELEGRAM_ONLY = 'post-web-unavailable'


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    item: str
    generation: int
