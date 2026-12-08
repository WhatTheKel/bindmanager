from .base import *  # noqa

DEBUG = True
ALLOWED_HOSTS = ['*']

INSTALLED_APPS += ['django_extensions']  # noqa

# Echo SQL queries to console in dev
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'loggers': {
        'django.db.backends': {'handlers': ['console'], 'level': 'DEBUG'},
    },
}

# Keep the audit trail's log lines (and syslog, if configured) in dev too.
from . import base as _base  # noqa: E402
LOGGING['formatters'] = {k: v for k, v in _base.LOGGING['formatters'].items()}
LOGGING['handlers'].update({k: v for k, v in _base.LOGGING['handlers'].items()
                            if k.startswith('audit')})
LOGGING['loggers']['bindmanager.audit'] = _base.LOGGING['loggers']['bindmanager.audit']
