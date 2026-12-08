import csv
import io
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Membership, Organization, OrganizationDomain, Team
from apps.accounts.scoping import SESSION_ORG_KEY
from apps.accounts.spreadsheet_import import IMPORT_NOTE, IMPORTERS, SheetError, run_import
from apps.accounts.spreadsheet_import.parsing import (
    DATE_DMY, DATE_ISO, DATE_MDY, CellError, parse_choice, parse_date, parse_decimal,
    parse_whole_number, parse_year, read_sheet,
)
from apps.accounts.views_import import PENDING_MAX_AGE, SESSION_KEY
from apps.audit.models import AuditEvent
from apps.issues.models import Issue, IssueActivity
from apps.rocks.models import Rock
from apps.scorecards.models import Scorecard, ScorecardEntry, ScorecardMetric
from apps.todos.models import ToDo

ROCK_HEADER = 'Title,Description,Team,Owner email,Quarter,Year,Due date,Status'
TODO_HEADER = 'Title,Description,Team,Owner email,Due date,Status'
ISSUE_HEADER = (
    'Title,Description,Team,Type,Status,Target quarter,Target year,Resolution notes'
)
METRIC_HEADER = 'Metrics Board,Team,Metric,Owner email,Goal,Goal direction,Type,Frequency'


def sheet(*lines):
    return ('\n'.join(lines) + '\n').encode('utf-8')


def make_org(label):
    """An organisation with a team, an admin on it, a member on it and a member off it."""
    org = Organization.objects.create(name=f'{label} Org')
    team = Team.objects.create(organization=org, name='Leadership')
    other_team = Team.objects.create(organization=org, name=f'{label} Sales')
    people = {}
    for name, role, on_team in (
        ('admin', Membership.ROLE_ADMIN, True),
        ('member', Membership.ROLE_MEMBER, True),
        ('leader', Membership.ROLE_LEADER, False),
    ):
        user = User.objects.create_user(
            username=f'{label.lower()}{name}', email=f'{name}@{label[0].lower()}.example',
            password='pw',
        )
        Membership.objects.create(user=user, organization=org, role=role)
        if on_team:
            user.profile.teams.add(team)
        people[name] = user
    return {'org': org, 'team': team, 'other_team': other_team, **people}


class ReadSheetTest(SimpleTestCase):
    def read(self, data, max_bytes=10_000, max_rows=100):
        return read_sheet(data, max_bytes=max_bytes, max_rows=max_rows)

    def test_reads_headers_and_rows_with_spreadsheet_row_numbers(self):
        result = self.read(sheet('Title, Owner  Email ', 'One, a@b.example', '', ' , ', 'Two,'))
        self.assertEqual(result.headers, ['title', 'owner email'])
        self.assertEqual(result.rows, [
            (2, {'title': 'One', 'owner email': 'a@b.example'}),
            (5, {'title': 'Two', 'owner email': ''}),
        ])

    def test_strips_a_byte_order_mark(self):
        result = self.read(b'\xef\xbb\xbfTitle\nOne\n')
        self.assertEqual(result.headers, ['title'])

    def test_keeps_text_outside_ascii(self):
        result = self.read(sheet('Title', 'Café in Zürich'))
        self.assertEqual(result.rows[0][1]['title'], 'Café in Zürich')

    def test_rejects_a_file_that_is_not_utf8(self):
        with self.assertRaisesMessage(SheetError, 'not saved as UTF-8'):
            self.read('Title\nCafé\n'.encode('latin-1'))

    def test_rejects_binary_content(self):
        with self.assertRaisesMessage(SheetError, 'not a CSV file'):
            self.read(b'Title\nA\x00B\n')

    def test_reads_semicolons_and_tabs(self):
        self.assertEqual(self.read(sheet('Title;Team', 'One;Ops')).rows[0][1]['team'], 'Ops')
        self.assertEqual(self.read(sheet('Title\tTeam', 'One\tOps')).rows[0][1]['team'], 'Ops')

    def test_keeps_a_cell_that_spans_lines_as_one_row(self):
        result = self.read(sheet('Title,Description', 'One,"first', 'second"', 'Two,'))
        self.assertEqual([number for number, _ in result.rows], [2, 3])
        self.assertEqual(result.rows[0][1]['description'], 'first\nsecond')

    def test_rejects_a_file_over_the_size_limit(self):
        with self.assertRaisesMessage(SheetError, 'larger than the 1 KB limit'):
            self.read(b'Title\n' + b'x' * 2000, max_bytes=1024)

    def test_rejects_a_file_over_the_row_limit(self):
        with self.assertRaisesMessage(SheetError, 'more than 2 rows'):
            self.read(sheet('Title', 'a', 'b', 'c'), max_rows=2)

    def test_rejects_an_empty_file_and_a_header_with_no_rows(self):
        with self.assertRaisesMessage(SheetError, 'no header row'):
            self.read(b'')
        with self.assertRaisesMessage(SheetError, 'no rows beneath it'):
            self.read(sheet('Title', ' '))

    def test_rejects_repeated_and_blank_headings(self):
        with self.assertRaisesMessage(SheetError, '"title" appears more than once'):
            self.read(sheet('Title,title', 'a,b'))
        with self.assertRaisesMessage(SheetError, 'Column 2 has no heading'):
            self.read(sheet('Title,,Team', 'a,b,c'))

    def test_rejects_an_unclosed_quote(self):
        with self.assertRaisesMessage(SheetError, 'could not be read as CSV'):
            self.read(sheet('Title', 'One,"two" three'))

    def test_rejects_more_columns_than_the_limit(self):
        with self.assertRaisesMessage(SheetError, 'more than 80 columns'):
            self.read(sheet(','.join(f'h{n}' for n in range(10_000)), 'x'), max_bytes=100_000)
        with self.assertRaisesMessage(SheetError, 'more than 3 columns'):
            read_sheet(sheet('a,b,c,d', '1'), max_bytes=100, max_rows=5, max_columns=3)

    def test_reports_a_row_with_more_cells_than_the_header(self):
        result = self.read(sheet('Title', 'One,stray'))
        self.assertEqual(result.problems, [(2, 'This row has more cells than the header row.')])


