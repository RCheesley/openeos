"""Plan and apply a spreadsheet import for one organisation.

Each record type has an importer. ``plan`` reads a parsed sheet and decides,
without writing anything, what would be created, what is already there and
what is wrong with each row. ``apply`` writes a plan that has no errors.

Everything a row refers to is looked up by name or email inside the
organisation the importer was built for: teams by name, owners by the email
address of a member. A sheet never carries ids, so it cannot point at another
organisation's records.
"""
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.accounts.models import Team, UserProfile
from apps.accounts.terminology import DEFAULTS, terms_for
from apps.issues.models import Issue, IssueActivity
from apps.rocks.models import Rock
from apps.scorecards.models import Scorecard, ScorecardEntry, ScorecardMetric
from apps.todos.models import ToDo

from .parsing import (
    DATE_FORMATS, DATE_ISO, YEAR_RANGE, CellError, SheetError, normalise_header, parse_choice,
    parse_date,
    parse_decimal, parse_year,
)

IMPORT_NOTE = 'Imported from a spreadsheet.'
QUARTER_WORDS = [(1, 'Q1'), (2, 'Q2'), (3, 'Q3'), (4, 'Q4')]
GOAL_DIRECTION_WORDS = [
    (ScorecardMetric.DIR_ABOVE, 'Above'),
    (ScorecardMetric.DIR_BELOW, 'Below'),
    (ScorecardMetric.DIR_EQUAL, 'Equal'),
]


@dataclass
class Column:
    key: str
    header: str
    required: bool = False
    hint: str = ''
    example: str = ''
    aliases: tuple = ()


@dataclass
class RowError:
    row: int
    column: str
    message: str


@dataclass
class Planned:
    """One row that will write something: ``cells`` is what the preview shows."""

    row: int
    cells: tuple
    instance: object = None
    extra: dict = field(default_factory=dict)


@dataclass
class Skipped:
    row: int
    label: str
    reason: str


@dataclass
class Plan:
    preview_headers: tuple
    total_rows: int = 0
    creates: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    unknown_owners: set = field(default_factory=set)
    counts: dict = field(default_factory=dict)
    applied: bool = False
    created: dict = field(default_factory=dict)
    values_created: int = 0

    @property
    def can_import(self):
        return not self.errors and bool(self.creates)

    @property
    def error_rows(self):
        return len({error.row for error in self.errors})


class RowReader:
    """Read one row's cells by column key, collecting what is wrong with them."""

    def __init__(self, importer, number, cells, plan):
        self.importer = importer
        self.number = number
        self.cells = cells
        self.plan = plan
        self.failed = False

    def error(self, key, message):
        self.failed = True
        column = self.importer.columns_by_key[key].header if key else ''
        self.plan.errors.append(RowError(self.number, column, message))

    def text(self, key, max_length=None):
        column = self.importer.columns_by_key[key]
        value = self.cells.get(self.importer.header_for.get(key, ''), '')
        if not value and column.required:
            self.error(key, f'{column.header} is required.')
        elif max_length and len(value) > max_length:
            self.error(key, f'{column.header} is longer than {max_length} characters.')
            return ''
        return value

    def parsed(self, key, parser, default=None):
        value = self.text(key)
        if not value:
            return default
        try:
            return parser(value)
        except CellError as exc:
            self.error(key, str(exc))
            return default


