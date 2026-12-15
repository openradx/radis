from typing import Any

from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper

# About the smallest value a 4-byte float holds at full precision.
_SMALLEST = 1.2e-38


class RealField(models.FloatField):
    """A 4-byte float. Label results are the largest labeling table, and a probability
    does not need the 8 bytes of a FloatField."""

    def db_type(self, connection: BaseDatabaseWrapper) -> str:
        return "real"

    def get_prep_value(self, value: Any) -> float | None:
        # PostgreSQL raises on a value too small for the column instead of rounding it to 0.
        number = super().get_prep_value(value)
        return 0.0 if number is not None and abs(number) < _SMALLEST else number