class CellParsingTest(SimpleTestCase):
    def test_dates(self):
        self.assertEqual(parse_date('2026-03-31', DATE_ISO), date(2026, 3, 31))
        self.assertEqual(parse_date('04/03/2026', DATE_DMY), date(2026, 3, 4))
        self.assertEqual(parse_date('04/03/2026', DATE_MDY), date(2026, 4, 3))
        self.assertEqual(parse_date('2026-03-31', DATE_DMY), date(2026, 3, 31))

    def test_bad_dates(self):
        for value, date_format in (
            ('31/03/2026', DATE_ISO), ('2026-02-30', DATE_ISO), ('31/03/2026', DATE_MDY),
            ('soon', DATE_DMY),
        ):
            with self.subTest(value=value), self.assertRaises(CellError):
                parse_date(value, date_format)

    def test_numbers(self):
        self.assertEqual(parse_decimal('25'), Decimal('25'))
        self.assertEqual(parse_decimal('-1.5'), Decimal('-1.5'))
        self.assertEqual(parse_decimal('95%'), Decimal('95'))
        for value in ('abc', 'NaN', 'Infinity', '=1+1'):
            with self.subTest(value=value), self.assertRaises(CellError):
                parse_decimal(value)

    def test_numbers_with_commas_are_refused_rather_than_guessed(self):
        for value in ('1,250,000.5', '1,234', '0,125', '12,5'):
            with self.subTest(value=value), self.assertRaisesMessage(CellError, 'without commas'):
                parse_decimal(value)

    def test_whole_numbers(self):
        self.assertEqual(parse_whole_number('2026'), 2026)
        for value in ('20.5', '-1', 'x', '²', '9' * 5000):
            with self.subTest(value=value[:10]), self.assertRaises(CellError):
                parse_whole_number(value)

    def test_years(self):
        self.assertEqual(parse_year('2026'), 2026)
        for value in ('0', '26', '1999', '2101', '99999'):
            with self.subTest(value=value), self.assertRaisesMessage(CellError, 'not a year'):
                parse_year(value)

    def test_choices_match_value_or_label_whatever_the_case(self):
        self.assertEqual(parse_choice('off track', Rock.STATUS_CHOICES), Rock.STATUS_OFF_TRACK)
        self.assertEqual(parse_choice('OFF_TRACK', Rock.STATUS_CHOICES), Rock.STATUS_OFF_TRACK)
        self.assertEqual(parse_choice('Short term', Issue.TYPE_CHOICES), Issue.TYPE_SHORT_TERM)
        with self.assertRaisesMessage(CellError, 'On Track, Off Track, Complete, Dropped'):
            parse_choice('late', Rock.STATUS_CHOICES)


class ImporterTestCase(TestCase):
    slug = ''

    @classmethod
    def setUpTestData(cls):
        cls.a = make_org('Alpha')
        cls.b = make_org('Beta')

    def plan(self, data, commit=False, org=None, user=None, date_format=DATE_ISO):
        fixture = org or self.a
        _, plan = run_import(
            self.slug, fixture['org'], user or fixture['admin'], data, date_format, commit=commit,
        )
        return plan

    def messages(self, plan):
        return [(error.row, error.column, error.message) for error in plan.errors]


