"""Bind reader queries to their focused repository dependencies."""

from oko.execution import Execution
from oko.services.queries import ReadingQueries


def reader_queries(execution: Execution, *, retained: bool = False) -> ReadingQueries:
    storage = execution.retained_store if retained else execution.require_store
    return ReadingQueries(
        access=lambda: storage().db.access_lock,
        facts=lambda: storage().facts,
        subscriptions=lambda: storage().subscriptions,
        reading=lambda: storage().reading,
        media=lambda: storage().media,
        versions=lambda: storage().read_versions,
    )
