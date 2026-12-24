"""
Base Django settings for the OpenCloud backend.

Configuration is read from the environment (django-environ). See .env.example.
"""

from pathlib import Path

import environ
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, ['localhost', '127.0.0.1']),
    CORS_ALLOWED_ORIGINS=(list, ['http://localhost:3000']),
    CSRF_TRUSTED_ORIGINS=(list, ['http://localhost:3000', 'http://127.0.0.1:3000']),
)

# Read .env if present (local dev). In prod, use real env / secrets manager.
env_file = BASE_DIR / '.env'
if env_file.exists():
    env.read_env(str(env_file))


def _secret(name: str) -> str:
    """
    A secret from the file named by `<name>_FILE`, or else from `<name>` itself.

    The file form is for production: a mounted secret is visible only to the
    containers it is mounted into, while an environment variable is visible in
    `docker inspect` and `/proc/<pid>/environ` of every container that shares
    the .env. Only the trailing newline an editor or `echo` leaves is dropped.
    """
    path = env(f'{name}_FILE', default='')
    if not path:
        return env(name, default='')
    try:
        return Path(path).read_text(encoding='utf-8').rstrip('\r\n')
    except OSError as err:
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured(f'{name}_FILE={path} cannot be read: {err.strerror}') from None


# Which of the deployment's processes this is: cabinet, admin, worker or beat
# (set per service in docker-compose.prod.yml). Production settings use it to
# refuse a secret that has reached a process which has no business holding it.
OPENCLOUD_PROCESS = env('OPENCLOUD_PROCESS', default='')

SECRET_KEY = env('DJANGO_SECRET_KEY', default='dev-insecure-change-me')
DEBUG = env('DJANGO_DEBUG')
ALLOWED_HOSTS = env('DJANGO_ALLOWED_HOSTS')

# --------------------------------------------------------------------------- #
# Applications
# --------------------------------------------------------------------------- #
DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    'rest_framework',
    'corsheaders',
    'drf_spectacular',
]

LOCAL_APPS = [
    'apps.common',
    'apps.accounts',
    'apps.authentication',
    'apps.tenants',
    'apps.dashboard',
    'apps.compute',
    'apps.storage',
    'apps.networking',
    'apps.monitoring',
    'apps.quotas',
    'apps.billing',
    'apps.audit',
    'apps.admin_api',
    'apps.platform_admin',
    'apps.signup',
    'apps.orders',
    'apps.integrations.zadara',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

# --------------------------------------------------------------------------- #
# Which front door is this process?
# --------------------------------------------------------------------------- #
# The same image runs twice: once for the tenant cabinet, once for the platform
# admin panel. One flag rather than a second settings module — two modules would
# share almost everything and drift on the rest, and the differences are these
# three lines.
#
# The admin process serves a URLconf without the cabinet's routes, so they are
# missing rather than forbidden, and names its cookies differently, so the two
# sessions cannot be confused even on one hostname in development.
PLATFORM_ADMIN_PROCESS = env.bool('PLATFORM_ADMIN_PROCESS', default=False)

if PLATFORM_ADMIN_PROCESS:
    ROOT_URLCONF = 'config.urls_admin'
    SESSION_COOKIE_NAME = 'opencloud_admin_session'
    CSRF_COOKIE_NAME = 'opencloud_admin_csrf'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# --------------------------------------------------------------------------- #
# Database — DATABASE_URL (Postgres in docker/prod), sqlite fallback for local
# --------------------------------------------------------------------------- #
DATABASES = {
    'default': env.db(
        'DATABASE_URL',
        default=f'sqlite:///{BASE_DIR / "db.sqlite3"}',
    )
}

# --------------------------------------------------------------------------- #
# Cache & Celery (Redis)
# --------------------------------------------------------------------------- #
REDIS_URL = env('REDIS_URL', default='redis://localhost:6379/0')

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': REDIS_URL,
    }
    if env('USE_REDIS_CACHE', default=False)
    else {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}
}

CELERY_BROKER_URL = env('CELERY_BROKER_URL', default=REDIS_URL)
CELERY_RESULT_BACKEND = env('CELERY_RESULT_BACKEND', default=REDIS_URL)
CELERY_TASK_ALWAYS_EAGER = env('CELERY_TASK_ALWAYS_EAGER', default=False)

# Billing has no other source of history: the cloud meters nothing we can read,
# and a day the snapshotter misses can never be billed. Defaults to just after
# midnight UTC so a day is measured once, whole; the time is configurable
# because when it runs is an operational decision, not a code one.
BILLING_SNAPSHOT_HOUR = env.int('BILLING_SNAPSHOT_HOUR', default=0)
BILLING_SNAPSHOT_MINUTE = env.int('BILLING_SNAPSHOT_MINUTE', default=10)