class RecordImporter:
    slug = ''
    icon = 'bi-table'
    field_columns = {}

    def __init__(self, org, user, date_format=DATE_ISO):
        self.org = org
        self.user = user
        self.date_format = date_format
        self.terms = terms_for(org)
        self.columns = self.build_columns()
        self.columns_by_key = {column.key: column for column in self.columns}
        self.header_for = {}
        self._teams = None
        self._members = None
        self._team_members = None

    # ── What the page says about this record type ────────────────────────────

    @property
    def label(self):
        raise NotImplementedError

    @property
    def description(self):
        return ''

    def build_columns(self):
        raise NotImplementedError

    def preview_headers(self):
        raise NotImplementedError

    def template_headers(self):
        return [column.header for column in self.columns]

    @property
    def template_filename(self):
        return f'{self.slug}-import-template.csv'

    # ── Lookups, all limited to the organisation ─────────────────────────────

    def team_named(self, name):
        if self._teams is None:
            self._teams = list(Team.objects.filter(organization=self.org))
        exact = [team for team in self._teams if team.name == name]
        if exact:
            return exact[0]
        loose = [team for team in self._teams if team.name.casefold() == name.casefold()]
        return loose[0] if len(loose) == 1 else None

    def members_with_email(self, email):
        if self._members is None:
            self._members = {}
            members = User.objects.filter(memberships__organization=self.org).exclude(email='')
            for member in members.distinct():
                self._members.setdefault(member.email.casefold(), []).append(member)
        return self._members.get(email.casefold(), [])

    def is_on_team(self, user, team):
        if self._team_members is None:
            self._team_members = set(
                UserProfile.teams.through.objects
                .filter(team__organization=self.org)
                .values_list('team_id', 'userprofile__user_id')
            )
        return (team.pk, user.pk) in self._team_members

    def read_team(self, row):
        name = row.text('team')
        if not name:
            return None
        team = self.team_named(name)
        if team is None:
            row.error('team', f'There is no team called "{name}" in {self.org.name}.')
        return team

    def read_owner(self, row, team=None):
        email = row.text('owner')
        if not email:
            return None
        matches = self.members_with_email(email)
        if not matches:
            row.plan.unknown_owners.add(email)
            row.error('owner', f'No member of {self.org.name} has the email address {email}.')
            return None
        if len(matches) > 1:
            row.error(
                'owner', f'More than one member of {self.org.name} has the email address {email}.',
            )
            return None
        owner = matches[0]
        if team is not None and not self.is_on_team(owner, team):
            row.error('owner', f'{email} is not a member of {team.name}.')
            return None
        return owner

    # ── Planning ─────────────────────────────────────────────────────────────

    def plan(self, sheet):
        self.map_headers(sheet.headers)
        plan = Plan(preview_headers=self.preview_headers(), total_rows=len(sheet.rows))
        for number, message in sheet.problems:
            plan.errors.append(RowError(number, '', message))
        self.start(plan)
        first_seen = {}
        for number, cells in sheet.rows:
            row = RowReader(self, number, cells, plan)
            outcome = self.plan_row(row)
            if row.failed or outcome is None:
                continue
            key, label, planned = outcome
            if key in first_seen:
                plan.skipped.append(Skipped(number, label, f'Repeats row {first_seen[key]}.'))
                continue
            first_seen[key] = number
            if planned is None:
                plan.skipped.append(Skipped(number, label, self.exists_reason))
            else:
                plan.creates.append(planned)
        plan.errors.sort(key=lambda error: error.row)
        self.finish(plan)
        return plan

    def map_headers(self, headers):
        known = {}
        for column in self.columns:
            for name in (column.header, *column.aliases):
                known[normalise_header(name)] = column.key
        self.header_for = {}
        unknown = []
        for header in headers:
            key = known.get(header)
            if key is None:
                if not self.accept_extra_header(header):
                    unknown.append(header)
            elif key in self.header_for:
                raise SheetError(
                    f'The headings "{self.header_for[key]}" and "{header}" mean the same column.'
                )
            else:
                self.header_for[key] = header
        if unknown:
            raise SheetError(
                f'The header row has a column this import does not know: "{unknown[0]}". '
                f'Start from the template, and remove any extra columns.'
            )
        missing = [c.header for c in self.columns if c.required and c.key not in self.header_for]
        if missing:
            raise SheetError(
                f'The header row is missing: {", ".join(missing)}. Start from the template.'
            )

    def accept_extra_header(self, header):
        return False

    def start(self, plan):
        """Load what already exists, before any row is read."""

    def plan_row(self, row):
        """Return ``(natural_key, label, planned)`` for a readable row.

        ``planned`` is a ``Planned`` to write, or ``None`` when the record is
        already there.
        """
        raise NotImplementedError

    def finish(self, plan):
        plan.counts = {self.label: len(plan.creates)}

    @property
    def exists_reason(self):
        return 'Already exists.'

    def validate(self, instance, row, exclude):
        """Let the model's own field rules have the last word on a new record."""
        try:
            instance.full_clean(exclude=exclude, validate_unique=False, validate_constraints=False)
        except ValidationError as exc:
            for name, messages in exc.message_dict.items():
                key = self.field_columns.get(name, '')
                for message in messages:
                    row.error(key, message)

    # ── Writing ──────────────────────────────────────────────────────────────

    def apply(self, plan):
        for planned in plan.creates:
            planned.instance.save()
        plan.created = {self.slug: [planned.instance.pk for planned in plan.creates]}