class RockImportTest(ImporterTestCase):
    slug = 'rocks'

    def test_dry_run_writes_nothing(self):
        plan = self.plan(sheet(
            ROCK_HEADER, 'Launch site,Live,Leadership,member@a.example,1,2026,2026-03-31,',
        ))
        self.assertEqual(plan.errors, [])
        self.assertTrue(plan.can_import)
        self.assertFalse(plan.applied)
        self.assertEqual(plan.counts, {'Priorities': 1})
        self.assertEqual(plan.creates[0].row, 2)
        self.assertEqual(
            plan.creates[0].cells,
            ('Launch site', 'Leadership', 'member@a.example', 'Q1 2026', '2026-03-31', 'On Track'),
        )
        self.assertFalse(Rock.objects.exists())

    def test_commit_creates_the_rocks(self):
        plan = self.plan(sheet(
            ROCK_HEADER,
            'Launch site,Live by March,Leadership,MEMBER@a.example,1,2026,2026-03-20,Off Track',
            'Hire a lead,,leadership,admin@a.example,Q2,2026,,complete',
        ), commit=True)
        self.assertTrue(plan.applied)
        first, second = Rock.objects.order_by('pk')
        self.assertEqual(first.title, 'Launch site')
        self.assertEqual(first.description, 'Live by March')
        self.assertEqual(first.team, self.a['team'])
        self.assertEqual(first.owner, self.a['member'])
        self.assertEqual((first.quarter, first.year), (1, 2026))
        self.assertEqual(first.due_date, date(2026, 3, 20))
        self.assertEqual(first.status, Rock.STATUS_OFF_TRACK)
        self.assertEqual(first.created_by, self.a['admin'])
        self.assertFalse(first.is_private)
        self.assertFalse(first.is_company_rock)
        self.assertEqual(second.owner, self.a['admin'])
        self.assertEqual(second.due_date, date(2026, 6, 30))
        self.assertEqual(second.status, Rock.STATUS_COMPLETE)

    def test_quarter_and_year_come_from_the_due_date_when_blank(self):
        self.plan(sheet(
            ROCK_HEADER, 'Launch site,,Leadership,member@a.example,,,2026-08-14,',
        ), commit=True)
        rock = Rock.objects.get()
        self.assertEqual((rock.quarter, rock.year), (3, 2026))

    def test_other_date_formats(self):
        self.plan(sheet(
            ROCK_HEADER, 'Launch site,,Leadership,member@a.example,,,04/03/2026,',
        ), commit=True, date_format=DATE_DMY)
        self.assertEqual(Rock.objects.get().due_date, date(2026, 3, 4))

    def test_optional_columns_may_be_left_out_of_the_file(self):
        plan = self.plan(sheet(
            'Title,Team,Owner email,Due date',
            'Launch site,Leadership,member@a.example,2026-03-31',
        ), commit=True)
        self.assertTrue(plan.applied)
        self.assertEqual(Rock.objects.get().status, Rock.STATUS_ON_TRACK)

    def test_every_row_error_is_reported_with_its_row_and_column(self):
        plan = self.plan(sheet(
            ROCK_HEADER,
            'Good,,Leadership,member@a.example,1,2026,2026-03-31,',
            ',,Leadership,member@a.example,1,2026,2026-03-31,',
            'No team,,Marketing,member@a.example,1,2026,2026-03-31,',
            'Bad date,,Leadership,member@a.example,1,2026,31 March,',
            'Bad status,,Leadership,member@a.example,5,2026,2026-03-31,Late',
            'No dates,,Leadership,member@a.example,1,,,',
            'Bad year,,Leadership,member@a.example,1,99999,2026-03-31,',
            f'{"x" * 256},,Leadership,member@a.example,1,2026,2026-03-31,',
        ))
        self.assertFalse(plan.can_import)
        self.assertEqual(plan.error_rows, 7)
        errors = self.messages(plan)
        self.assertIn((3, 'Title', 'Title is required.'), errors)
        self.assertIn((4, 'Team', 'There is no team called "Marketing" in Alpha Org.'), errors)
        self.assertIn(
            (5, 'Due date',
             '"31 March" is not a date written as YYYY-MM-DD, for example 2026-03-31.'),
            errors,
        )
        self.assertIn((6, 'Quarter', '"5" is not one of: Q1, Q2, Q3, Q4.'), errors)
        self.assertIn(
            (6, 'Status', '"Late" is not one of: On Track, Off Track, Complete, Dropped.'), errors,
        )
        self.assertIn((7, 'Due date', 'Give a due date, or both a quarter and a year.'), errors)
        self.assertTrue(any(row == 8 and column == 'Year' for row, column, _ in errors))
        self.assertIn((9, 'Title', 'Title is longer than 255 characters.'), errors)
        self.assertEqual([planned.row for planned in plan.creates], [2])

    def test_a_year_that_is_not_a_year_is_a_row_error_even_without_a_due_date(self):
        plan = self.plan(sheet(
            ROCK_HEADER,
            'Zero,,Leadership,member@a.example,1,0,,',
            'Huge,,Leadership,member@a.example,1,99999,,',
            'Short,,Leadership,member@a.example,1,26,,',
        ))
        self.assertEqual(
            [(row, column) for row, column, _ in self.messages(plan)],
            [(2, 'Year'), (3, 'Year'), (4, 'Year')],
        )

    def test_nothing_is_created_when_any_row_has_an_error(self):
        plan = self.plan(sheet(
            ROCK_HEADER,
            'Good,,Leadership,member@a.example,1,2026,2026-03-31,',
            'Bad,,Leadership,nobody@a.example,1,2026,2026-03-31,',
        ), commit=True)
        self.assertFalse(plan.applied)
        self.assertFalse(Rock.objects.exists())

    def test_unknown_owner_is_reported_and_not_created(self):
        users_before = User.objects.count()
        plan = self.plan(sheet(
            ROCK_HEADER,
            'One,,Leadership,new@a.example,1,2026,2026-03-31,',
            'Two,,Leadership,New@a.example,1,2026,2026-03-31,',
        ), commit=True)
        self.assertEqual(plan.unknown_owners, {'new@a.example', 'New@a.example'})
        self.assertIn(
            (2, 'Owner email', 'No member of Alpha Org has the email address new@a.example.'),
            self.messages(plan),
        )
        self.assertEqual(User.objects.count(), users_before)
        self.assertFalse(Rock.objects.exists())

    def test_owner_must_be_on_the_team(self):
        plan = self.plan(sheet(
            ROCK_HEADER, 'One,,Leadership,leader@a.example,1,2026,2026-03-31,',
        ))
        self.assertEqual(
            self.messages(plan),
            [(2, 'Owner email', 'leader@a.example is not a member of Leadership.')],
        )
        self.assertEqual(plan.unknown_owners, set())

    def test_email_shared_by_two_members_is_an_error(self):
        twin = User.objects.create_user(username='twin', email='member@a.example')
        Membership.objects.create(user=twin, organization=self.a['org'])
        plan = self.plan(sheet(
            ROCK_HEADER, 'One,,Leadership,member@a.example,1,2026,2026-03-31,',
        ))
        self.assertIn('More than one member', plan.errors[0].message)

    def test_uploading_the_same_file_again_creates_no_duplicates(self):
        data = sheet(
            ROCK_HEADER,
            'Launch site,,Leadership,member@a.example,1,2026,2026-03-31,',
            'Hire a lead,,Leadership,admin@a.example,1,2026,2026-03-31,',
        )
        self.plan(data, commit=True)
        again = self.plan(data, commit=True)
        self.assertFalse(again.can_import)
        self.assertFalse(again.applied)
        self.assertEqual(again.errors, [])
        self.assertEqual(
            [(s.row, s.label) for s in again.skipped], [(2, 'Launch site'), (3, 'Hire a lead')],
        )
        self.assertEqual(
            again.skipped[0].reason, 'Already on this team with this title in that quarter.',
        )
        self.assertEqual(Rock.objects.count(), 2)

    def test_same_title_in_another_quarter_or_team_is_not_a_duplicate(self):
        self.a['member'].profile.teams.add(self.a['other_team'])
        self.plan(sheet(
            ROCK_HEADER, 'Launch site,,Leadership,member@a.example,1,2026,2026-03-31,',
        ), commit=True)
        plan = self.plan(sheet(
            ROCK_HEADER,
            'launch SITE,,Leadership,member@a.example,1,2026,2026-03-31,',
            'Launch site,,Leadership,member@a.example,2,2026,2026-06-30,',
            'Launch site,,Alpha Sales,member@a.example,1,2026,2026-03-31,',
        ), commit=True)
        self.assertEqual([s.row for s in plan.skipped], [2])
        self.assertEqual(Rock.objects.count(), 3)

    def test_a_row_repeated_inside_the_file_is_imported_once(self):
        plan = self.plan(sheet(
            ROCK_HEADER,
            'Launch site,,Leadership,member@a.example,1,2026,2026-03-31,',
            'Launch site,,Leadership,admin@a.example,1,2026,2026-03-31,',
        ), commit=True)
        self.assertEqual([(s.row, s.reason) for s in plan.skipped], [(3, 'Repeats row 2.')])
        self.assertEqual(Rock.objects.count(), 1)

    def test_a_private_rock_the_admin_cannot_see_is_not_given_away(self):
        Rock.objects.create(
            title='Secret plan', owner=self.a['member'], team=self.a['team'], quarter=1, year=2026,
            due_date=date(2026, 3, 31), is_private=True, created_by=self.a['member'],
        )
        plan = self.plan(sheet(
            ROCK_HEADER, 'Secret plan,,Leadership,member@a.example,1,2026,2026-03-31,',
        ))
        self.assertEqual(plan.skipped, [])
        self.assertEqual(len(plan.creates), 1)

    def test_terminology_overrides_are_used(self):
        self.a['org'].terminology = {'rock': 'Rock', 'rocks': 'Rocks'}
        importer = IMPORTERS['rocks'](self.a['org'], self.a['admin'])
        self.assertEqual(importer.label, 'Rocks')

    def test_missing_and_unknown_columns_stop_the_file(self):
        with self.assertRaisesMessage(SheetError, 'The header row is missing: Team, Owner email.'):
            self.plan(sheet('Title,Due date', 'One,2026-03-31'))
        with self.assertRaisesMessage(SheetError, 'does not know: "owner id"'):
            self.plan(sheet(ROCK_HEADER + ',Owner id', 'One,,Leadership,a@b.example,1,2026,,,7'))

    def test_a_row_with_stray_cells_is_an_error(self):
        plan = self.plan(sheet(
            ROCK_HEADER, 'One,,Leadership,member@a.example,1,2026,2026-03-31,,stray',
        ))
        self.assertEqual(
            self.messages(plan), [(2, '', 'This row has more cells than the header row.')],
        )
        self.assertFalse(plan.can_import)

    def test_formula_like_text_is_stored_as_plain_text(self):
        self.plan(sheet(
            ROCK_HEADER,
            '"=HYPERLINK(""http://x"")",+1,Leadership,member@a.example,1,2026,2026-03-31,',
        ), commit=True)
        rock = Rock.objects.get()
        self.assertEqual(rock.title, '=HYPERLINK("http://x")')
        self.assertEqual(rock.description, '+1')


