from collections.abc import Generator

from oko.storage.processing.processing_coordination import ProcessingState


class Recovery:
    def __init__(self, processing: ProcessingState) -> None:
        self.processing = processing
        processing.recovering = True
        self._recovery: Generator[None, None, None] | None = self._recover_steps(startup=True)

    def _recover_steps(self, *, startup: bool) -> Generator[None, None, None]:
        initial = startup
        while True:
            # Legacy attempts need their revision before direct reconciliation,
            # otherwise a saved terminal outcome could be mistaken for new input.
            if startup:
                yield from self.processing.backfill_processing_steps()
            yield from self.processing.recovery_steps(seed=initial)
            initial = False
            # User commands may have changed settings or membership between steps.
            if not self.processing.pending():
                break
        self.processing.recovering = False

    def recover_step(self) -> bool:
        """Advance owned recovery without leaving an SQL transaction open."""
        if self._recovery is None:
            if not self.processing.background or not self.processing.pending():
                return False
            self._recovery = self._recover_steps(startup=False)
        try:
            next(self._recovery)
            return True
        except StopIteration:
            self._recovery = None
            return False

    def close_recovery(self) -> None:
        """Stop iteration without consuming or discarding durable dirty markers."""
        if self._recovery is not None:
            self._recovery.close()
            self._recovery = None
