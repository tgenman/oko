"""Apply collected consequences without exposing storage to domain services."""

from oko.domain.collection import CollectionEffects
from oko.domain.job import Job
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.processing.scheduling import Scheduling


class CollectionApplication:
    def __init__(self, jobs: Scheduling, processing: ProcessingState) -> None:
        self.jobs, self.processing = jobs, processing

    def apply(self, effects: CollectionEffects, *, job: Job) -> None:
        try:
            state = self.jobs.queue.begin_collection_effects(effects, job)
            for identity, (code, message) in effects.unavailable_media.items():
                self.jobs.collection_jobs.mark_media_unavailable(identity, code, message)
            for item in effects.source_url_changes:
                self.processing.invalidate_source_metadata_inputs(item)
            for item, preserve in effects.source_title_changes.items():
                self.processing.invalidate_source_metadata_inputs(item, title=True, preserve_cancelled=preserve)
            for item, preserve in effects.parent_notifications.items():
                self.processing.notify_parents(item, preserve_cancelled=preserve)
            self.jobs.schedule_collection_effects(effects, state)
            for item in sorted(effects.processing_items):
                self.processing.reconcile_accepted_item(item)
            if effects.sync_processing:
                self.processing.sync()
            for item in sorted(effects.refresh_status):
                self.processing.results.status(item)
            self.jobs.queue.complete_collection_effects(effects, state)
        except BaseException:
            self.jobs.queue.reject_collection_effects()
            raise