class ToDoImportTest(ImporterTestCase):
    slug = 'todos'

    def test_creates_todos(self):
        plan = self.plan(sheet(
            TODO_HEADER,
            'Send contract,To the supplier,Leadership,member@a.example,2026-01-16,',
            'Book venue,,Leadership,admin@a.example,2026-01-20,Complete',
        ), commit=True)
        self.assertTrue(plan.applied)
        self.assertEqual(plan.counts, {'Actions': 2})
        first, second = ToDo.objects.order_by('pk')
        self.assertEqual(first.title, 'Send contract')
        self.assertEqual(first.description, 'To the supplier')
        self.assertEqual(first.owner, self.a['member'])
        self.assertEqual(first.team, self.a['team'])
        self.assertEqual(first.due_date, date(2026, 1, 16))
        self.assertEqual(first.status, ToDo.STATUS_OPEN)
        self.assertIsNone(first.completed_at)
        self.assertEqual(second.status, ToDo.STATUS_COMPLETE)
        self.assertIsNotNone(second.completed_at)

    def test_dry_run_writes_nothing(self):
        plan = self.plan(sheet(
            TODO_HEADER, 'Send contract,,Leadership,member@a.example,2026-01-16,',
        ))
        self.assertTrue(plan.can_import)
        self.assertFalse(ToDo.objects.exists())

    def test_errors(self):
        plan = self.plan(sheet(
            TODO_HEADER,
            'No due date,,Leadership,member@a.example,,',
            'No owner,,Leadership,,2026-01-16,',
            'Stranger,,Leadership,admin@b.example,2026-01-16,',
            'Off team,,Alpha Sales,member@a.example,2026-01-16,',
            'Bad status,,Leadership,member@a.example,2026-01-16,Doing',
        ), commit=True)
        self.assertEqual(self.messages(plan), [
            (2, 'Due date', 'Due date is required.'),
            (3, 'Owner email', 'Owner email is required.'),
            (4, 'Owner email', 'No member of Alpha Org has the email address admin@b.example.'),
            (5, 'Owner email', 'member@a.example is not a member of Alpha Sales.'),
            (6, 'Status', '"Doing" is not one of: Open, Complete.'),
        ])
        self.assertEqual(plan.unknown_owners, {'admin@b.example'})
        self.assertFalse(ToDo.objects.exists())

    def test_uploading_the_same_file_again_creates_no_duplicates(self):
        data = sheet(TODO_HEADER, 'Send contract,,Leadership,member@a.example,2026-01-16,')
        self.plan(data, commit=True)
        again = self.plan(data, commit=True)
        self.assertFalse(again.applied)
        self.assertEqual(len(again.skipped), 1)
        self.assertIn('Already on this team', again.skipped[0].reason)
        self.assertEqual(ToDo.objects.count(), 1)

    def test_same_title_with_another_due_date_is_not_a_duplicate(self):
        self.plan(sheet(
            TODO_HEADER, 'Weekly report,,Leadership,member@a.example,2026-01-16,',
        ), commit=True)
        self.plan(sheet(
            TODO_HEADER, 'Weekly report,,Leadership,member@a.example,2026-01-23,',
        ), commit=True)
        self.assertEqual(ToDo.objects.count(), 2)


class IssueImportTest(ImporterTestCase):
    slug = 'issues'

    def test_creates_issues_with_their_first_activity(self):
        plan = self.plan(sheet(
            ISSUE_HEADER,
            'Late invoices,Finance are behind,Leadership,,,,',
            'New office,,Leadership,Long-term,In PSR,3,2026',
            'Old one,,Leadership,short_term,Resolved,,,Moved to a new supplier',
        ), commit=True)
        self.assertTrue(plan.applied)
        self.assertEqual(plan.counts, {'Blockers': 3})
        first, second, third = Issue.objects.order_by('pk')
        self.assertEqual(first.title, 'Late invoices')
        self.assertEqual(first.description, 'Finance are behind')
        self.assertEqual(first.originating_team, self.a['team'])
        self.assertEqual(first.created_by, self.a['admin'])
        self.assertEqual(first.issue_type, Issue.TYPE_SHORT_TERM)
        self.assertEqual(first.status, Issue.STATUS_OPEN)
        self.assertEqual(second.issue_type, Issue.TYPE_LONG_TERM)
        self.assertEqual(second.status, Issue.STATUS_IN_IDS)
        self.assertEqual((second.target_quarter, second.target_year), (3, 2026))
        self.assertEqual(third.status, Issue.STATUS_RESOLVED)
        self.assertEqual(third.resolution_notes, 'Moved to a new supplier')
        activity = IssueActivity.objects.get(issue=first)
        self.assertEqual(activity.action, IssueActivity.ACTION_CREATED)
        self.assertEqual(activity.actor, self.a['admin'])
        self.assertEqual(activity.notes, IMPORT_NOTE)
        self.assertEqual(IssueActivity.objects.count(), 3)

    def test_dry_run_writes_nothing(self):
        plan = self.plan(sheet(ISSUE_HEADER, 'Late invoices,,Leadership,,,,'))
        self.assertEqual(
            plan.creates[0].cells, ('Late invoices', 'Leadership', 'Short-term', 'Open'),
        )
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(IssueActivity.objects.exists())

    def test_errors(self):
        plan = self.plan(sheet(
            ISSUE_HEADER,
            ',,Leadership,,,,',
            'No team,,,,,,',
            'Bad type,,Leadership,Medium,,,',
            'Bad quarter,,Leadership,,,7,next year',
            'No target,,Leadership,Long-term,,,',
            'No notes,,Leadership,,Resolved,,',
        ), commit=True)
        self.assertEqual(self.messages(plan), [
            (2, 'Title', 'Title is required.'),
            (3, 'Team', 'Team is required.'),
            (4, 'Type', '"Medium" is not one of: Short-term, Long-term.'),
            (5, 'Target quarter', '"7" is not one of: Q1, Q2, Q3, Q4.'),
            (5, 'Target year', '"next year" is not a whole number.'),
            (6, 'Target quarter', 'Required for a long-term Blocker.'),
            (6, 'Target year', 'Required for a long-term Blocker.'),
            (7, 'Resolution notes', 'Say how it was resolved when the status is Resolved.'),
        ])
        self.assertFalse(Issue.objects.exists())

    def test_uploading_the_same_file_again_creates_no_duplicates(self):
        data = sheet(ISSUE_HEADER, 'Late invoices,,Leadership,,,,')
        self.plan(data, commit=True)
        again = self.plan(data, commit=True)
        self.assertFalse(again.applied)
        self.assertEqual([s.row for s in again.skipped], [2])
        self.assertEqual(Issue.objects.count(), 1)
        self.assertEqual(IssueActivity.objects.count(), 1)


