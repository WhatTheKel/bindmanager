# Optional, stricter than base.py: select it with
# DJANGO_SETTINGS_MODULE=config.settings.production in .env. It adds HSTS,
# which browsers remember for a year, so use it only once HTTPS works for good.
from .base import *  # noqa

SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
DEBUG = False       # whatever .env says: debug pages show settings and code
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
