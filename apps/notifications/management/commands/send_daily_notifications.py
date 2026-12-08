from datetime import date
from itertools import groupby

from django.core.management.base import BaseCommand

from apps.accounts.writable import is_org_writable
from apps.meetings.models import Meeting
from apps.notifications.emails import send_meeting_reminder, send_overdue_todo_digest
from apps.todos.models import ToDo


class Command(BaseCommand):
    help = (
        "Send the daily overdue To-Do digest and today's meeting reminders. "
        "Intended to run once per day via an external scheduler (cron, systemd timer, "
        "a hosting platform's scheduled jobs, etc.) — see DevOps docs. Organisations that "
        "ORGANIZATION_WRITABLE_CHECK says are not writable are skipped."
    )

    def handle(self, *args, **options):
        self._writable = {}
        digest_count = self._send_overdue_digests()
        reminder_count = self._send_meeting_reminders()
        self.stdout.write(self.style.SUCCESS(
            f'Sent {digest_count} overdue To-Do digest(s) and {reminder_count} meeting reminder(s).'
        ))
        skipped = list(self._writable.values()).count(False)
        if skipped:
            self.stdout.write(f'Skipped {skipped} organisation(s) that are not writable.')

    def _is_writable(self, organization):
        # Asked once per organisation per run, as the deployment's check may be a query.
        if organization.pk not in self._writable:
            self._writable[organization.pk] = is_org_writable(organization)
        return self._writable[organization.pk]

    def _send_overdue_digests(self):
        # One digest per organisation per owner, so each email links to that
        # organisation's own domain.
        overdue = (
            ToDo.objects
            .filter(status=ToDo.STATUS_OPEN, due_date__lt=date.today())
            .select_related('owner', 'team__organization')
            .order_by('owner_id', 'team__organization_id', 'due_date')
        )
        sent = 0
        for (owner, org), todos in groupby(overdue, key=lambda t: (t.owner, t.team.organization)):
            if not self._is_writable(org):
                continue
            if send_overdue_todo_digest(owner, list(todos), organization=org):
                sent += 1
        return sent

    def _send_meeting_reminders(self):
        meetings = (
            Meeting.objects
            .filter(scheduled_date=date.today(), status=Meeting.STATUS_SCHEDULED)
            .select_related('team__organization')
        )
        sent = 0
        for meeting in meetings:
            if not self._is_writable(meeting.team.organization):
                continue
            members = meeting.team.members.select_related('user')
            for profile in members:
                if send_meeting_reminder(profile.user, meeting):
                    sent += 1
        return sent