class MetricImportTest(ImporterTestCase):
    slug = 'metrics'

    def test_creates_the_board_its_metrics_and_weekly_values(self):
        plan = self.plan(sheet(
            METRIC_HEADER + ',2026-01-05,2026-01-14',
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30,20',
            'Weekly numbers,Leadership,Churn,leader@a.example,2.5,Below,Percentage,Monthly,,3%',
        ), commit=True)
        self.assertTrue(plan.applied)
        self.assertEqual(plan.counts, {'Metrics Boards': 1, 'Metrics': 2, 'Weekly values': 3})
        board = Scorecard.objects.get()
        self.assertEqual(
            (board.name, board.team, board.is_active), ('Weekly numbers', self.a['team'], True),
        )
        enquiries, churn = ScorecardMetric.objects.order_by('order')
        self.assertEqual(enquiries.name, 'New enquiries')
        self.assertEqual(enquiries.owner, self.a['member'])
        self.assertEqual(enquiries.goal_value, Decimal('25'))
        self.assertEqual(enquiries.goal_direction, ScorecardMetric.DIR_ABOVE)
        self.assertEqual(enquiries.metric_type, ScorecardMetric.TYPE_INTEGER)
        self.assertEqual(enquiries.frequency, ScorecardMetric.FREQ_WEEKLY)
        self.assertEqual((enquiries.order, churn.order), (1, 2))
        self.assertEqual(churn.owner, self.a['leader'])
        self.assertEqual(churn.goal_direction, ScorecardMetric.DIR_BELOW)
        self.assertEqual(churn.metric_type, ScorecardMetric.TYPE_PERCENTAGE)
        self.assertEqual(churn.frequency, ScorecardMetric.FREQ_MONTHLY)
        entries = {
            (entry.metric.name, entry.period_start): entry
            for entry in ScorecardEntry.objects.select_related('metric')
        }
        self.assertEqual(set(entries), {
            ('New enquiries', date(2026, 1, 5)), ('New enquiries', date(2026, 1, 12)),
            ('Churn', date(2026, 1, 12)),
        })
        self.assertTrue(entries['New enquiries', date(2026, 1, 5)].on_track)
        self.assertFalse(entries['New enquiries', date(2026, 1, 12)].on_track)
        self.assertFalse(entries['Churn', date(2026, 1, 12)].on_track)
        self.assertEqual(entries['Churn', date(2026, 1, 12)].value, Decimal('3'))
        self.assertEqual(entries['Churn', date(2026, 1, 12)].entered_by, self.a['admin'])

    def test_dry_run_writes_nothing(self):
        plan = self.plan(sheet(
            METRIC_HEADER + ',2026-01-05',
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
        ))
        self.assertTrue(plan.can_import)
        self.assertEqual(
            plan.creates[0].cells,
            ('Weekly numbers', 'Leadership', 'New enquiries', 'member@a.example', '≥ 25', 1,
             'New metric'),
        )
        self.assertFalse(Scorecard.objects.exists())
        self.assertFalse(ScorecardMetric.objects.exists())
        self.assertFalse(ScorecardEntry.objects.exists())

    def test_metrics_join_an_existing_board_after_its_last_metric(self):
        board = Scorecard.objects.create(name='Weekly numbers', team=self.a['team'])
        ScorecardMetric.objects.create(
            scorecard=board, name='Sales calls', owner=self.a['member'], goal_value=10, order=4,
        )
        plan = self.plan(sheet(
            METRIC_HEADER, 'weekly NUMBERS,Leadership,New enquiries,member@a.example,25,,,',
        ), commit=True)
        self.assertEqual(plan.counts, {'Metrics Boards': 0, 'Metrics': 1, 'Weekly values': 0})
        self.assertEqual(Scorecard.objects.count(), 1)
        self.assertEqual(board.metrics.get(name='New enquiries').order, 5)

    def test_uploading_the_same_file_again_creates_no_duplicates(self):
        data = sheet(
            METRIC_HEADER + ',2026-01-05',
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
        )
        self.plan(data, commit=True)
        again = self.plan(data, commit=True)
        self.assertFalse(again.applied)
        self.assertEqual([s.row for s in again.skipped], [2])
        self.assertEqual(Scorecard.objects.count(), 1)
        self.assertEqual(ScorecardMetric.objects.count(), 1)
        self.assertEqual(ScorecardEntry.objects.count(), 1)

    def test_an_existing_metric_gains_only_the_weeks_it_lacks(self):
        self.plan(sheet(
            METRIC_HEADER + ',2026-01-05',
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
        ), commit=True)
        plan = self.plan(sheet(
            METRIC_HEADER + ',2026-01-05,2026-01-12',
            'Weekly numbers,Leadership,New enquiries,admin@a.example,99,,,,31,40',
        ), commit=True)
        self.assertTrue(plan.applied)
        self.assertEqual(plan.counts, {'Metrics Boards': 0, 'Metrics': 0, 'Weekly values': 1})
        self.assertIn('Already exists', plan.creates[0].cells[-1])
        metric = ScorecardMetric.objects.get()
        self.assertEqual(metric.owner, self.a['member'])
        self.assertEqual(metric.goal_value, Decimal('25'))
        values = dict(metric.entries.values_list('period_start', 'value'))
        self.assertEqual(
            values, {date(2026, 1, 5): Decimal('30'), date(2026, 1, 12): Decimal('40')},
        )

    def test_errors(self):
        plan = self.plan(sheet(
            METRIC_HEADER + ',2026-01-05',
            'Weekly numbers,Leadership,No goal,member@a.example,,,,,1',
            'Weekly numbers,Leadership,Bad goal,member@a.example,lots,,,,1',
            'Weekly numbers,Leadership,Bad value,member@a.example,5,,,,n/a',
            'Weekly numbers,Leadership,Bad words,member@a.example,5,Sideways,Text,Daily,1',
            'Weekly numbers,Leadership,Stranger,member@b.example,5,,,,1',
            'Weekly numbers,Leadership,Too precise,member@a.example,0.123456,,,,1',
            'Weekly numbers,Leadership,Too big,member@a.example,5,,,,1234567890123',
        ), commit=True)
        errors = self.messages(plan)
        self.assertIn((2, 'Goal', 'Goal is required.'), errors)
        self.assertIn((3, 'Goal', '"lots" is not a number.'), errors)
        self.assertIn((4, '2026-01-05', '"n/a" is not a number.'), errors)
        self.assertIn(
            (5, 'Goal direction', '"Sideways" is not one of: Above, Below, Equal.'), errors,
        )
        self.assertIn((5, 'Type', '"Text" is not one of: Integer, Float, Percentage.'), errors)
        self.assertIn((5, 'Frequency', '"Daily" is not one of: Weekly, Monthly.'), errors)
        self.assertIn(
            (6, 'Owner email', 'No member of Alpha Org has the email address member@b.example.'),
            errors,
        )
        self.assertTrue(any(row == 7 and column == 'Goal' for row, column, _ in errors))
        self.assertTrue(any(row == 8 and column == '2026-01-05' for row, column, _ in errors))
        self.assertEqual(plan.error_rows, 7)
        self.assertFalse(Scorecard.objects.exists())

    def test_two_columns_in_the_same_week_stop_the_file(self):
        with self.assertRaisesMessage(SheetError, 'in the week starting 2026-01-05'):
            self.plan(sheet(
                METRIC_HEADER + ',2026-01-05,2026-01-07',
                'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30,31',
            ))

    def test_a_week_far_in_the_past_or_future_stops_the_file(self):
        for heading in ('1999-12-27', '0001-01-01', '2999-01-01'):
            with self.subTest(heading=heading), self.assertRaisesMessage(SheetError, heading):
                self.plan(sheet(
                    f'{METRIC_HEADER},{heading}',
                    'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
                ))

    def test_a_board_renamed_to_another_heading_keeps_the_default_heading(self):
        self.a['org'].terminology = {'scorecard': 'Team', 'scorecards': 'Teams'}
        self.a['org'].save()
        importer = IMPORTERS['metrics'](self.a['org'], self.a['admin'])
        self.assertEqual(importer.template_headers()[:2], ['Metrics Board', 'Team'])

    def test_week_headings_follow_the_chosen_date_format(self):
        self.plan(sheet(
            METRIC_HEADER + ',05/01/2026',
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
        ), commit=True, date_format=DATE_DMY)
        self.assertEqual(ScorecardEntry.objects.get().period_start, date(2026, 1, 5))

    def test_the_board_column_takes_the_organisations_own_word(self):
        self.a['org'].terminology = {'scorecard': 'Scoreboard', 'scorecards': 'Scoreboards'}
        self.a['org'].save()
        importer = IMPORTERS['metrics'](self.a['org'], self.a['admin'])
        self.assertEqual(importer.template_headers()[0], 'Scoreboard')
        for heading in ('Scoreboard', 'Metrics Board'):
            with self.subTest(heading=heading):
                plan = self.plan(sheet(
                    METRIC_HEADER.replace('Metrics Board', heading),
                    'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,',
                ))
                self.assertEqual(plan.counts['Scoreboards'], 1)
        with self.assertRaisesMessage(SheetError, 'mean the same column'):
            self.plan(sheet(
                'Scoreboard,' + METRIC_HEADER,
                'x,Weekly numbers,Leadership,New enquiries,member@a.example,25,,,',
            ))

    def test_a_metric_repeated_inside_the_file_is_imported_once(self):
        plan = self.plan(sheet(
            METRIC_HEADER,
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,',
            'Weekly numbers,Leadership,new enquiries,member@a.example,30,,,',
        ), commit=True)
        self.assertEqual([s.reason for s in plan.skipped], ['Repeats row 2.'])
        self.assertEqual(Scorecard.objects.count(), 1)
        self.assertEqual(ScorecardMetric.objects.count(), 1)