CELERY_BEAT_SCHEDULE = {
    'capture-usage-snapshots': {
        'task': 'billing.capture_usage_snapshots',
        'schedule': crontab(hour=BILLING_SNAPSHOT_HOUR, minute=BILLING_SNAPSHOT_MINUTE),
    },
    # A callback says the money arrived; Paylov's own API is asked to confirm it.
    'verify-paylov-payments': {
        'task': 'orders.verify_payments',
        'schedule': crontab(minute='*/10'),
    },
    # Quotas of self-service accounts follow the cloud's own machines in them
    # (a DNS server per VPC): paid package + exactly what those hold.
    'sync-account-quotas': {
        'task': 'orders.sync_quotas',
        'schedule': crontab(minute='*/15'),
    },
    # The balance running out: 7 and 3 days before, the last day, once it has.
    # 04:00 UTC is 09:00 in Tashkent.
    'subscription-reminders': {
        'task': 'orders.subscription_reminders',
        'schedule': crontab(hour=4, minute=0),
    },
    # Each self-service account's balance charged for the day (Tashkent days:
    # the 19:07 UTC run is the first of a new day there). Hourly, so a missed
    # run is caught up within the hour.
    'subscription-charges': {
        'task': 'orders.subscription_charges',
        'schedule': crontab(minute=7),
    },
    # After the charges: suspends who is due, resumes who paid, and retries
    # whatever the cloud refused last time.
    'subscription-enforcement': {
        'task': 'orders.subscription_enforcement',
        'schedule': crontab(minute=17),
    },
}

# --------------------------------------------------------------------------- #
# Auth / password validation
# --------------------------------------------------------------------------- #
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# --------------------------------------------------------------------------- #
# DRF + OpenAPI
# --------------------------------------------------------------------------- #
REST_FRAMEWORK = {
    'DEFAULT_RENDERER_CLASSES': ['apps.common.renderers.EnvelopeJSONRenderer'],
    'EXCEPTION_HANDLER': 'apps.common.exceptions.envelope_exception_handler',
    'DEFAULT_PAGINATION_CLASS': 'apps.common.pagination.EnvelopePagination',
    'PAGE_SIZE': 25,
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
}

# Custom user model + Zadara-backed session auth.
AUTH_USER_MODEL = 'accounts.User'
AUTHENTICATION_BACKENDS = ['apps.authentication.backends.ZadaraSessionBackend']

# --------------------------------------------------------------------------- #
# Platform administration (admin-cabinet.opencloud.uz)
# --------------------------------------------------------------------------- #
# What the hardware actually has, so the admin panel can show usage as a share
# of capacity instead of a bare sum nobody can act on. Zadara does not report
# this, so it is configuration; leave a key out and that row simply shows the
# absolute number with no percentage.
# Installed hardware, for the share-of-capacity figures in the platform panel.
# Keyed by the snapshot field each denominator belongs to: the storage line is
# measured from the volumes the cluster actually carries, so PLATFORM_CAPACITY_
# DISK_GB is read as GiB of block storage. The env names are unchanged.
PLATFORM_CAPACITY = {
    key: value
    for key, value in {
        'vcpus': env.int('PLATFORM_CAPACITY_VCPUS', default=0),
        'ramMB': env.int('PLATFORM_CAPACITY_RAM_MB', default=0),
        'storageGiB': env.int('PLATFORM_CAPACITY_DISK_GB', default=0),
    }.items()
    if value
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'OpenCloud Console API',
    'DESCRIPTION': 'Application API over Zadara zCompute.',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}

# --------------------------------------------------------------------------- #
# CORS / cookies (frontend on a separate origin)
# --------------------------------------------------------------------------- #
CORS_ALLOWED_ORIGINS = env('CORS_ALLOWED_ORIGINS')
CORS_ALLOW_CREDENTIALS = True

# The SPA reaches us through Next's /api/v1 proxy, so Django sees the browser's
# Origin (the frontend) next to its own host (the proxy target) — they never
# match and every unsafe request would fail the CSRF origin check without this.
CSRF_TRUSTED_ORIGINS = env('CSRF_TRUSTED_ORIGINS')
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'

# --------------------------------------------------------------------------- #
# Zadara integration
# --------------------------------------------------------------------------- #
ZADARA_API_URL = env('ZADARA_API_URL', default='https://console.opencloud.uz')

