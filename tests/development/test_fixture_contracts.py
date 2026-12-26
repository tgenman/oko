"""Scenario models reject processing that the scenario did not enable."""

import pytest

from tests.support.filters import filter_model
from tests.support.models import summary_model


@pytest.mark.parametrize(
    ('factory', 'operation'),
    [
        (filter_model, 'theses'),
        (filter_model, 'events'),
        (summary_model, 'filter'),
        (summary_model, 'events'),
    ],
)
def test_model_rejects_unconfigured_operation(factory, operation):
    calls = []
    request = {'operation': operation, 'sources': []}
    with pytest.raises(AssertionError, match='does not support operation: ' + operation):
        factory(calls).handler(request)
    assert calls == []