class ImportIsolationTest(ImporterTestCase):
    """An import reads and writes one organisation, whatever the file says."""

    slug = 'rocks'

    def test_another_organisations_team_is_not_found(self):
        plan = self.plan(sheet(
            ROCK_HEADER, 'One,,Beta Sales,member@a.example,1,2026,2026-03-31,',
        ), commit=True)
        self.assertEqual(
            self.messages(plan),
            [(2, 'Team', 'There is no team called "Beta Sales" in Alpha Org.')],
        )
        self.assertFalse(Rock.objects.exists())

    def test_another_organisations_member_is_not_an_owner(self):
        self.b['member'].profile.teams.add(self.a['team'])
        plan = self.plan(sheet(
            ROCK_HEADER, 'One,,Leadership,member@b.example,1,2026,2026-03-31,',
        ), commit=True)
        self.assertEqual(plan.unknown_owners, {'member@b.example'})
        self.assertFalse(Rock.objects.exists())

    def test_a_shared_team_name_resolves_to_the_importing_organisation(self):
        self.plan(sheet(
            ROCK_HEADER, 'One,,Leadership,member@a.example,1,2026,2026-03-31,',
        ), commit=True)
        rock = Rock.objects.get()
        self.assertEqual(rock.team, self.a['team'])
        self.assertFalse(Rock.objects.filter(team__organization=self.b['org']).exists())

    def test_another_organisations_records_are_not_duplicates(self):
        Rock.objects.create(
            title='One', owner=self.b['member'], team=self.b['team'], quarter=1, year=2026,
            due_date=date(2026, 3, 31),
        )
        plan = self.plan(sheet(
            ROCK_HEADER, 'One,,Leadership,member@a.example,1,2026,2026-03-31,',
        ))
        self.assertEqual(plan.skipped, [])
        self.assertEqual(len(plan.creates), 1)

    def test_metrics_never_join_another_organisations_board(self):
        theirs = Scorecard.objects.create(name='Weekly numbers', team=self.b['team'])
        metric = ScorecardMetric.objects.create(
            scorecard=theirs, name='New enquiries', owner=self.b['member'], goal_value=1,
        )
        _, plan = run_import('metrics', self.a['org'], self.a['admin'], sheet(
            METRIC_HEADER + ',2026-01-05',
            'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
        ), commit=True)
        self.assertEqual(plan.counts, {'Metrics Boards': 1, 'Metrics': 1, 'Weekly values': 1})
        self.assertEqual(theirs.metrics.count(), 1)
        self.assertFalse(metric.entries.exists())
        self.assertEqual(Scorecard.objects.filter(team__organization=self.a['org']).count(), 1)

    def test_an_id_column_is_refused(self):
        for heading in ('id', 'Team id', 'owner_id'):
            with self.subTest(heading=heading), self.assertRaises(SheetError):
                self.plan(sheet(
                    f'{ROCK_HEADER},{heading}',
                    f'One,,Leadership,member@a.example,1,2026,2026-03-31,,{self.b["team"].pk}',
                ))


