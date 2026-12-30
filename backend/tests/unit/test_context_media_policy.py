import pytest

from backend.services.context.media_policy import (
    MAX_ORPHAN_RETENTION_HOURS,
    validate_retention_hours,
)


def test_retention_rejects_integral_float():
    with pytest.raises(ValueError):
        validate_retention_hours(12.0)


@pytest.mark.parametrize("value", [0, 12, MAX_ORPHAN_RETENTION_HOURS])
def test_retention_preserves_exact_hours(value):
    assert validate_retention_hours(value) == value
