"""
Settings for the test suite.

Deliberately hermetic: an in-memory database and an in-memory cache, so a run
touches neither the developer's sqlite file nor the Redis that holds real
sessions. Nothing here reaches the cloud — every test that needs Zadara data
patches the client, because a suite that depends on a live cluster tells you
about the cluster, not about your code.
"""

from .base import *  # noqa: F403

DEBUG = False

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}

CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}

# A fixed key so vault/MFA encryption is deterministic across runs.
SECRET_KEY = 'test-only-not-a-secret'
TOKEN_VAULT_KEY = None

ZADARA_API_URL = 'https://cloud.test'
ZADARA_SERVICE_ACCOUNT = 'test_msp'
ZADARA_SERVICE_USERNAME = 'test_svc'
ZADARA_SERVICE_PASSWORD = 'test-password'
ZADARA_SERVICE_PROJECT = 'Test Project'

# Money maths is verified against explicit numbers, so pin the tax settings
# rather than inheriting whatever the developer's .env happens to say.
BILLING_VAT_RATE = '0'
BILLING_PRICES_INCLUDE_VAT = False

PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

# Paylov: fixed, fake credentials. Nothing reaches Paylov — tests patch the
# client — but the callback's Basic auth and the link builder read these.
PAYLOV_MERCHANT_ID = '6f1c2a8e-0b7d-4c55-9a4e-2f3b1d0c9e77'
PAYLOV_CHECKOUT_URL = 'https://checkout.paylov.test/checkout/create'
PAYLOV_RETURN_URL = 'https://cabinet.test/orders/payment-return'
PAYLOV_RENEWAL_RETURN_URL = 'https://cabinet.test/console/billing'
BANK_DETAILS = 'OpenCloud LLC, account 2020 8000 0000 0000 0001'
BANK_TRANSFER_DAYS = 10
PAYLOV_API_URL = 'https://api.paylov.test'
PAYLOV_ACCESS_TOKEN = ''
PAYLOV_CONSUMER_KEY = 'test-key'
PAYLOV_CONSUMER_SECRET = 'test-secret'
PAYLOV_USERNAME = 'merchant'
PAYLOV_PASSWORD = 'merchant-password'
PAYLOV_CALLBACK_LOGIN = 'paylov'
PAYLOV_CALLBACK_PASSWORD = 'callback-secret'
ORDER_PAYMENT_TTL_MINUTES = 60

EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
ORDER_NOTIFY_EMAILS = ['ops@opencloud.test']

ZADARA_PROVISIONER_ACCOUNT = 'test_msp'
ZADARA_PROVISIONER_USERNAME = 'test_provisioner'
ZADARA_PROVISIONER_PASSWORD = 'test-password'
ZADARA_PROVISIONER_PROJECT = 'Test Project'
ZADARA_ONBOARDING_EDGENET_IP_POOL_ID = 'pool-1'
ZADARA_ONBOARDING_STRATO_POLICY_IDS = ['strato-1']
ZADARA_ONBOARDING_AWS_POLICY_IDS = ['aws-1']
ZADARA_ONBOARDING_ROLES = ['tenant_admin', '_member_']
ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID = 'vt-ssd'
ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID = 'vt-hdd'
ZADARA_QUOTA_KEY_ELASTIC_IP = 'elastic_ips'
ZADARA_SYSTEM_VM_VCPUS = 1
ZADARA_SYSTEM_VM_RAM_MB = 2048
ZADARA_SYSTEM_VM_DISK_GB = 4
