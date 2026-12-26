"""Bind processing service capabilities to the current storage instance."""

from oko.execution import Execution
from oko.services.processing import ProcessingService
from oko.storage.snapshot import reading_snapshot


def processing_service(execution: Execution) -> ProcessingService:
    storage = execution.require_store
    return ProcessingService(
        access=lambda: storage().db.access_lock,
        repository=lambda: storage().results,
        snapshot=reading_snapshot,
    )