# Where the password-reset e-mail should send people back to. Zadara substitutes
# the literal `$secret` in this template when it sends the mail.
FRONTEND_BASE_URL = env('FRONTEND_BASE_URL', default='http://localhost:3000')

# Billing / invoices. The seller is us, so it belongs in configuration rather
# than in a table someone could edit through the cabinet.
#
# VAT defaults to 0 — no tax unless someone asks for it. Charging tax nobody
# configured is worse than omitting it, and a rate of 0 drops the VAT rows from
# the document entirely rather than printing "НДС 0%". Uzbekistan's standard rate
# is 12% if it is ever needed; PRICES_INCLUDE_VAT then says whether the tariff
# already contains it (extracted) or not (added on top).
BILLING_VAT_RATE = env('BILLING_VAT_RATE', default='0')
BILLING_PRICES_INCLUDE_VAT = env.bool('BILLING_PRICES_INCLUDE_VAT', default=False)
BILLING_SELLER = {
    'name': env('BILLING_SELLER_NAME', default=''),
    'taxId': env('BILLING_SELLER_INN', default=''),
    'address': env('BILLING_SELLER_ADDRESS', default=''),
    'bank': env('BILLING_SELLER_BANK', default=''),
    'bankAccount': env('BILLING_SELLER_ACCOUNT', default=''),
    'bankCode': env('BILLING_SELLER_MFO', default=''),
    'director': env('BILLING_SELLER_DIRECTOR', default=''),
    'accountant': env('BILLING_SELLER_ACCOUNTANT', default=''),
    'phone': env('BILLING_SELLER_PHONE', default=''),
    'email': env('BILLING_SELLER_EMAIL', default=''),
}
PASSWORD_RESET_URL_TEMPLATE = env(
    'PASSWORD_RESET_URL_TEMPLATE',
    default=f'{FRONTEND_BASE_URL.rstrip("/")}/reset-password?secret=$secret',
)
ZADARA_HTTP_TIMEOUT = env.int('ZADARA_HTTP_TIMEOUT', default=15)

# Ceiling on simultaneous requests from this process to the cloud. Pages fetch
# their independent sources at once, so without a cap the fan-out multiplies
# across concurrent users until the cloud starts timing out.
ZADARA_MAX_CONCURRENT_REQUESTS = env.int('ZADARA_MAX_CONCURRENT_REQUESTS', default=12)

# Seconds a cloud list stays cached, per token scope. Short on purpose: a write
# clears only the writer's own scope, so a colleague sees it within this window.
ZADARA_RESPONSE_CACHE_TTL = env.int('ZADARA_RESPONSE_CACHE_TTL', default=45)
# Service (MSP read-only) account — loaded from secrets in real environments.
# Scoping to ZADARA_SERVICE_PROJECT yields the msp_admin (cluster-wide read) token.
ZADARA_SERVICE_ACCOUNT = env('ZADARA_SERVICE_ACCOUNT', default='')
ZADARA_SERVICE_USERNAME = env('ZADARA_SERVICE_USERNAME', default='')
ZADARA_SERVICE_PASSWORD = env('ZADARA_SERVICE_PASSWORD', default='')
ZADARA_SERVICE_PROJECT = env('ZADARA_SERVICE_PROJECT', default='')
# Provisioning account — an MSP login allowed to CREATE accounts, users and
# quotas. Separate from the read-only service account above, which the cabinet
# process uses on every sign-in. Only the Celery worker uses it: the admin panel
# queues provisioning, it does not perform it. In production the password comes
# from a secret file mounted into the worker alone (ZADARA_PROVISIONER_PASSWORD_FILE),
# and prod.py refuses to start if it shows up anywhere else.
ZADARA_PROVISIONER_ACCOUNT = env('ZADARA_PROVISIONER_ACCOUNT', default='')
ZADARA_PROVISIONER_USERNAME = env('ZADARA_PROVISIONER_USERNAME', default='')
ZADARA_PROVISIONER_PASSWORD = _secret('ZADARA_PROVISIONER_PASSWORD')
ZADARA_PROVISIONER_PROJECT = env('ZADARA_PROVISIONER_PROJECT', default='')

# Object storage for client backups: one service user, a bucket per project.
# In production its keys come from files mounted into the worker alone.
BACKUP_S3_ENDPOINT = env('BACKUP_S3_ENDPOINT', default='https://s3.opencloud.uz')
BACKUP_S3_REGION = env('BACKUP_S3_REGION', default='us-east-1')
BACKUP_S3_BUCKET_PREFIX = env('BACKUP_S3_BUCKET_PREFIX', default='opencloud-backup')
BACKUP_S3_ACCESS_KEY = _secret('BACKUP_S3_ACCESS_KEY')
BACKUP_S3_SECRET_KEY = _secret('BACKUP_S3_SECRET_KEY')