class RockImporter(RecordImporter):
    slug = 'rocks'
    icon = 'bi-gem'
    field_columns = {
        'title': 'title', 'description': 'description', 'quarter': 'quarter', 'year': 'year',
        'due_date': 'due_date', 'status': 'status',
    }

    @property
    def label(self):
        return self.terms.rocks

    @property
    def description(self):
        return f'One row for each {self.terms.rock}, with its owner, quarter and due date.'

    def build_columns(self):
        statuses = ', '.join(label for _, label in Rock.STATUS_CHOICES)
        return [
            Column('title', 'Title', True,
                   f'What the {self.terms.rock} is.', 'Launch the new website'),
            Column('description', 'Description', False,
                   'What done looks like.', 'Live with all pages moved'),
            Column('team', 'Team', True, 'The name of a team in this organisation.', 'Leadership'),
            Column('owner', 'Owner email', True,
                   'The email address of a member of that team.', 'sam@example.com'),
            Column('quarter', 'Quarter', False,
                   '1 to 4. Leave blank to use the quarter the due date falls in.', '1'),
            Column('year', 'Year', False, 'Leave blank to use the year of the due date.', '2026'),
            Column('due_date', 'Due date', False,
                   'Leave blank to use the last day of the quarter.', '2026-03-31'),
            Column('status', 'Status', False,
                   f'{statuses}. Leave blank for {Rock.STATUS_CHOICES[0][1]}.', 'On Track'),
        ]

    def preview_headers(self):
        return ('Title', 'Team', 'Owner', 'Quarter', 'Due date', 'Status')

    def start(self, plan):
        existing = (
            Rock.objects.filter(team__organization=self.org)
            .visible_to(self.user)
            .values_list('team_id', 'title', 'quarter', 'year')
        )
        self.existing = {(team, title.casefold(), q, y) for team, title, q, y in existing}

    def plan_row(self, row):
        title = row.text('title', max_length=255)
        description = row.text('description')
        team = self.read_team(row)
        owner = self.read_owner(row, team)
        quarter = row.parsed('quarter', lambda v: parse_choice(v, QUARTER_WORDS))
        year = row.parsed('year', parse_year)
        due_date = row.parsed('due_date', lambda v: parse_date(v, self.date_format))
        status = row.parsed(
            'status', lambda v: parse_choice(v, Rock.STATUS_CHOICES), Rock.STATUS_ON_TRACK
        )
        if row.failed:
            return None

        if due_date is None and (quarter is None or year is None):
            row.error('due_date', 'Give a due date, or both a quarter and a year.')
            return None
        if quarter is None:
            quarter = (due_date.month - 1) // 3 + 1
        if year is None:
            year = due_date.year
        if due_date is None:
            due_date = Rock.quarter_end_date(quarter, year)

        rock = Rock(
            title=title, description=description, team=team, owner=owner, quarter=quarter,
            year=year, due_date=due_date, status=status, created_by=self.user,
        )
        self.validate(rock, row, exclude=['team', 'owner', 'created_by', 'parent_rock'])
        if row.failed:
            return None

        key = (team.pk, title.casefold(), quarter, year)
        if key in self.existing:
            return key, title, None
        cells = (
            title, team.name, owner.email, rock.quarter_label, due_date.isoformat(),
            rock.get_status_display(),
        )
        return key, title, Planned(row.number, cells, rock)

    @property
    def exists_reason(self):
        return 'Already on this team with this title in that quarter.'


