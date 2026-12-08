"""Import records from CSV files laid out like the templates this package defines.

For teams arriving from another tool: export what you can to a spreadsheet,
paste it into a template, upload it, check the preview, confirm. Nothing here
parses another product's own export format.
"""
from django.conf import settings
from django.db import transaction

from apps.accounts.models import Organization

from .importers import IMPORTERS, IMPORT_NOTE
from .parsing import (
    DATE_FORMAT_CHOICES, DATE_FORMATS, DATE_ISO, SheetError, read_sheet, size_label,
)

__all__ = [
    'DATE_FORMATS', 'DATE_FORMAT_CHOICES', 'DATE_ISO', 'IMPORTERS', 'IMPORT_NOTE', 'SheetError',
    'run_import', 'size_label',
]


def run_import(slug, org, user, data, date_format=DATE_ISO, *, commit=False):
    """Plan an import of ``data`` (the bytes of a CSV file) into ``org``.

    Returns ``(importer, plan)``. Nothing is written unless ``commit`` is true
    and the plan has no errors; then every record is created in one
    transaction and ``plan.applied`` is set. Raises ``SheetError`` when the
    file as a whole cannot be used.
    """
    importer = IMPORTERS[slug](org, user, date_format)
    sheet = read_sheet(
        data, max_bytes=settings.IMPORT_MAX_BYTES, max_rows=settings.IMPORT_MAX_ROWS,
    )
    with transaction.atomic():
        if commit:
            # One import into an organisation at a time, so two confirmations sent
            # together cannot both find the records missing and create them twice.
            Organization.objects.select_for_update().get(pk=org.pk)
        plan = importer.plan(sheet)
        if commit and plan.can_import:
            importer.apply(plan)
            plan.applied = True
    return importer, plan