# What a new client account is set up with — the choices an operator makes in
# the console by hand, as ids of this cluster (see `manage.py zadara_quota_keys`).
ZADARA_ONBOARDING_EDGENET_IP_POOL_ID = env('ZADARA_ONBOARDING_EDGENET_IP_POOL_ID', default='')
ZADARA_ONBOARDING_STRATO_POLICY_IDS = env.list('ZADARA_ONBOARDING_STRATO_POLICY_IDS', default=[])
ZADARA_ONBOARDING_AWS_POLICY_IDS = env.list('ZADARA_ONBOARDING_AWS_POLICY_IDS', default=[])
# The client's user gets what an MSP admin gives a client by hand in the console:
# tenant_admin and _member_. tenant_admin lets the client manage their own users;
# it cannot change the account's quotas — checked on prod 2026-12-15, the cloud
# answers "Not allowed to set account quotas" — so prepaid limits still hold.
ZADARA_ONBOARDING_ROLES = env.list('ZADARA_ONBOARDING_ROLES', default=['tenant_admin', '_member_'])
# The one volume type each paid medium is granted on. Every other volume type
# gets no capacity beyond what the cloud's own machines hold on it.
ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID = env('ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID', default='')
ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID = env('ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID', default='')
# The account quota that caps Elastic IPs. Not seen in the console capture;
# find it with `manage.py zadara_quota_keys <account>`.
ZADARA_QUOTA_KEY_ELASTIC_IP = env('ZADARA_QUOTA_KEY_ELASTIC_IP', default='')
# Room for the cloud's own machines until they can be measured: every VPC gets
# a DNS machine of about this size (msit.VPC_DNS: 1 vCPU, 2 GB, 4 GB disk).
# Once the account exists, the quota sync measures the real ones instead.
ZADARA_SYSTEM_VM_VCPUS = env.int('ZADARA_SYSTEM_VM_VCPUS', default=1)
ZADARA_SYSTEM_VM_RAM_MB = env.int('ZADARA_SYSTEM_VM_RAM_MB', default=2048)
ZADARA_SYSTEM_VM_DISK_GB = env.int('ZADARA_SYSTEM_VM_DISK_GB', default=4)

# A client's own new machines (`compute.launch`): the size families offered
# (z2/z4/z8 = 2, 4, 8 GB per vCPU), the largest size, and whether Windows
# images are offered — off until their licences are priced.
VM_INSTANCE_FAMILIES = env.list('VM_INSTANCE_FAMILIES', default=['z2', 'z4', 'z8'])
VM_MAX_VCPUS = env.int('VM_MAX_VCPUS', default=32)
VM_ALLOW_WINDOWS = env.bool('VM_ALLOW_WINDOWS', default=True)
# Windows Server is offered on sizes from this up only.
VM_WINDOWS_MIN_VCPUS = env.int('VM_WINDOWS_MIN_VCPUS', default=2)
VM_WINDOWS_MIN_RAM_MB = env.int('VM_WINDOWS_MIN_RAM_MB', default=4096)

# Fernet key used to encrypt cached Zadara tokens at rest (token vault).
TOKEN_VAULT_KEY = env('TOKEN_VAULT_KEY', default='')

# How long a vaulted Zadara token is kept. The cloud's tokens live ~4h and
# cannot be refreshed without the password, so this sits just under that.
ZADARA_TOKEN_TTL = env.int('ZADARA_TOKEN_TTL', default=3 * 60 * 60)

# The Django session must not outlive the cloud token it depends on. Django's
# default is two weeks: the session cookie stayed valid long after the token in
# the vault had gone, so the guards let the dashboard render while every request
# on it failed. One number for both, and the user is asked to sign in instead.
SESSION_COOKIE_AGE = ZADARA_TOKEN_TTL

# --------------------------------------------------------------------------- #
# Paylov — card payments for orders (apps/integrations/paylov, apps/orders)
# --------------------------------------------------------------------------- #
# Checkout: the link the customer pays through. Sandbox and production differ
# only in these hosts and the credentials below.
PAYLOV_MERCHANT_ID = env('PAYLOV_MERCHANT_ID', default='')
PAYLOV_CHECKOUT_URL = env('PAYLOV_CHECKOUT_URL', default='https://my.paylov.uz/checkout/create')
# Where Paylov sends the customer back. The order id is appended as ?order=<id>;
# the page there must ask the backend, never assume the payment went through.
PAYLOV_RETURN_URL = env('PAYLOV_RETURN_URL', default=f'{FRONTEND_BASE_URL.rstrip("/")}/orders/payment-return')

