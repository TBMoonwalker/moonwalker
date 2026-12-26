"""Durable CSV import identity, surviving trade-row deletion."""

from tortoise import fields
from tortoise.models import Model


class CsvImportIdentity(Model):
    """One imported CSV content per symbol, kept after trades close.

    OpenTrades and Trades rows are deleted when a deal closes or its
    remainder archives, so the import guard cannot rely on them alone.
    This record pins which CSV content was imported for a symbol, so a
    restart cannot re-import the same holdings as a fresh deal.
    """

    symbol = fields.CharField(max_length=50)
    content_hash = fields.CharField(max_length=64)
    first_timestamp = fields.BigIntField()
    imported_at = fields.BigIntField()

    class Meta:
        table = "csv_import_identity"
        unique_together = (("symbol", "content_hash"),)