class ToDoImporter(RecordImporter):
    slug = 'todos'
    icon = 'bi-check2-square'
    field_columns = {
        'title': 'title', 'description': 'description', 'due_date': 'due_date', 'status': 'status',
    }

    @property
    def label(self):
        return self.terms.todos

    @property
    def description(self):
        return f'One row for each {self.terms.todo}, with its owner and due date.'

    def build_columns(self):
        statuses = ', '.join(label for _, label in ToDo.STATUS_CHOICES)
        return [
            Column('title', 'Title', True,
                   f'What the {self.terms.todo} is.', 'Send the supplier contract'),
            Column('description', 'Description', False, 'Any detail worth keeping.', ''),
            Column('team', 'Team', True, 'The name of a team in this organisation.', 'Leadership'),
            Column('owner', 'Owner email', True,
                   'The email address of a member of that team.', 'sam@example.com'),
            Column('due_date', 'Due date', True, 'When it is due.', '2026-01-16'),
            Column('status', 'Status', False,
                   f'{statuses}. Leave blank for {ToDo.STATUS_CHOICES[0][1]}.', 'Open'),
        ]

    def preview_headers(self):
        return ('Title', 'Team', 'Owner', 'Due date', 'Status')

    def start(self, plan):
        existing = (
            ToDo.objects.filter(team__organization=self.org)
            .values_list('team_id', 'title', 'owner_id', 'due_date')
        )
        self.existing = {
            (team, title.casefold(), owner, due) for team, title, owner, due in existing
        }

    def plan_row(self, row):
        title = row.text('title', max_length=255)
        description = row.text('description')
        team = self.read_team(row)
        owner = self.read_owner(row, team)
        due_date = row.parsed('due_date', lambda v: parse_date(v, self.date_format))
        status = row.parsed(
            'status', lambda v: parse_choice(v, ToDo.STATUS_CHOICES), ToDo.STATUS_OPEN
        )
        if row.failed:
            return None

        todo = ToDo(
            title=title, description=description, team=team, owner=owner, due_date=due_date,
            status=status,
        )
        if status == ToDo.STATUS_COMPLETE:
            todo.completed_at = timezone.now()
        self.validate(todo, row, exclude=['team', 'owner', 'linked_rock', 'linked_issue'])
        if row.failed:
            return None

        key = (team.pk, title.casefold(), owner.pk, due_date)
        if key in self.existing:
            return key, title, None
        cells = (title, team.name, owner.email, due_date.isoformat(), todo.get_status_display())
        return key, title, Planned(row.number, cells, todo)

    @property
    def exists_reason(self):
        return 'Already on this team with this title, owner and due date.'


