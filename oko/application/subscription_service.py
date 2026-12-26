"""Bind subscription operations to the current reader storage."""

from oko.execution import Execution
from oko.services.subscriptions import SubscriptionService


def subscription_service(execution: Execution) -> SubscriptionService:
    storage = execution.require_store
    return SubscriptionService(
        access=lambda: storage().db.access_lock,
        repository=lambda: storage().subscriptions,
        effects=lambda: storage().effects,
    )
