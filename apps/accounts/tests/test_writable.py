from django.core.checks import run_checks
from django.test import TestCase, override_settings

from apps.accounts.models import Organization
from apps.accounts.writable import is_org_writable

HERE = 'apps.accounts.tests.test_writable'
NOT_CALLABLE = 'a string, not a function'


def only_open_orgs(organization):
    return organization.name.startswith('Open')


def returns_nothing(organization):
    return None


def always_raises(organization):
    raise RuntimeError('lookup failed')


def writable_warnings():
    return [message for message in run_checks() if message.id == 'accounts.W002']


class IsOrgWritableTest(TestCase):
    def setUp(self):
        self.open_org = Organization.objects.create(name='Open Org')
        self.held_org = Organization.objects.create(name='Held Org')

    def test_every_organisation_is_writable_when_the_setting_is_empty(self):
        self.assertTrue(is_org_writable(self.open_org))
        self.assertTrue(is_org_writable(self.held_org))
        self.assertEqual(writable_warnings(), [])

    @override_settings(ORGANIZATION_WRITABLE_CHECK=f'{HERE}.only_open_orgs')
    def test_the_configured_callable_decides(self):
        self.assertTrue(is_org_writable(self.open_org))
        self.assertFalse(is_org_writable(self.held_org))
        self.assertEqual(writable_warnings(), [])

    @override_settings(ORGANIZATION_WRITABLE_CHECK=f'{HERE}.returns_nothing')
    def test_a_falsy_answer_means_not_writable(self):
        self.assertIs(is_org_writable(self.open_org), False)

    @override_settings(ORGANIZATION_WRITABLE_CHECK=f'{HERE}.always_raises')
    def test_a_callable_that_raises_is_logged_and_fails_open(self):
        with self.assertLogs('apps.accounts.writable', level='ERROR') as logs:
            self.assertTrue(is_org_writable(self.held_org))
        self.assertIn('lookup failed', logs.output[0])

    def test_a_path_that_cannot_be_loaded_is_logged_warned_about_and_fails_open(self):
        for path in ('no.such.module.check', f'{HERE}.missing', 'nodots', f'{HERE}.NOT_CALLABLE'):
            with self.subTest(path=path), override_settings(ORGANIZATION_WRITABLE_CHECK=path):
                with self.assertLogs('apps.accounts.writable', level='ERROR'):
                    self.assertTrue(is_org_writable(self.held_org))
                warnings = writable_warnings()
                self.assertEqual(len(warnings), 1)
                self.assertIn('could not be loaded', warnings[0].msg)
