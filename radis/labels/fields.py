from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper


class RealField(models.FloatField):
    """A 4-byte float. Label results are the largest labeling table, and a probability
    does not need the 8 bytes of a FloatField."""

    def db_type(self, connection: BaseDatabaseWrapper) -> str:
        return "real"
