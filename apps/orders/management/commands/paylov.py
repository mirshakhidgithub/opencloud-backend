"""
Paylov from the command line — for setting up and trying the sandbox.

    python manage.py paylov token-check        # is this onboarding token valid? (read-only)
    python manage.py paylov onboard            # onboarding token → consumer key/secret (ONCE)
    python manage.py paylov auth-check         # do our API credentials work?
    python manage.py paylov test-order 1000    # order for 1 000 sum + its payment link
    python manage.py paylov verify             # run the payment verifier now

Tokens and passwords are asked for at a prompt, never taken as arguments: an
argument ends up in shell history and in `ps`.
"""

import uuid
from decimal import Decimal, InvalidOperation
from getpass import getpass

from django.core.management.base import BaseCommand, CommandError

from apps.integrations.paylov import client as paylov
from apps.integrations.paylov.exceptions import PaylovError
from apps.orders import services
from apps.orders.tasks import verify_payments


class Command(BaseCommand):
    help = 'Paylov setup and sandbox helpers.'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)
        sub.add_parser('token-check', help='Check an onboarding token without using it up.')
        sub.add_parser('onboard', help='Exchange an onboarding token for consumer key/secret.')
        sub.add_parser('auth-check', help='Get an access token and make one read-only API call.')
        order = sub.add_parser('test-order', help='Create an order and print its payment link.')
        order.add_argument('amount', help='Amount in sum, e.g. 1000 or 1000.50')
        order.add_argument('--email', default='')
        sub.add_parser('verify', help='Expire stale orders and verify recent payments now.')

    def handle(self, *args, **options):
        action = options['action']
        try:
            if action == 'token-check':
                self._token_check()
            elif action == 'onboard':
                self._onboard()
            elif action == 'auth-check':
                self._auth_check()
            elif action == 'test-order':
                self._test_order(options['amount'], options['email'])
            elif action == 'verify':
                self.stdout.write(str(verify_payments()))
        except PaylovError as err:
            raise CommandError(f'Paylov: {err.code}: {err.message}')

    def _token_check(self):
        token = getpass('Onboarding token: ').strip()
        self.stdout.write(str(paylov.onboarding_check(token)))
        self.stdout.write(self.style.SUCCESS('Token accepted. It has NOT been used up.'))

    def _onboard(self):
        token = getpass('Onboarding token: ').strip()
        username = input('Merchant username to create: ').strip()
        password = getpass('Merchant password (8+ chars, upper, lower, digit, symbol): ')
        if password != getpass('Again: '):
            raise CommandError('The passwords differ.')

        result = paylov.onboarding_register(token, username, password)
        key, secret = result.get('consumer_key'), result.get('consumer_secret')
        if not key or not secret:
            raise CommandError(f'Unexpected answer: {result}')

        self.stdout.write(self.style.WARNING('Paylov shows the secret ONCE. Put these in .env now:'))
        self.stdout.write(f'PAYLOV_CONSUMER_KEY={key}')
        self.stdout.write(f'PAYLOV_CONSUMER_SECRET={secret}')
        self.stdout.write(f'PAYLOV_USERNAME={username}')
        self.stdout.write('PAYLOV_PASSWORD=<the password you just typed>')
        self.stdout.write('The account may still need activating by Paylov before tokens are issued.')

    def _auth_check(self):
        if not paylov.is_configured():
            raise CommandError('Set PAYLOV_API_URL and either PAYLOV_ACCESS_TOKEN or the consumer/merchant credentials.')

        paylov.access_token(force=True)
        # A random id: the call proves the token works and must find nothing.
        record = paylov.get_transaction(str(uuid.uuid4()))
        self.stdout.write(self.style.SUCCESS(f'API credentials work (lookup of a random id → {record}).'))

    def _test_order(self, amount: str, email: str):
        try:
            scaled = Decimal(amount) * 100
        except InvalidOperation:
            scaled = None
        if scaled is None or not scaled.is_finite() or scaled != scaled.to_integral_value():
            raise CommandError('Amount must be a number of sum with at most two decimals.')

        tiyin = int(scaled)
        if tiyin <= 0:
            raise CommandError('Amount must be positive.')

        order = services.create_order(tiyin, email=email, description='Sandbox test order')
        self.stdout.write(f'Order #{order.pk}: {tiyin} tiyin, payable until {order.expires_at:%Y-%m-%d %H:%M} UTC')
        self.stdout.write(services.payment_url(order))
