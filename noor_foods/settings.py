import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv() # Loads environment variables from .env if it exists

BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
DEBUG = os.getenv('DJANGO_DEBUG', 'False') == 'True'
NOOR_PRODUCTION = os.getenv('NOOR_PRODUCTION', 'False') == 'True'
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', '')
if not SECRET_KEY:
    if DEBUG and not NOOR_PRODUCTION:
        SECRET_KEY = 'dev-only-insecure-key-do-not-use-in-production-0000000000'
    else:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured('DJANGO_SECRET_KEY is required when DEBUG is off.')


ALLOWED_HOSTS = [h.strip() for h in os.getenv('DJANGO_ALLOWED_HOSTS', 'localhost,127.0.0.1,testserver').split(',') if h.strip()]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # intcomma thousand separators for website money figures
    'django.contrib.humanize',
    # Project apps
    'accounts',
    'procurement',
    'operations',
    'bag_stock',
    'commerce',
    'cleaning',
    'clean_store',
    'production',
    'finished_store',
    'sales',
    'reconciliation',
    'pricing',
    'audit',
    'reports',
    'api_v1',
    'masterdata',
    'ledger',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',  # Optimized for Render
    'django.contrib.sessions.middleware.SessionMiddleware',
    'accounts.session_security.PasswordSessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'audit.middleware.AuditMiddleware',
]

ROOT_URLCONF = 'noor_foods.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'procurement.context_processors.pending_actions',
            ],
        },
    },
]

WSGI_APPLICATION = 'noor_foods.wsgi.application'

# Database Configuration
if os.getenv('DATABASE_URL'):
    import dj_database_url
    DATABASES = {
        'default': dj_database_url.config(conn_max_age=600, ssl_require=True)
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'dev.sqlite3',
        }
    }

# Session engine using database
SESSION_ENGINE = 'django.contrib.sessions.backends.db'

# Authentication Configuration
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 10}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Lagos'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# WhiteNoise storage to serve compressed files
STATICFILES_STORAGE = 'whitenoise.storage.StaticFilesStorage'

# Production Security
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True
if not DEBUG or NOOR_PRODUCTION:
    SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'True') == 'True'
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
else:
    SECURE_SSL_REDIRECT = False
NOOR_ALLOW_LEGACY_SHA256 = os.getenv('NOOR_ALLOW_LEGACY_SHA256', 'False') == 'True'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Dashboard/home/oversight aggregate cache (2026-12-29d): per
# user/role/view-as target, cleared by any successful write, and
# aged out within this TTL (clamped to <=30s in code) for other
# staff members' writes. Off under the test runner so seeded test
# data is never masked; tests opt in with override_settings.
import sys as _sys
CACHES = {'default': {
    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    'LOCATION': 'noor-aggregates',
}}
NOOR_DASHBOARD_CACHE_TTL = 0 if 'test' in _sys.argv else int(
    os.getenv('NOOR_DASHBOARD_CACHE_TTL', '15'))

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {'class': 'logging.StreamHandler'},
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
}

# Noor Foods system constants
NOOR_STANDARD_BAG_WEIGHT_KG = 100
# The old 20/13/18 loss-percentage constants were retired 2026-12-24 (owner
# decision: dead config). Do not reintroduce loss thresholds here; cleaning
# count differences are recorded and flagged for the MD instead.

# An extra opt-in guard, not a claim of production readiness. Operators must set
# NOOR_PRODUCTION=True explicitly; independent release gates still apply.
if NOOR_PRODUCTION:
    from django.core.exceptions import ImproperlyConfigured
    if DEBUG:
        raise ImproperlyConfigured('Production requires DJANGO_DEBUG=False.')
    if not os.getenv('DJANGO_SECRET_KEY') or len(SECRET_KEY) < 50 or SECRET_KEY.startswith('dev-only-'):
        raise ImproperlyConfigured('Production requires a separately provisioned strong DJANGO_SECRET_KEY.')
    if not os.getenv('DJANGO_ALLOWED_HOSTS') or not ALLOWED_HOSTS or any(not host.strip() or '*' in host for host in ALLOWED_HOSTS):
        raise ImproperlyConfigured('Production requires specific DJANGO_ALLOWED_HOSTS.')
    if DATABASES['default']['ENGINE'] != 'django.db.backends.postgresql':
        raise ImproperlyConfigured('Production requires PostgreSQL; SQLite is development only.')
    if not SECURE_SSL_REDIRECT:
        raise ImproperlyConfigured('Production requires HTTPS redirect.')
