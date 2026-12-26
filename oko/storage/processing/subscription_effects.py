"""Persistence effects of feed changes within the application transaction."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from oko.processing.config import ProcessorConfig
from oko.processing.execution import CodexSettings
from oko.storage.database import Connection
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.reader_status import changed as status_changed
from oko.storage.transaction import lock_graph, require_transaction
from oko.storage.work import transitions
from oko.subscriptions.subscriptions import GLOBAL_SERVICE_SETTINGS, FeedPatch, Overrides


@dataclass(frozen=True)
class SettingsChange:
    value: dict[str, Any]
    changed: bool
    interval: float


@dataclass(eq=False)
class SubscriptionEffects:
    db: Connection
    subscriptions: SubscriptionRepository
    processing: ProcessingState
    fault: Callable[[str], None]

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

    def update_settings(self, scope: str, owner: str, patch: Overrides) -> SettingsChange:
        require_transaction(self.db)
        repository = self.subscriptions
        previous = repository.effective(scope, owner)
        value = repository.update_settings(scope, owner, patch)
        if patch.model_fields_set & {'filter_enabled', 'prompt_filters'}:
            affected_feeds = repository.feeds(
                owner if scope == 'feed' else None, folder=owner if scope == 'folder' else None
            )
            candidates = [value] + [repository.effective('feed', feed['id'], details=False) for feed in affected_feeds]
            if any(
                settings['effective']['filter_enabled']['value']
                and not settings['effective']['prompt_filters']['value'].strip()
                for settings in candidates
            ):
                raise ValueError('Для включённой фильтрации нужен непустой промпт')
        self.fault('settings_after_values')
        changed = bool(patch.model_fields_set - GLOBAL_SERVICE_SETTINGS and value != previous)
        processing_fields = {'filter_enabled', 'prompt_filters', 'theses', 'prompt_theses', 'processor'}
        if changed and patch.model_fields_set & processing_fields:
            self.settings_changed(scope, owner)
        self.fault('settings_after_invalidation')
        return SettingsChange(value, changed, repository.feed_refresh_minutes() * 60)

    def patch_feed(self, identity: str, value: FeedPatch) -> tuple[dict[str, Any], bool]:
        repository = self.subscriptions
        require_transaction(self.db)
        lock_graph(self.db)
        known = repository.feeds_with_history(identity)
        if not known:
            raise LookupError('Фид не найден')
        previous = known[0]
        result = repository.update_feed(identity, value)
        if result != previous and value.model_fields_set & {
            'folder_id',
            'new_folder',
            'importance',
            'public_ai',
            'transport',
        }:
            self.settings_changed('feed', identity)
        source_fields = value.model_fields_set - {'title', 'folder_id', 'new_folder', 'importance', 'public_ai'}
        return result, any(result.get(field) != previous.get(field) for field in source_fields)
