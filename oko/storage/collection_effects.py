"""Register accepted collection effects with the Job that owns them."""

from typing import TYPE_CHECKING

from oko.domain.collection import CollectionEffects
from oko.storage.collection_diagnostics import CollectionDiagnostics

if TYPE_CHECKING:
    from oko.storage.store import Store


class CollectionEffectCapture:
    def __init__(self, store: 'Store') -> None:
        self._store = store

    def finish(self, diagnostics: CollectionDiagnostics, *, operation: str, target: str) -> CollectionEffects:
        return self._store.jobs.register_collection_capture(diagnostics, operation=operation, target=target)
