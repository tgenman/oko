"""Job mutations and status freshness share the caller's transaction."""

from collections.abc import Mapping, Sequence
from typing import Any

from oko.storage.database import Cursor, Database
from oko.storage.reader_status import changed as status_changed


def execute(db: Database, query: str, parameters: Sequence[Any] | Mapping[str, Any] = ()) -> Cursor:
    cursor = db.execute(query, parameters)
    if cursor.rowcount:
        status_changed(db)
    return cursor


# A Job describes a present obstacle; the partial index jobs_problems has the same condition.
IS_PROBLEM = """(jobs.status IN ('failed','unavailable')
    OR (jobs.status IN ('pending','running','blocked') AND (jobs.reason_code IS NOT NULL OR jobs.reason_message IS NOT NULL))
    OR (jobs.kind='fetch' AND jobs.status='done' AND jobs.reason_code IS NOT NULL AND jobs.reason_message IS NOT NULL))"""


def problem_since(code: str = '%s::text') -> str:
    """The value of `problem_since` in the statement that saves a reason.

    A repeated cause keeps its start. Any write that clears the reason ends the
    episode, so the next failure starts anew even with the same code.
    """
    now = "nullif(current_setting('oko.wall',true),'')::double precision"
    return (
        f'CASE WHEN (jobs.reason_message IS NOT NULL OR jobs.reason_code IS NOT NULL) AND jobs.reason_code IS NOT DISTINCT FROM {code} '
        f'THEN coalesce(jobs.problem_since,{now}) ELSE {now} END'
    )