class IssueImporter(RecordImporter):
    slug = 'issues'
    icon = 'bi-exclamation-triangle'
    field_columns = {
        'title': 'title', 'description': 'description', 'issue_type': 'issue_type',
        'status': 'status', 'target_quarter': 'target_quarter', 'target_year': 'target_year',
        'resolution_notes': 'resolution_notes',
    }

    @property
    def label(self):
        return self.terms.issues

    @property
    def description(self):
        return f'One row for each {self.terms.issue}, filed under the team that raised it.'

    @property
    def status_choices(self):
        return [
            (value, f'In {self.terms.ids}' if value == Issue.STATUS_IN_IDS else label)
            for value, label in Issue.STATUS_CHOICES
        ]

    def build_columns(self):
        types = ', '.join(label for _, label in Issue.TYPE_CHOICES)
        statuses = ', '.join(label for _, label in self.status_choices)
        return [
            Column('title', 'Title', True,
                   f'What the {self.terms.issue} is.', 'Invoices are going out late'),
            Column('description', 'Description', False, 'Any detail worth keeping.', ''),
            Column('team', 'Team', True, 'The name of a team in this organisation.', 'Leadership'),
            Column('issue_type', 'Type', False,
                   f'{types}. Leave blank for {Issue.TYPE_CHOICES[0][1]}.', 'Short-term'),
            Column('status', 'Status', False,
                   f'{statuses}. Leave blank for {Issue.STATUS_CHOICES[0][1]}.', 'Open'),
            Column('target_quarter', 'Target quarter', False,
                   '1 to 4, for a long-term one you plan to pick up later.', ''),
            Column('target_year', 'Target year', False, 'The year that quarter is in.', ''),
            Column('resolution_notes', 'Resolution notes', False,
                   'How it was resolved. Needed when the status is Resolved.', ''),
        ]

    def preview_headers(self):
        return ('Title', 'Team', 'Type', 'Status')

    def start(self, plan):
        existing = (
            Issue.objects.filter(originating_team__organization=self.org)
            .values_list('originating_team_id', 'title')
        )
        self.existing = {(team, title.casefold()) for team, title in existing}

    def parse_status(self, value):
        try:
            return parse_choice(value, Issue.STATUS_CHOICES)
        except CellError:
            return parse_choice(value, self.status_choices)

    def plan_row(self, row):
        title = row.text('title', max_length=255)
        description = row.text('description')
        team = self.read_team(row)
        issue_type = row.parsed(
            'issue_type', lambda v: parse_choice(v, Issue.TYPE_CHOICES), Issue.TYPE_SHORT_TERM
        )
        status = row.parsed('status', self.parse_status, Issue.STATUS_OPEN)
        target_quarter = row.parsed('target_quarter', lambda v: parse_choice(v, QUARTER_WORDS))
        target_year = row.parsed('target_year', parse_year)
        resolution_notes = row.text('resolution_notes')
        if issue_type == Issue.TYPE_LONG_TERM and not row.failed:
            targets = (('target_quarter', target_quarter), ('target_year', target_year))
            for key in [key for key, value in targets if value is None]:
                row.error(key, f'Required for a long-term {self.terms.issue}.')
        if status == Issue.STATUS_RESOLVED and not resolution_notes:
            row.error('resolution_notes', 'Say how it was resolved when the status is Resolved.')
        if row.failed:
            return None

        issue = Issue(
            title=title, description=description, originating_team=team, issue_type=issue_type,
            status=status, target_quarter=target_quarter, target_year=target_year,
            resolution_notes=resolution_notes, created_by=self.user,
        )
        self.validate(issue, row, exclude=['originating_team', 'created_by', 'delegated_to_team'])
        if row.failed:
            return None

        key = (team.pk, title.casefold())
        if key in self.existing:
            return key, title, None
        cells = (
            title, team.name, issue.get_issue_type_display(),
            dict(self.status_choices)[status],
        )
        return key, title, Planned(row.number, cells, issue)

    @property
    def exists_reason(self):
        return 'Already on this team with this title.'

    def apply(self, plan):
        for planned in plan.creates:
            planned.instance.save()
            IssueActivity.objects.create(
                issue=planned.instance, actor=self.user,
                action=IssueActivity.ACTION_CREATED, notes=IMPORT_NOTE,
            )
        plan.created = {self.slug: [planned.instance.pk for planned in plan.creates]}


