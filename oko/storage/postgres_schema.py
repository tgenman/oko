"""Current PostgreSQL schema: the installed baseline and the releases after it."""

import hashlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode('utf-8')).hexdigest()


_SQL = Path(__file__).parent / 'postgres'

MIGRATIONS = (
    Migration(131, 'baseline', (_SQL / 'baseline.sql').read_text()),
    Migration(132, 'remove-leftovers', (_SQL / '132-remove-leftovers.sql').read_text()),
    Migration(133, 'derive-problems', (_SQL / '133-derive-problems.sql').read_text()),
    Migration(134, 'typed-history', (_SQL / '134-typed-history.sql').read_text()),
    Migration(135, 'drop-command-journal', (_SQL / '135-drop-command-journal.sql').read_text()),
    Migration(136, 'codex-only', (_SQL / '136-codex-only.sql').read_text()),
    Migration(137, 'idle-jobs', (_SQL / '137-idle-jobs.sql').read_text()),
)
