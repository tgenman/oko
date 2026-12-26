import time
from collections.abc import Callable
from pathlib import Path

from oko.storage.database import Connection
from oko.storage.feeds.collection_jobs import CollectionJobs
from oko.storage.feeds.collection_status import CollectionStatus
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library.media import MediaFiles
from oko.storage.library.preparation import Preparation
from oko.storage.library.publication_files import PublicationFiles
from oko.storage.library.reader_versions import ReaderVersions
from oko.storage.postgres_connection import PostgresConnection
from oko.storage.processing.collected_publication import CollectedPublicationRepository
from oko.storage.processing.collection_repository import CollectionRepository
from oko.storage.processing.discovery import DiscoveryRepository
from oko.storage.processing.media_acceptance import MediaAcceptance
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.processing.processing_input import ProcessingInputs
from oko.storage.processing.processing_state import ProcessingRepository
from oko.storage.processing.publications import Publications
from oko.storage.processing.reading_mutations import ReadingMutations
from oko.storage.processing.recovery import Recovery
from oko.storage.processing.scheduling import Scheduling
from oko.storage.processing.subscription_effects import SubscriptionEffects
from oko.storage.processing.summary_results import SummaryResults
from oko.storage.reading.composition import ReadingComposition
from oko.storage.reading.problems import Problems
from oko.storage.reading.reader_facts import ReaderFacts
from oko.storage.transaction import transaction
from oko.storage.work.job_repository import JobRepository
from oko.storage.work.source_waits import SourceWaits
from oko.storage.work.youtube import YouTubeAccess


class Store:
    """One open connection and its repositories for the reader lifetime."""

    def __init__(
        self,
        root: Path,
        fault: Callable[[str], None],
        *,
        wall_clock: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
        database_url: str | None = None,
        defer_recovery: bool = False,
    ) -> None:
        self.root, self.fault = root, fault
        self.wall_clock = wall_clock
        self.clock = clock
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db: Connection
        try:
            if database_url is None:
                raise ValueError('PostgreSQL connection is required')
            self.db = PostgresConnection(database_url, clock=clock, wall_clock=wall_clock)
            self.db.claim_store()
            self.queue = JobRepository(self.db, wall_clock, clock, fault)
            self.subscriptions = SubscriptionRepository(self.db, self.queue, wall_clock=wall_clock)
            self.source_waits = SourceWaits(self.db)
            self.collection_status = CollectionStatus(self.db, wall_clock)
            self.youtube = YouTubeAccess(self.db, self.root)
            self.media = MediaFiles(self.db, self.root, self.clock, self.fault)
            self.reading = ReadingComposition(self.db, self.subscriptions)
            self.problems = Problems(self.db, self.subscriptions, self.youtube)
            self.inputs = ProcessingInputs(self.db, self.media, self.subscriptions)
            self.theses = SummaryResults(self.db)
            self.results = ProcessingRepository(self.db, self.inputs, self.theses, self.wall_clock)
            self.collection_jobs = CollectionJobs(self.db, self.queue, self.subscriptions, self.media)
            self.processing = ProcessingState(self.db, self.results, self.collection_jobs, self.media)
            self.publications = Publications(
                self.db, self.inputs, Preparation(self.db, self.media), self.processing, self.wall_clock
            )
            self.jobs = Scheduling(self.db, self.inputs, self.queue, self.processing, self.collection_jobs)
            self.effects = SubscriptionEffects(self.db, self.subscriptions, self.processing, self.fault)
            self.publication_files = PublicationFiles(root, self.media.active_paths, fault)
            for name in ('content', 'staging'):
                (root / name).mkdir(exist_ok=True)
            self.collection_jobs.restart()
            self.media.recover_files()
            self.read_versions = ReaderVersions(self.db, clock, wall_clock)
            self.mutations = ReadingMutations(
                self.db, self.inputs, self.subscriptions, self.processing, self.read_versions
            )
            self.acceptance = MediaAcceptance(self.db, self.media, self.processing, self.mutations)
            self.discovery = DiscoveryRepository(
                self.db,
                self.publications,
                self.subscriptions,
                self.read_versions,
                self.queue,
                self.mutations,
                wall_clock,
                fault,
            )
            self.collected_publication = CollectedPublicationRepository(self.db, self.publications, self.queue, fault)
            self.collection = CollectionRepository(
                self.db, self.subscriptions, self.collected_publication, self.media, self.mutations, self.youtube
            )
            self.facts = ReaderFacts(self.db, self.media, self.subscriptions, self.inputs, self.clock, self.wall_clock)
            self.processing.background = defer_recovery
            self.recovery = Recovery(self.processing)
            if not defer_recovery:
                while True:
                    with transaction(self.db):
                        recovering = self.recovery.recover_step()
                    if not recovering:
                        break
        except BaseException:
            if hasattr(self, 'db'):
                self.db.close()
            raise

    def close(self) -> None:
        self.recovery.close_recovery()
        self.db.close()
