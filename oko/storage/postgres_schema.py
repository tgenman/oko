"""Current PostgreSQL schema: the installed baseline and the releases after it."""

from pathlib import Path

from oko.storage.postgres_migrations import Migration

_SQL = Path(__file__).parent / 'postgres'

MIGRATIONS = (
    Migration(131, 'baseline', (_SQL / 'baseline.sql').read_text()),
    Migration(132, 'remove-leftovers', (_SQL / '132-remove-leftovers.sql').read_text()),
    Migration(133, 'derive-problems', (_SQL / '133-derive-problems.sql').read_text()),
    Migration(134, 'typed-history', (_SQL / '134-typed-history.sql').read_text()),
    Migration(135, 'drop-command-journal', (_SQL / '135-drop-command-journal.sql').read_text()),
)