class MetricImporter(RecordImporter):
    """Metrics, the boards they sit on, and any weekly values in dated columns.

    A column whose heading is a date holds that week's value for each metric.
    A metric that is already on its board is left as it is; values for weeks it
    has no value for yet are still added, so history can be loaded in stages.
    """

    slug = 'metrics'
    icon = 'bi-bar-chart-line'
    FIXED_HEADINGS = {
        'team', 'metric', 'owner email', 'goal', 'goal direction', 'type', 'frequency',
    }
    field_columns = {
        'name': 'name', 'metric_type': 'metric_type', 'goal_value': 'goal',
        'goal_direction': 'goal_direction', 'frequency': 'frequency',
    }

    @property
    def label(self):
        return 'Metrics'

    @property
    def description(self):
        return (
            f'One row for each metric, with its goal and owner. Metrics are grouped into '
            f'{self.terms.scorecards}; a {self.terms.scorecard} that does not exist yet is '
            f'created. Add a column for each week you have values for.'
        )

    @property
    def board_heading(self):
        """The organisation's word for a board, unless it would repeat another heading."""
        word = self.terms.scorecard
        if normalise_header(word) in self.FIXED_HEADINGS:
            return DEFAULTS['scorecard']
        return word

    def build_columns(self):
        types = ', '.join(label for _, label in ScorecardMetric.TYPE_CHOICES)
        directions = ', '.join(label for _, label in GOAL_DIRECTION_WORDS)
        frequencies = ', '.join(label for _, label in ScorecardMetric.FREQ_CHOICES)
        return [
            Column('scorecard', self.board_heading, True,
                   f'The name of the {self.terms.scorecard} the metric sits on.',
                   'Leadership weekly', aliases=(DEFAULTS['scorecard'],)),
            Column('team', 'Team', True, 'The name of a team in this organisation.', 'Leadership'),
            Column('name', 'Metric', True, 'What is measured.', 'New enquiries'),
            Column('owner', 'Owner email', True,
                   'The email address of a member of this organisation.', 'sam@example.com'),
            Column('goal', 'Goal', True, 'The number to hit.', '25'),
            Column('goal_direction', 'Goal direction', False,
                   f'{directions}. Above means at or above the goal is on track. '
                   f'Leave blank for {GOAL_DIRECTION_WORDS[0][1]}.', 'Above'),
            Column('metric_type', 'Type', False,
                   f'{types}. Leave blank for {ScorecardMetric.TYPE_CHOICES[0][1]}.', 'Integer'),
            Column('frequency', 'Frequency', False,
                   f'{frequencies}. Leave blank for {ScorecardMetric.FREQ_CHOICES[0][1]}.',
                   'Weekly'),
        ]

    def template_headers(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        pattern = DATE_FORMATS[DATE_ISO][0]
        weeks = [(monday - timedelta(weeks=n)).strftime(pattern) for n in (1, 0)]
        return super().template_headers() + weeks

    def preview_headers(self):
        return (
            self.terms.scorecard, 'Team', 'Metric', 'Owner', 'Goal', 'Weekly values',
            'What happens',
        )

    def accept_extra_header(self, header):
        try:
            day = parse_date(header, self.date_format)
        except CellError:
            return False
        first, last = YEAR_RANGE[0], date.today() + timedelta(days=366)
        if day.year < first or day > last:
            raise SheetError(
                f'The column "{header}" is for a week before {first} or more than a year away.'
            )
        week = day - timedelta(days=day.weekday())
        if week in self.weeks_seen:
            raise SheetError(
                f'Two columns fall in the week starting {week.isoformat()}. '
                f'Keep one column for each week.'
            )
        self.weeks_seen.add(week)
        self.week_headers[header] = week
        return True

    def map_headers(self, headers):
        self.week_headers = {}
        self.weeks_seen = set()
        super().map_headers(headers)

    def start(self, plan):
        self.scorecards = {
            (scorecard.team_id, scorecard.name.casefold()): scorecard
            for scorecard in Scorecard.objects.filter(team__organization=self.org)
        }
        self.metrics = {
            (metric.scorecard_id, metric.name.casefold()): metric
            for metric in ScorecardMetric.objects.filter(
                scorecard__team__organization=self.org,
            ).select_related('scorecard', 'owner')
        }
        self.entered = set(
            ScorecardEntry.objects
            .filter(metric__scorecard__team__organization=self.org)
            .values_list('metric_id', 'period_start')
        )
        self.new_scorecards = {}
        self.value_field = ScorecardEntry._meta.get_field('value')

    @staticmethod
    def parse_direction(value):
        try:
            return parse_choice(value, ScorecardMetric.DIR_CHOICES)
        except CellError:
            return parse_choice(value, GOAL_DIRECTION_WORDS)

    def read_values(self, row):
        values = []
        for header, week in self.week_headers.items():
            text = row.cells.get(header, '')
            if not text:
                continue
            try:
                value = parse_decimal(text)
                self.value_field.run_validators(value)
            except CellError as exc:
                row.failed = True
                row.plan.errors.append(RowError(row.number, header, str(exc)))
            except ValidationError as exc:
                row.failed = True
                row.plan.errors.append(RowError(row.number, header, ' '.join(exc.messages)))
            else:
                values.append((week, value))
        return values

    def plan_row(self, row):
        scorecard_name = row.text('scorecard', max_length=255)
        team = self.read_team(row)
        name = row.text('name', max_length=255)
        owner = self.read_owner(row)
        goal = row.parsed('goal', parse_decimal)
        direction = row.parsed('goal_direction', self.parse_direction, ScorecardMetric.DIR_ABOVE)
        metric_type = row.parsed(
            'metric_type', lambda v: parse_choice(v, ScorecardMetric.TYPE_CHOICES),
            ScorecardMetric.TYPE_INTEGER,
        )
        frequency = row.parsed(
            'frequency', lambda v: parse_choice(v, ScorecardMetric.FREQ_CHOICES),
            ScorecardMetric.FREQ_WEEKLY,
        )
        values = self.read_values(row)
        if row.failed:
            return None

        scorecard_key = (team.pk, scorecard_name.casefold())
        scorecard = self.scorecards.get(scorecard_key)
        key = (*scorecard_key, name.casefold())
        label = f'{name} ({scorecard_name})'
        existing = self.metrics.get((scorecard.pk, name.casefold())) if scorecard else None

        if existing is not None:
            fresh = [
                (week, value) for week, value in values if (existing.pk, week) not in self.entered
            ]
            if not fresh:
                return key, label, None
            cells = (
                existing.scorecard.name, team.name, existing.name, existing.owner.email,
                existing.format_goal(), len(fresh),
                'Already exists. Weekly values are added; its goal and owner stay as they are.',
            )
            extra = {'metric': existing, 'values': fresh}
            return key, label, Planned(row.number, cells, None, extra)

        metric = ScorecardMetric(
            name=name, owner=owner, metric_type=metric_type, goal_value=goal,
            goal_direction=direction, frequency=frequency,
        )
        self.validate(metric, row, exclude=['scorecard', 'owner'])
        if row.failed:
            return None
        if scorecard is None:
            self.new_scorecards.setdefault(
                scorecard_key, Scorecard(name=scorecard_name, team=team),
            )
        cells = (
            scorecard.name if scorecard else scorecard_name, team.name, name, owner.email,
            metric.format_goal(), len(values), 'New metric',
        )
        extra = {'scorecard_key': scorecard_key, 'values': values}
        return key, label, Planned(row.number, cells, metric, extra)

    @property
    def exists_reason(self):
        return 'This metric already exists, and the file has no weekly values it is missing.'

    def finish(self, plan):
        plan.counts = {
            self.terms.scorecards: len(self.new_scorecards),
            self.label: sum(1 for p in plan.creates if p.instance is not None),
            'Weekly values': sum(len(p.extra['values']) for p in plan.creates),
        }

    def apply(self, plan):
        for scorecard in self.new_scorecards.values():
            scorecard.save()
        next_order = {}
        entries = []
        for planned in plan.creates:
            metric = planned.instance
            if metric is None:
                metric = planned.extra['metric']
            else:
                key = planned.extra['scorecard_key']
                scorecard = self.scorecards.get(key) or self.new_scorecards[key]
                if scorecard.pk not in next_order:
                    orders = scorecard.metrics.values_list('order', flat=True)
                    next_order[scorecard.pk] = max(orders, default=0) + 1
                metric.scorecard = scorecard
                metric.order = next_order[scorecard.pk]
                next_order[scorecard.pk] += 1
                metric.save()
            entries += [
                ScorecardEntry(
                    metric=metric, period_start=week, value=value,
                    on_track=metric.compute_on_track(value), entered_by=self.user,
                )
                for week, value in planned.extra['values']
            ]
        # bulk_create does not call ScorecardEntry.save(), which is why on_track is
        # worked out above.
        ScorecardEntry.objects.bulk_create(entries, batch_size=1000)
        plan.created = {
            'scorecards': [scorecard.pk for scorecard in self.new_scorecards.values()],
            'metrics': [p.instance.pk for p in plan.creates if p.instance is not None],
        }
        plan.values_created = len(entries)


IMPORTERS = {cls.slug: cls for cls in (RockImporter, MetricImporter, ToDoImporter, IssueImporter)}
