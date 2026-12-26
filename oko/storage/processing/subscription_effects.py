"""Persistence effects of feed changes within the application transaction."""

from collections.abc import Callable
from dataclasses import dataclass

from oko.processing.config import ProcessorConfig
from oko.processing.execution import CodexSettings
from oko.storage.database import Connection
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.reader_status import changed as status_changed
from oko.storage.transaction import lock_graph, require_transaction
from oko.storage.work import transitions


@dataclass(eq=False)
class SubscriptionEffects:
    db: Connection
    subscriptions: SubscriptionRepository
    processing: ProcessingState
    fault: Callable[[str], None]

    def require_transaction(self) -> None:
        if not self.db.in_transaction:
            raise RuntimeError('Subscription changes require an owning transaction')

    def lock_feed_graph(self) -> None:
        self.require_transaction()
        lock_graph(self.db)

    def checkpoint(self, name: str) -> None:
        self.require_transaction()
        self.fault(name)

    def settings_changed(self, scope: str = 'oko', owner: str = 'global') -> None:
        require_transaction(self.db)
        self.subscriptions.advance_settings(scope, owner)
        self.processing.revoke_changed_running_inputs()
        self.processing.invalidate(scope, owner)
        status_changed(self.db)
        self.processing.sync()

    def configure_processor(self, config: ProcessorConfig) -> bool:
        require_transaction(self.db)
        lock_graph(self.db)
        if self.subscriptions.processor_config() == config:
            return False
        self.subscriptions.settings.set_state('processor:llamacpp', config.model_dump_json())
        self.settings_changed()
        return True

    def configure_codex(self, config: CodexSettings) -> None:
        require_transaction(self.db)
        # Future execution choice does not invalidate inputs or cancel work.
        lock_graph(self.db)
        self.subscriptions.settings.set_state('processor:codex', config.model_dump_json())
        transitions.resume_configured(self.db)
        status_changed(self.db)
