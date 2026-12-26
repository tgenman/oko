"""Storage-only snapshots needed to reconcile work after publication writes."""

from dataclasses import dataclass, field, fields
from typing import Any

from oko.domain.collection import CollectionEffects


@dataclass
class CollectionDiagnostics(CollectionEffects):
    title_only_changes: set[str] = field(default_factory=set)

    def domain_effects(self) -> CollectionEffects:
        # The Job owner retains this storage-only snapshot; the service receives
        # an independent object containing only publication/media consequences.
        return CollectionEffects(**{field.name: getattr(self, field.name) for field in fields(CollectionEffects)})
