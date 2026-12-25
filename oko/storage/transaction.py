"""One synchronous write boundary shared by repositories on one connection."""

from oko.storage.database import Database, Connection
from collections.abc import Iterator, Callable
from contextlib import contextmanager
from oko.storage.postgres_connection import PostgresConnection
from oko.storage.transaction_context import TransactionContext


class TransactionAborted(RuntimeError):
    pass


def begin_write(db: Database | PostgresConnection) -> None:
    """Existing repositories join a caller's transaction without a nested BEGIN."""
    if not db.in_transaction:
        db.begin()


@contextmanager
def transaction(db: Connection, *, admitted: Callable[[], bool] = lambda: True) -> Iterator[None]:
    """One short SQL lock, independent of longer lifecycle cleanup waits."""
    with db.access_lock:
        if not admitted():
            raise InterruptedError('Storage admission closed')
        if db.transaction_context is not None:
            raise RuntimeError('Pass the existing transaction to nested services')
        context = TransactionContext()
        db.transaction_context = context
        try:
            with _transaction(db):
                try:
                    yield
                    if not db.transaction_failed:
                        context.validate()
                finally:
                    # Retire transaction-local state before commit/rollback
                    # callbacks; callbacks may open a new transaction.
                    db.transaction_context = None
                    context.clear()
        finally:
            if db.transaction_context is context:
                db.transaction_context = None
                context.clear()


@contextmanager
def _transaction(db: Connection) -> Iterator[None]:
    if db.transaction_depth:
        raise RuntimeError('Pass the existing transaction to nested services')
    if db.in_transaction:
        raise RuntimeError('Unowned transaction at action entry')
    begin_write(db)
    db.transaction_depth = 1
    db.transaction_failed = False
    try:
        yield
        if db.transaction_failed:
            raise TransactionAborted('A repository aborted this transaction')
    except BaseException:
        db.transaction_depth = 0
        db.rollback()
        raise
    else:
        db.transaction_depth = 0
        db.commit()
    finally:
        db.transaction_depth = 0
        db.transaction_failed = False


@contextmanager
def read_snapshot(db: Connection) -> Iterator[None]:
    """Read a consistent, database-enforced read-only snapshot."""
    with db.access_lock:
        if db.transaction_depth:
            raise RuntimeError('Pass the existing transaction to nested services')
        db.begin_read()
        db.transaction_depth = 1
        db.transaction_failed = False
        try:
            yield
            if db.transaction_failed:
                raise TransactionAborted('A repository aborted this transaction')
            db.finish_read(success=True)
        except BaseException:
            db.finish_read(success=False)
            raise
        finally:
            db.transaction_depth = 0
            db.transaction_failed = False
