"""Import records into the active organisation from CSV files.

The flow is upload, preview, confirm. The upload is checked and held in the
admin's session; the preview is a dry run that writes nothing; confirming
runs the same checks again and creates every record in one transaction.
"""
import codecs
import csv
import hashlib
import time

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views import View
from django.views.generic import FormView

from apps.audit.services import record

from .models import Team
from .scoping import get_active_org, is_org_admin
from .spreadsheet_import import (
    DATE_FORMAT_CHOICES, DATE_FORMATS, DATE_ISO, IMPORTERS, SheetError, run_import, size_label,
)

SESSION_KEY = 'spreadsheet_import'
PREVIEW_ROWS = 50
# An upload that is checked and then left is forgotten after this many seconds.
PENDING_MAX_AGE = 60 * 60
FILENAME_MAX_LENGTH = 200


class OrgAdminImportMixin(LoginRequiredMixin):
    """Open to superusers and admins of the active organisation only."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.org = get_active_org(request)
        if self.org is None:
            return redirect('accounts:org_setup')
        if not is_org_admin(request.user, self.org):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def importers(self):
        return [cls(self.org, self.request.user) for cls in IMPORTERS.values()]


class SpreadsheetUploadForm(forms.Form):
    record_type = forms.ChoiceField(
        label='What the file holds',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    file = forms.FileField(
        label='CSV file',
        widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.csv,text/csv'}),
    )
    date_format = forms.ChoiceField(
        label='How dates are written in the file', choices=DATE_FORMAT_CHOICES, initial=DATE_ISO,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    def __init__(self, *args, importers, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['record_type'].choices = [(i.slug, i.label) for i in importers]

    def clean_file(self):
        upload = self.cleaned_data['file']
        if not upload.name.lower().endswith('.csv'):
            raise forms.ValidationError(
                'Upload a CSV file. In your spreadsheet, save the sheet as CSV first.'
            )
        if upload.size > settings.IMPORT_MAX_BYTES:
            limit = size_label(settings.IMPORT_MAX_BYTES)
            raise forms.ValidationError(f'The file is larger than the {limit} limit.')
        return upload


class SpreadsheetImportView(OrgAdminImportMixin, FormView):
    """Explain the templates and take an upload for checking."""

    template_name = 'accounts/org_import.html'
    form_class = SpreadsheetUploadForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['importers'] = self.importers()
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update({
            'org': self.org,
            'importers': self.importers(),
            'teams': Team.objects.filter(organization=self.org).order_by('name'),
            'max_size': size_label(settings.IMPORT_MAX_BYTES),
            'max_rows': settings.IMPORT_MAX_ROWS,
        })
        return ctx

    def form_valid(self, form):
        upload = form.cleaned_data['file']
        data = upload.read(settings.IMPORT_MAX_BYTES + 1)
        slug = form.cleaned_data['record_type']
        date_format = form.cleaned_data['date_format']
        try:
            run_import(slug, self.org, self.request.user, data, date_format)
        except SheetError as exc:
            form.add_error('file', str(exc))
            return self.form_invalid(form)
        self.request.session[SESSION_KEY] = {
            'org': self.org.pk,
            'record_type': slug,
            'date_format': date_format,
            'filename': upload.name[:FILENAME_MAX_LENGTH],
            'text': data.decode('utf-8-sig'),
            'digest': hashlib.sha256(data).hexdigest(),
            'uploaded_at': time.time(),
        }
        return redirect('accounts:org_import_preview')


class SpreadsheetImportPreviewView(OrgAdminImportMixin, View):
    """GET: the dry run. POST: import the checked file, or discard it."""

    template_name = 'accounts/org_import_preview.html'

    def pending(self):
        """The upload waiting in this session, if it was made for the active organisation."""
        pending = self.request.session.get(SESSION_KEY)
        if not isinstance(pending, dict):
            return None
        if (
            pending.get('org') != self.org.pk
            or pending.get('record_type') not in IMPORTERS
            or pending.get('date_format') not in DATE_FORMATS
            or time.time() - pending.get('uploaded_at', 0) > PENDING_MAX_AGE
        ):
            self.discard()
            return None
        return pending

    def discard(self):
        self.request.session.pop(SESSION_KEY, None)

    def run(self, pending, commit=False):
        return run_import(
            pending['record_type'], self.org, self.request.user,
            pending['text'].encode('utf-8'), pending['date_format'], commit=commit,
        )

    def get(self, request):
        pending = self.pending()
        if pending is None:
            return redirect('accounts:org_import')
        try:
            importer, plan = self.run(pending)
        except SheetError as exc:
            return self.start_again(str(exc))
        return self.render(pending, importer, plan)

    def post(self, request):
        pending = self.pending()
        if pending is None:
            messages.error(request, 'There is no checked file waiting. Upload it again.')
            return redirect('accounts:org_import')
        if 'cancel' in request.POST:
            self.discard()
            messages.info(request, 'Nothing was imported.')
            return redirect('accounts:org_import')
        if request.POST.get('digest') != pending['digest']:
            messages.error(
                request, 'This preview is for a different file from the one last uploaded. '
                         'Check the preview below before importing.',
            )
            return redirect('accounts:org_import_preview')
        try:
            importer, plan = self.run(pending, commit=True)
        except SheetError as exc:
            return self.start_again(str(exc))
        if not plan.applied:
            messages.error(
                request, 'Nothing was imported. The file no longer passes the checks below.',
            )
            return self.render(pending, importer, plan)

        self.discard()
        record(
            'organization.spreadsheet_imported', request=request, organization=self.org,
            target=self.org, details={
                'record_type': importer.slug, 'filename': pending['filename'],
                'sha256': pending['digest'], 'rows': plan.total_rows,
                'created': {key: len(pks) for key, pks in plan.created.items()},
                'created_ids': plan.created, 'weekly_values': plan.values_created,
                'skipped': len(plan.skipped),
            },
        )
        created = ' '.join(f'{label} created: {count}.' for label, count in plan.counts.items())
        messages.success(request, f'Import complete. {created}')
        return redirect('accounts:org_import')

    def start_again(self, reason):
        self.discard()
        messages.error(self.request, f'{reason} Upload the file again.')
        return redirect('accounts:org_import')

    def render(self, pending, importer, plan):
        return render(self.request, self.template_name, {
            'org': self.org,
            'importer': importer,
            'plan': plan,
            'filename': pending['filename'],
            'digest': pending['digest'],
            'creates': plan.creates[:PREVIEW_ROWS],
            'creates_hidden': max(len(plan.creates) - PREVIEW_ROWS, 0),
            'unknown_owners': sorted(plan.unknown_owners, key=str.casefold),
        })


class SpreadsheetTemplateView(OrgAdminImportMixin, View):
    """Download the empty CSV template for one record type."""

    def get(self, request, record_type):
        if record_type not in IMPORTERS:
            raise Http404
        importer = IMPORTERS[record_type](self.org, request.user)
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{importer.template_filename}"'
        # The byte order mark makes spreadsheet programs open the file as UTF-8.
        response.write(codecs.BOM_UTF8)
        csv.writer(response).writerow(importer.template_headers())
        return response
