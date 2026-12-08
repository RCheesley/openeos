from datetime import date, timedelta
from io import StringIO

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.contrib.auth.models import User

from apps.accounts.models import Membership, Organization, Team
from apps.meetings.models import Meeting
from apps.todos.models import ToDo


class SendDailyNotificationsTest(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Cmd Org')
        self.team = Team.objects.create(organization=self.org, name='Cmd Team')
        self.user = User.objects.create_user(
            username='cronuser', email='cron@example.com', password='pw'
        )
        Membership.objects.create(user=self.user, organization=self.org)
        self.user.profile.teams.add(self.team)

    def test_sends_digest_for_overdue_todo(self):
        ToDo.objects.create(
            title='Late thing', owner=self.user, team=self.team,
            due_date=date.today() - timedelta(days=1),
        )
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Late thing', mail.outbox[0].body)

    def test_no_digest_for_todo_not_yet_due(self):
        ToDo.objects.create(
            title='Future thing', owner=self.user, team=self.team,
            due_date=date.today() + timedelta(days=1),
        )
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 0)

    def test_no_digest_for_completed_todo(self):
        todo = ToDo.objects.create(
            title='Done thing', owner=self.user, team=self.team,
            due_date=date.today() - timedelta(days=1),
        )
        todo.mark_complete()
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 0)

    def test_one_digest_per_owner_for_multiple_overdue_todos(self):
        ToDo.objects.create(title='A', owner=self.user, team=self.team, due_date=date.today() - timedelta(days=1))
        ToDo.objects.create(title='B', owner=self.user, team=self.team, due_date=date.today() - timedelta(days=2))
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('A', mail.outbox[0].body)
        self.assertIn('B', mail.outbox[0].body)

    def test_sends_reminder_for_meeting_scheduled_today(self):
        Meeting.objects.create(team=self.team, scheduled_date=date.today())
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Cmd Team', mail.outbox[0].subject)

    def test_no_reminder_for_meeting_scheduled_another_day(self):
        Meeting.objects.create(team=self.team, scheduled_date=date.today() + timedelta(days=1))
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 0)

    def test_no_reminder_for_completed_meeting_today(self):
        Meeting.objects.create(
            team=self.team, scheduled_date=date.today(), status=Meeting.STATUS_COMPLETE
        )
        call_command('send_daily_notifications')
        self.assertEqual(len(mail.outbox), 0)


class SendDailyNotificationsWritableCheckTest(TestCase):
    """One overdue To-Do and one meeting today in each of two organisations."""

    CHECKS = 'apps.accounts.tests.test_writable'

    def setUp(self):
        for name in ('Open', 'Held'):
            org = Organization.objects.create(name=f'{name} Org')
            team = Team.objects.create(organization=org, name=f'{name} Team')
            user = User.objects.create_user(
                username=name.lower(), email=f'{name.lower()}@example.com', password='pw'
            )
            Membership.objects.create(user=user, organization=org)
            user.profile.teams.add(team)
            ToDo.objects.create(
                title=f'{name} late thing', owner=user, team=team,
                due_date=date.today() - timedelta(days=1),
            )
            Meeting.objects.create(team=team, scheduled_date=date.today())

    def run_command(self):
        out = StringIO()
        call_command('send_daily_notifications', stdout=out)
        return out.getvalue()

    def recipients(self):
        return sorted({address for message in mail.outbox for address in message.to})

    def test_every_organisation_is_notified_when_the_setting_is_empty(self):
        output = self.run_command()
        self.assertEqual(len(mail.outbox), 4)
        self.assertNotIn('Skipped', output)

    @override_settings(ORGANIZATION_WRITABLE_CHECK=f'{CHECKS}.only_open_orgs')
    def test_organisations_that_are_not_writable_are_skipped_and_counted(self):
        output = self.run_command()
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(self.recipients(), ['open@example.com'])
        self.assertIn('Sent 1 overdue To-Do digest(s) and 1 meeting reminder(s).', output)
        self.assertIn('Skipped 1 organisation(s) that are not writable.', output)

    @override_settings(ORGANIZATION_WRITABLE_CHECK=f'{CHECKS}.always_raises')
    def test_a_check_that_raises_does_not_stop_the_run(self):
        with self.assertLogs('apps.accounts.writable', level='ERROR'):
            output = self.run_command()
        self.assertEqual(len(mail.outbox), 4)
        self.assertNotIn('Skipped', output)

    @override_settings(ORGANIZATION_WRITABLE_CHECK='no.such.module.check')
    def test_a_path_that_cannot_be_loaded_does_not_stop_the_run(self):
        with self.assertLogs('apps.accounts.writable', level='ERROR'):
            output = self.run_command()
        self.assertEqual(len(mail.outbox), 4)
        self.assertIn('Sent 2 overdue To-Do digest(s) and 2 meeting reminder(s).', output)
