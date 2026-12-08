"""Turn an uploaded CSV file into rows of text, and text cells into values.

Nothing here knows about organisations or models. A problem with the file as
a whole raises ``SheetError``; a problem with one cell raises ``CellError`` and
the caller records it against that row.
"""
import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

DATE_ISO = 'iso'
DATE_DMY = 'dmy'
DATE_MDY = 'mdy'
DATE_FORMATS = {
    DATE_ISO: ('%Y-%m-%d', 'YYYY-MM-DD', '2026-03-31'),
    DATE_DMY: ('%d/%m/%Y', 'DD/MM/YYYY', '31/03/2026'),
    DATE_MDY: ('%m/%d/%Y', 'MM/DD/YYYY', '03/31/2026'),
}
DATE_FORMAT_CHOICES = [
    (key, f'{label} (for example {example})')
    for key, (_, label, example) in DATE_FORMATS.items()
]

DELIMITERS = ',;\t'
ISO_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
MAX_COLUMNS = 80
MAX_DIGITS = 6
YEAR_RANGE = (2000, 2100)


class SheetError(Exception):
    """The file cannot be read as a spreadsheet at all."""


class CellError(Exception):
    """One cell does not hold what its column needs."""


@dataclass
class Sheet:
    """The header row and every row with something in it.

    ``rows`` holds ``(row_number, cells)`` pairs, where ``row_number`` is the
    row as a spreadsheet numbers it (the header is row 1) and ``cells`` maps a
    normalised header to the trimmed text beneath it. ``problems`` holds
    ``(row_number, message)`` for rows that do not fit the header row.
    """

    headers: list
    rows: list = field(default_factory=list)
    problems: list = field(default_factory=list)


def normalise_header(text):
    return ' '.join(text.split()).casefold()


def read_sheet(data, *, max_bytes, max_rows, max_columns=MAX_COLUMNS):
    if len(data) > max_bytes:
        raise SheetError(f'The file is larger than the {size_label(max_bytes)} limit.')
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise SheetError(
            'The file is not saved as UTF-8. In your spreadsheet, choose '
            '"CSV UTF-8 (comma delimited)" when you save it.'
        ) from None
    if '\x00' in text:
        raise SheetError('The file is not a CSV file. Save the sheet as CSV and try again.')

    reader = csv.reader(io.StringIO(text, newline=''), delimiter=_delimiter(text), strict=True)
    try:
        records = list(reader)
    except csv.Error:
        raise SheetError(
            'The file could not be read as CSV. Check for a quotation mark that is '
            'never closed, then save the sheet as CSV again.'
        ) from None

    if not records or not any(cell.strip() for cell in records[0]):
        raise SheetError('The file has no header row. Start from the template.')

    if len(records[0]) > max_columns:
        raise SheetError(
            f'The file has more than {max_columns} columns. Start from the template.'
        )
    headers = [normalise_header(cell) for cell in records[0]]
    while headers and not headers[-1]:
        headers.pop()
    if '' in headers:
        raise SheetError(f'Column {headers.index("") + 1} has no heading in the header row.')
    repeated = sorted(h for h, count in Counter(headers).items() if count > 1)
    if repeated:
        raise SheetError(f'The heading "{repeated[0]}" appears more than once in the header row.')

    sheet = Sheet(headers=headers)
    for number, record in enumerate(records[1:], start=2):
        cells = [cell.strip() for cell in record]
        if not any(cells):
            continue
        if len(sheet.rows) >= max_rows:
            raise SheetError(
                f'The file has more than {max_rows} rows. Split it into smaller files '
                f'and import them one at a time.'
            )
        if any(cells[len(headers):]):
            sheet.problems.append((number, 'This row has more cells than the header row.'))
        cells += [''] * (len(headers) - len(cells))
        sheet.rows.append((number, dict(zip(headers, cells))))

    if not sheet.rows:
        raise SheetError('The file has a header row but no rows beneath it.')
    return sheet


def _delimiter(text):
    """Spreadsheets in some locales save "CSV" with semicolons or tabs."""
    first_line = text.split('\n', 1)[0]
    counts = {d: first_line.count(d) for d in DELIMITERS}
    best = max(counts, key=counts.get)
    return best if counts[best] else ','


def size_label(size):
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):g} MB'
    return f'{size / 1024:g} KB'


def parse_date(value, date_format=DATE_ISO):
    """Read a date in the chosen format; YYYY-MM-DD is always understood."""
    pattern, label, example = DATE_FORMATS[date_format]
    if ISO_DATE.match(value):
        pattern = DATE_FORMATS[DATE_ISO][0]
    try:
        return datetime.strptime(value, pattern).date()
    except ValueError:
        raise CellError(
            f'"{value}" is not a date written as {label}, for example {example}.'
        ) from None


def parse_decimal(value):
    text = value.replace(' ', '').rstrip('%')
    if ',' in text:
        # A comma is a thousands separator in some places and a decimal point in
        # others, and guessing wrong changes a value a thousandfold.
        raise CellError(
            f'"{value}" is not a number this import can read. Write numbers without '
            f'commas, with a full stop for decimals, for example 1234.5.'
        )
    try:
        number = Decimal(text)
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite():
        raise CellError(f'"{value}" is not a number.')
    return number


def parse_whole_number(value):
    if not value.isascii() or not value.isdigit() or len(value) > MAX_DIGITS:
        raise CellError(f'"{value}" is not a whole number.')
    return int(value)


def parse_year(value):
    year = parse_whole_number(value)
    first, last = YEAR_RANGE
    if not first <= year <= last:
        raise CellError(f'"{value}" is not a year between {first} and {last}.')
    return year


def parse_choice(value, choices):
    """Match ``value`` against Django-style choices by stored value or label, ignoring case."""
    wanted = _fold_choice(value)
    for stored, label in choices:
        if wanted in (_fold_choice(str(stored)), _fold_choice(str(label))):
            return stored
    allowed = ', '.join(str(label) for _, label in choices)
    raise CellError(f'"{value}" is not one of: {allowed}.')


def _fold_choice(text):
    return re.sub(r'[\s_-]+', ' ', text).strip().casefold()