@override_settings(IMPORT_MAX_BYTES=4096, IMPORT_MAX_ROWS=5)
class SpreadsheetImportViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = make_org('Alpha')
        cls.b = make_org('Beta')
        cls.url = reverse('accounts:org_import')
        cls.preview_url = reverse('accounts:org_import_preview')
        cls.template_url = reverse('accounts:org_import_template', args=['rocks'])

    action = 'organization.spreadsheet_imported'

    def setUp(self):
        self.client.force_login(self.a['admin'])

    def upload(
        self, data, record_type='rocks', name='rocks.csv', date_format=DATE_ISO, client=None,
    ):
        return (client or self.client).post(self.url, {
            'record_type': record_type, 'date_format': date_format,
            'file': SimpleUploadedFile(name, data, content_type='text/csv'),
        })

    good = sheet(ROCK_HEADER, 'Launch site,,Leadership,member@a.example,1,2026,2026-03-31,')
    bad = sheet(
        ROCK_HEADER,
        'Launch site,,Leadership,member@a.example,1,2026,2026-03-31,',
        '<b>Bold</b>,,Leadership,ghost@a.example,1,2026,2026-03-31,',
    )

    def test_urls(self):
        self.assertEqual(self.url, '/org/import/')
        self.assertEqual(self.preview_url, '/org/import/preview/')
        self.assertEqual(self.template_url, '/org/import/rocks/template/')

    def test_anonymous_is_redirected_to_login(self):
        self.client.logout()
        for url in (self.url, self.preview_url, self.template_url):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 302)
                self.assertIn('/accounts/login/', resp['Location'])
        self.assertEqual(self.upload(self.good).status_code, 302)
        self.assertFalse(Rock.objects.exists())

    def test_members_and_team_leaders_are_forbidden(self):
        for person in ('member', 'leader'):
            self.client.force_login(self.a[person])
            for url in (self.url, self.preview_url, self.template_url):
                with self.subTest(person=person, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)
            with self.subTest(person=person, method='POST'):
                self.assertEqual(self.upload(self.good).status_code, 403)
                resp = self.client.post(self.preview_url, {'confirm': '1'})
                self.assertEqual(resp.status_code, 403)
        self.assertFalse(Rock.objects.exists())

    def test_an_admin_elsewhere_is_forbidden_in_an_organisation_they_only_belong_to(self):
        Membership.objects.create(user=self.a['admin'], organization=self.b['org'])
        session = self.client.session
        session[SESSION_ORG_KEY] = self.b['org'].pk
        session.save()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.upload(self.good).status_code, 403)

    def test_user_without_organisation_is_sent_to_org_setup(self):
        root = User.objects.create_superuser(username='root', password='pw')
        self.client.force_login(root)
        resp = self.client.get(self.url)
        self.assertRedirects(resp, reverse('accounts:org_setup'), fetch_redirect_response=False)

    def test_admin_sees_the_templates_in_the_organisations_words(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'accounts/org_import.html')
        for text in ('Priorities', 'Metrics', 'Actions', 'Blockers', 'Owner email', 'Alpha Sales',
                     'Up to 4 KB and 5 rows', 'multipart/form-data', 'csrfmiddlewaretoken'):
            with self.subTest(text=text):
                self.assertContains(resp, text)
        self.assertNotContains(resp, 'Beta Sales')
        for slug in IMPORTERS:
            self.assertContains(resp, reverse('accounts:org_import_template', args=[slug]))

    def test_the_organisation_page_links_to_the_import_for_admins_only(self):
        resp = self.client.get(reverse('accounts:org_detail'))
        self.assertContains(resp, self.url)
        self.client.force_login(self.a['member'])
        resp = self.client.get(reverse('accounts:org_detail'))
        self.assertNotContains(resp, self.url)

    def test_template_download_for_each_record_type(self):
        class Wednesday(date):
            @classmethod
            def today(cls):
                return cls(2026, 1, 14)

        weeks = ['2026-01-05', '2026-01-12']
        patcher = mock.patch('apps.accounts.spreadsheet_import.importers.date', Wednesday)
        patcher.start()
        self.addCleanup(patcher.stop)
        expected = {
            'rocks': ROCK_HEADER.split(','),
            'todos': TODO_HEADER.split(','),
            'issues': ISSUE_HEADER.split(','),
            'metrics': METRIC_HEADER.split(',') + weeks,
        }
        self.assertEqual(set(expected), set(IMPORTERS))
        for slug, headers in expected.items():
            with self.subTest(slug=slug):
                resp = self.client.get(reverse('accounts:org_import_template', args=[slug]))
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp['Content-Type'], 'text/csv; charset=utf-8')
                self.assertEqual(
                    resp['Content-Disposition'],
                    f'attachment; filename="{slug}-import-template.csv"',
                )
                self.assertTrue(resp.content.startswith(b'\xef\xbb\xbf'))
                rows = list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))
                self.assertEqual(rows, [headers])

    def test_a_downloaded_template_with_rows_added_imports(self):
        template = self.client.get(self.template_url).content
        row = b'Launch site,,Leadership,member@a.example,,,2026-03-31,\r\n'
        resp = self.upload(template + row)
        self.assertRedirects(resp, self.preview_url)

    def test_unknown_template_is_not_found(self):
        self.assertEqual(self.client.get('/org/import/users/template/').status_code, 404)

    def test_upload_is_checked_and_previewed_without_writing(self):
        resp = self.upload(self.good, name='Q1 priorities.CSV')
        self.assertRedirects(resp, self.preview_url)
        self.assertFalse(Rock.objects.exists())
        resp = self.client.get(self.preview_url)
        self.assertTemplateUsed(resp, 'accounts/org_import_preview.html')
        self.assertContains(resp, 'Q1 priorities.CSV')
        self.assertContains(resp, 'Nothing has been saved yet')
        self.assertContains(resp, 'Launch site')
        self.assertContains(resp, 'name="confirm"')
        self.assertTrue(resp.context['plan'].can_import)
        self.assertFalse(Rock.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action=self.action).exists())

    def test_preview_lists_every_error_and_offers_no_import(self):
        self.upload(self.bad)
        resp = self.client.get(self.preview_url)
        self.assertContains(resp, 'has the email address ghost@a.example.')
        self.assertContains(resp, '<td>3</td>', html=True)
        self.assertContains(resp, 'Owners who are not members of Alpha Org')
        self.assertContains(resp, 'cannot be imported until every error')
        self.assertNotContains(resp, 'name="confirm"')
        self.assertNotContains(resp, '<b>Bold</b>')

    def test_text_from_the_file_is_escaped_in_the_preview(self):
        self.upload(sheet(
            ROCK_HEADER,
            '<script>alert(1)</script>,,Leadership,member@a.example,1,2026,2026-03-31,',
        ), name='<i>x</i>.csv')
        resp = self.client.get(self.preview_url)
        self.assertContains(resp, '&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotContains(resp, '<script>alert(1)</script>')
        self.assertNotContains(resp, '<i>x</i>')

    def test_confirm_imports_records_the_event_and_clears_the_upload(self):
        self.upload(self.good)
        digest = self.client.session[SESSION_KEY]['digest']
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest}, follow=True)
        self.assertRedirects(resp, self.url)
        self.assertContains(resp, 'Import complete. Priorities created: 1.')
        rock = Rock.objects.get()
        self.assertEqual(rock.team, self.a['team'])
        self.assertEqual(rock.created_by, self.a['admin'])
        self.assertNotIn(SESSION_KEY, self.client.session)
        event = AuditEvent.objects.get(action=self.action)
        self.assertEqual(event.organization, self.a['org'])
        self.assertEqual(event.actor, self.a['admin'])
        self.assertEqual(event.details['record_type'], 'rocks')
        self.assertEqual(event.details['filename'], 'rocks.csv')
        self.assertEqual(event.details['sha256'], digest)
        self.assertEqual(event.details['created'], {'rocks': 1})
        self.assertEqual(event.details['created_ids'], {'rocks': [rock.pk]})
        self.assertEqual(event.details['rows'], 1)

    def test_confirming_twice_imports_once(self):
        self.upload(self.good)
        digest = self.client.session[SESSION_KEY]['digest']
        self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.assertRedirects(resp, self.url)
        self.assertEqual(Rock.objects.count(), 1)

    def test_uploading_the_same_file_after_importing_previews_nothing_new(self):
        self.upload(self.good)
        digest = self.client.session[SESSION_KEY]['digest']
        self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.upload(self.good)
        resp = self.client.get(self.preview_url)
        self.assertContains(resp, 'There is nothing new in this file')
        self.assertContains(resp, 'Already on this team with this title in that quarter.')
        self.assertNotContains(resp, 'name="confirm"')
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Rock.objects.count(), 1)

    def test_confirming_a_file_with_errors_imports_nothing(self):
        self.upload(self.bad)
        digest = self.client.session[SESSION_KEY]['digest']
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Nothing was imported.')
        self.assertFalse(Rock.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action=self.action).exists())

    def test_confirm_checks_again_and_stops_if_the_organisation_changed(self):
        self.upload(self.good)
        digest = self.client.session[SESSION_KEY]['digest']
        self.a['team'].name = 'Directors'
        self.a['team'].save()
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.assertContains(resp, 'There is no team called &quot;Leadership&quot;')
        self.assertFalse(Rock.objects.exists())

    def test_confirm_needs_the_digest_of_the_file_that_was_previewed(self):
        self.upload(self.good)
        for data in ({'confirm': '1'}, {'confirm': '1', 'digest': 'abc'}):
            with self.subTest(data=data):
                resp = self.client.post(self.preview_url, data)
                self.assertRedirects(resp, self.preview_url)
        self.assertFalse(Rock.objects.exists())
        self.assertIn(SESSION_KEY, self.client.session)

    def test_cancel_discards_the_upload(self):
        self.upload(self.good)
        resp = self.client.post(self.preview_url, {'cancel': '1'})
        self.assertRedirects(resp, self.url)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(Rock.objects.exists())

    def test_preview_and_confirm_without_an_upload_go_back_to_the_start(self):
        self.assertRedirects(self.client.get(self.preview_url), self.url)
        self.assertRedirects(self.client.post(self.preview_url, {'confirm': '1'}), self.url)

    def test_an_upload_checked_for_one_organisation_is_never_imported_into_another(self):
        Membership.objects.create(
            user=self.a['admin'], organization=self.b['org'], role=Membership.ROLE_ADMIN,
        )
        self.a['member'].profile.teams.add(self.b['team'])
        Membership.objects.create(user=self.a['member'], organization=self.b['org'])
        self.upload(self.good)
        digest = self.client.session[SESSION_KEY]['digest']
        self.client.post(reverse('accounts:org_switch', args=[self.b['org'].pk]))
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.assertRedirects(resp, self.url)
        self.assertFalse(Rock.objects.exists())
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_an_upload_left_too_long_is_forgotten(self):
        self.upload(self.good)
        session = self.client.session
        pending = session[SESSION_KEY]
        pending['uploaded_at'] -= PENDING_MAX_AGE + 1
        session[SESSION_KEY] = pending
        session.save()
        resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': pending['digest']})
        self.assertRedirects(resp, self.url)
        self.assertFalse(Rock.objects.exists())
        self.assertNotIn(SESSION_KEY, self.client.session)

    @override_settings(ALLOWED_HOSTS=['testserver', 'beta.example.test'])
    def test_an_upload_is_not_carried_to_an_organisations_own_hostname(self):
        OrganizationDomain.objects.create(organization=self.b['org'], hostname='beta.example.test')
        Membership.objects.create(
            user=self.a['admin'], organization=self.b['org'], role=Membership.ROLE_ADMIN,
        )
        Membership.objects.create(user=self.a['member'], organization=self.b['org'])
        self.a['member'].profile.teams.add(self.b['team'])
        self.upload(self.good)
        digest = self.client.session[SESSION_KEY]['digest']
        resp = self.client.post(
            self.preview_url, {'confirm': '1', 'digest': digest}, HTTP_HOST='beta.example.test',
        )
        self.assertRedirects(resp, self.url, fetch_redirect_response=False)
        self.assertFalse(Rock.objects.exists())

    def test_the_page_and_preview_use_renamed_terms(self):
        self.a['org'].terminology = {
            'rock': 'Goal', 'rocks': 'Goals', 'todo': 'Task', 'todos': 'Tasks',
            'issue': 'Risk', 'issues': 'Risks', 'scorecard': 'Scoreboard',
            'scorecards': 'Scoreboards',
        }
        self.a['org'].save()
        resp = self.client.get(self.url)
        for word in ('Goals', 'Tasks', 'Risks', 'Scoreboard'):
            with self.subTest(word=word):
                self.assertContains(resp, word)
        for word in ('Priorities', 'Actions', 'Blockers', 'Metrics Board'):
            with self.subTest(word=word):
                self.assertNotContains(resp, word)
        self.upload(self.good)
        resp = self.client.get(self.preview_url)
        self.assertContains(resp, 'Goals')
        self.assertNotContains(resp, 'Priorities')

    def test_upload_rejects_what_is_not_a_usable_csv_file(self):
        cases = [
            ('a spreadsheet', self.good, 'rocks.xlsx', 'Upload a CSV file.'),
            ('too large', self.good + b'x' * 5000, 'rocks.csv', 'larger than the 4 KB limit'),
            ('too many rows', sheet(ROCK_HEADER, *['a,,b,c,1,2026,,'] * 6), 'rocks.csv',
             'more than 5 rows'),
            ('not utf-8', 'Title\nCafé\n'.encode('latin-1'), 'rocks.csv', 'not saved as UTF-8'),
            ('wrong columns', sheet('Name,Team', 'a,b'), 'rocks.csv', 'does not know'),
            ('no rows', sheet(ROCK_HEADER), 'rocks.csv', 'no rows beneath it'),
        ]
        for label, data, name, message in cases:
            with self.subTest(label):
                resp = self.upload(data, name=name)
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, message)
                self.assertNotIn(SESSION_KEY, self.client.session)

    def test_upload_rejects_an_unknown_record_type_or_date_format(self):
        self.assertEqual(self.upload(self.good, record_type='users').status_code, 200)
        self.assertEqual(self.upload(self.good, date_format='ymd').status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_upload_and_confirm_need_a_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.a['admin'])
        self.assertEqual(self.upload(self.good, client=client).status_code, 403)
        self.assertEqual(client.post(self.preview_url, {'confirm': '1'}).status_code, 403)
        self.assertEqual(client.post(self.preview_url, {'cancel': '1'}).status_code, 403)

    def test_a_byte_order_mark_and_semicolons_are_accepted(self):
        data = b'\xef\xbb\xbf' + self.good.replace(b',', b';')
        self.assertRedirects(self.upload(data), self.preview_url)
        digest = self.client.session[SESSION_KEY]['digest']
        self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
        self.assertEqual(Rock.objects.get().title, 'Launch site')

    def test_each_record_type_goes_through_the_whole_flow(self):
        files = {
            'todos': sheet(TODO_HEADER, 'Send contract,,Leadership,member@a.example,2026-01-16,'),
            'issues': sheet(ISSUE_HEADER, 'Late invoices,,Leadership,,,,'),
            'metrics': sheet(
                METRIC_HEADER + ',2026-01-05',
                'Weekly numbers,Leadership,New enquiries,member@a.example,25,,,,30',
            ),
        }
        for slug, data in files.items():
            with self.subTest(slug=slug):
                self.assertRedirects(self.upload(data, record_type=slug), self.preview_url)
                self.assertEqual(self.client.get(self.preview_url).status_code, 200)
                digest = self.client.session[SESSION_KEY]['digest']
                resp = self.client.post(self.preview_url, {'confirm': '1', 'digest': digest})
                self.assertRedirects(resp, self.url)
        self.assertEqual(ToDo.objects.count(), 1)
        self.assertEqual(Issue.objects.count(), 1)
        self.assertEqual(ScorecardEntry.objects.count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action=self.action).count(), 3)

    def test_a_long_preview_shows_the_first_rows_and_counts_the_rest(self):
        with override_settings(IMPORT_MAX_ROWS=100, IMPORT_MAX_BYTES=100_000):
            rows = [f'Rock {n},,Leadership,member@a.example,1,2026,2026-03-31,' for n in range(60)]
            self.upload(sheet(ROCK_HEADER, *rows))
            resp = self.client.get(self.preview_url)
        self.assertEqual(len(resp.context['creates']), 50)
        self.assertContains(resp, 'And 10 more.')
