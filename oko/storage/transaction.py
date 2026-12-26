"""One synchronous write boundary shared by repositories on one connection."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from oko.storage.database import Connection, Database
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


_GRAPH_LOCK = 0x4F4B4F4752415048


def lock_graph(db: Database) -> None:
    begin_write(db)
    db.execute('SELECT pg_advisory_xact_lock(hashtextextended(current_schema(),%s))', (_GRAPH_LOCK,))


def require_transaction(db: Connection) -> None:
    if not db.transaction_depth:
        raise RuntimeError('Storage action requires an owning transaction')


@contextmanager
def rollback_on_error(db: Connection) -> Iterator[None]:
    """An attempted write cannot be committed if its caller catches the failure."""
    try:
        yield
    except BaseException:
        if db.transaction_depth:
            db.transaction_failed = True
        raise


def require_write(db: Connection) -> None:
    if not db.in_transaction:
        raise RuntimeError('Storage action requires an owning transaction')
    require_transaction(db)