# Merchant API (we call Paylov: transaction status, cancel). Either a ready
# Bearer token (PAYLOV_ACCESS_TOKEN — what a sandbox may hand out), or the OAuth2
# password grant: consumer key/secret from onboarding plus the merchant login.
PAYLOV_API_URL = env('PAYLOV_API_URL', default='')
PAYLOV_ACCESS_TOKEN = env('PAYLOV_ACCESS_TOKEN', default='')
PAYLOV_CONSUMER_KEY = env('PAYLOV_CONSUMER_KEY', default='')
PAYLOV_CONSUMER_SECRET = env('PAYLOV_CONSUMER_SECRET', default='')
PAYLOV_USERNAME = env('PAYLOV_USERNAME', default='')
PAYLOV_PASSWORD = env('PAYLOV_PASSWORD', default='')
PAYLOV_HTTP_TIMEOUT = env.int('PAYLOV_HTTP_TIMEOUT', default=15)

# Callbacks (Paylov calls us: transaction.check / transaction.perform) arrive
# with HTTP Basic auth — the login and password registered next to the callback
# URL in Paylov's merchant settings. Unset means every callback is refused.
PAYLOV_CALLBACK_LOGIN = env('PAYLOV_CALLBACK_LOGIN', default='')
PAYLOV_CALLBACK_PASSWORD = env('PAYLOV_CALLBACK_PASSWORD', default='')

# --------------------------------------------------------------------------- #
# E-mail — sign-up codes and order notices
# --------------------------------------------------------------------------- #
# The console backend prints mail to the log instead of sending it: the safe
# default for a developer machine. Production sets the SMTP backend and host.
EMAIL_BACKEND = env('EMAIL_BACKEND', default='django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = env('EMAIL_HOST', default='localhost')
EMAIL_PORT = env.int('EMAIL_PORT', default=587)
EMAIL_HOST_USER = env('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = env.bool('EMAIL_USE_TLS', default=True)
# Mail is sent inside requests (Paylov's callback among them): a hung SMTP
# server must cost seconds, not the request.
EMAIL_TIMEOUT = env.int('EMAIL_TIMEOUT', default=10)
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL', default='OpenCloud <no-reply@opencloud.uz>')

# Operators told when an order is paid and waits for a decision.
ORDER_NOTIFY_EMAILS = env.list('ORDER_NOTIFY_EMAILS', default=[])

# How long an unpaid order can still be paid. The amount is fixed when the order
# is created; a price change must not reach an order someone is paying for.
ORDER_PAYMENT_TTL_MINUTES = env.int('ORDER_PAYMENT_TTL_MINUTES', default=60)
# Where a renewal paid by card returns: the console's billing page.
PAYLOV_RENEWAL_RETURN_URL = env(
    'PAYLOV_RENEWAL_RETURN_URL', default=f'{FRONTEND_BASE_URL.rstrip("/")}/console/billing'
)
# How long a renewal invoiced for bank transfer stays payable, in days.
BANK_TRANSFER_DAYS = env.int('BANK_TRANSFER_DAYS', default=10)
# Our bank details, printed on a transfer invoice in the cabinet (plain text).
BANK_DETAILS = env('BANK_DETAILS', default='')

# Not paying (orders.suspension). An individual's account is suspended this many
# days after its balance ran out — machines stopped, the cloud account disabled
# — and resumed once the debt is paid. A company's only by an operator.
SUBSCRIPTION_AUTO_SUSPEND = env.bool('SUBSCRIPTION_AUTO_SUSPEND', default=True)
SUBSCRIPTION_GRACE_DAYS = env.int('SUBSCRIPTION_GRACE_DAYS', default=3)
# How long a suspended account's data is kept before an operator is asked to
# decide about it. Nothing is deleted by itself.
SUBSCRIPTION_RETENTION_DAYS = env.int('SUBSCRIPTION_RETENTION_DAYS', default=30)

# --------------------------------------------------------------------------- #
# I18N / static
# --------------------------------------------------------------------------- #
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# --------------------------------------------------------------------------- #
# Logging (mask sensitive data at the integration layer, not here)
# --------------------------------------------------------------------------- #
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {'simple': {'format': '[{levelname}] {name}: {message}', 'style': '{'}},
    'handlers': {'console': {'class': 'logging.StreamHandler', 'formatter': 'simple'}},
    'root': {'handlers': ['console'], 'level': env('DJANGO_LOG_LEVEL', default='INFO')},
}
