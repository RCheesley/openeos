"""Whether work may be done for an organisation, as decided by the deployment.

``ORGANIZATION_WRITABLE_CHECK`` is the dotted path of a callable that takes an
:class:`~apps.accounts.models.Organization` and returns a true value when the
organisation is writable. A deployment can use it to put an organisation on
hold (archived, being migrated, read-only for any reason of its own) without
deleting anything. With the setting empty every organisation is writable.

Call :func:`is_org_writable` wherever work happens for an organisation with no
web request behind it, such as a scheduled management command. Nothing in the
web interface asks it, so on its own the setting does not make pages read-only.

The check fails open. It is an optional restriction added on top of a default
of "every organisation is writable", so when the callable cannot be imported
or raises, the error is logged and the organisation is treated as writable:
one broken hook must not stop the work of every organisation on the instance.
"""
import logging

from django.conf import settings
from django.core.checks import Warning, register
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)


def _load_check():
    """Return the configured callable, or ``None`` when the setting is empty."""
    path = getattr(settings, 'ORGANIZATION_WRITABLE_CHECK', None)
    if not path:
        return None
    check = import_string(path)
    if not callable(check):
        raise TypeError(f'{path} is not callable')
    return check


def is_org_writable(organization):
    try:
        check = _load_check()
    except Exception as exc:  # noqa: BLE001 (see the module docstring: fail open)
        # One line and no traceback, as this repeats for every organisation asked about.
        logger.error(
            'ORGANIZATION_WRITABLE_CHECK could not be loaded (%s); treating every '
            'organisation as writable.', exc,
        )
        return True
    if check is None:
        return True
    try:
        return bool(check(organization))
    except Exception:  # noqa: BLE001 (see the module docstring: fail open)
        logger.exception(
            'ORGANIZATION_WRITABLE_CHECK raised for organisation %s; treating it as writable.',
            getattr(organization, 'pk', None),
        )
        return True


@register()
def check_organization_writable_check(app_configs, **kwargs):
    try:
        _load_check()
    except Exception as exc:  # noqa: BLE001 (any failure to load is reported the same way)
        return [Warning(
            f'ORGANIZATION_WRITABLE_CHECK could not be loaded: {exc}',
            hint='Set it to the dotted path of a callable that takes an Organization, or '
                 'leave it empty. Until then every organisation is treated as writable.',
            id='accounts.W002',
        )]
    return []
