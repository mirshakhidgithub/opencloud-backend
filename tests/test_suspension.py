"""
Cutting off an account that does not pay, and letting it back in.

What must not happen:
  * an individual suspended before the grace days are over, or never after;
  * a company suspended by anything but an operator;
  * the cloud's own machines stopped, or machines we did not stop started;
  * a suspended account charged, or left suspended once its debt is paid;
  * an account an operator suspended let back in by a payment alone;
  * a refusal from the cloud forgotten instead of retried;
  * a suspended client with no way to pay.
"""

import base64
from datetime import timedelta
from urllib.parse import parse_qs

import pytest
from django.core import mail
from django.utils import timezone

from apps.integrations.zadara import provisioning
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import subscriptions, suspension, tasks
from apps.orders.models import LedgerEntry, Subscription
from apps.orders.subscriptions import local_day
from apps.platform_admin.models import FINANCE, OPS
from apps.signup.models import Applicant
from test_balance import money_in, opened  # noqa: F401
from test_signup import applicant_client  # noqa: F401
from test_subscriptions import LIMITS, make_subscription, perform, priced  # noqa: F401


class Cloud:
    """The cloud as the suspension sees it: one account's switch and machines."""

    def __init__(self):
        self.enabled = {}
        self.vms = [
            {'id': 'web', 'name': 'web', 'status': 'active', 'tags': [], 'instanceType': 'z4.large'},
            {'id': 'db', 'name': 'db', 'status': 'active', 'tags': [], 'instanceType': 'z4.large'},
            {'id': 'old', 'name': 'old', 'status': 'stopped', 'tags': [], 'instanceType': 'z4.large'},
            {'id': 'dns', 'name': 'coredns', 'status': 'active', 'tags': [], 'instanceType': 'msit.VPC_DNS'},
        ]
        self.fail = None

    def vm(self, vm_id):
        return next((v for v in self.vms if v['id'] == vm_id), None)

    def set_domain_enabled(self, token, domain_id, enabled):
        if self.fail == 'domain':
            raise ZadaraError('upstream_error', 'The cloud answered 500', 500)
        self.enabled[domain_id] = enabled

    def list_domain_vms(self, token, domain_id):
        return [dict(v) for v in self.vms]

    def vm_power(self, token, vm_id, on):
        if self.fail == vm_id:
            raise ZadaraError('upstream_error', 'The cloud answered 500', 500)
        vm = self.vm(vm_id)
        if vm is None:
            raise ZadaraError('not_found', 'Not found', 404)
        vm['status'] = 'active' if on else 'stopped'

    def status(self):
        return {v['id']: v['status'] for v in self.vms}


@pytest.fixture
def cloud(monkeypatch):
    fake = Cloud()
    monkeypatch.setattr(provisioning, 'provisioner_token', lambda force=False: 'token')
    for name in ('set_domain_enabled', 'list_domain_vms', 'vm_power'):
        monkeypatch.setattr(provisioning, name, getattr(fake, name))
    # The worker, run in place.
    monkeypatch.setattr(tasks.sync_suspension, 'delay', lambda pk: suspension.sync(pk))
    return fake


def in_debt(days_ago, kind=Applicant.INDIVIDUAL, account='acme', email='client@acme.uz'):
    """An account whose balance ran out `days_ago` days ago, charged through today."""
    subscription = make_subscription(account=account, kind=kind, email=email)
    subscription = opened(subscription, balance=-50_000_00)
    subscription.paid_until = timezone.now() - timedelta(days=days_ago)
    subscription.save(update_fields=['paid_until'])
    return subscription


def enforce(capture):
    with capture(execute=True):
        return suspension.enforce()


# --- when ----------------------------------------------------------------------------


def test_an_individual_is_suspended_once_the_grace_days_are_over(priced, cloud,  # noqa: F811
                                                                 django_capture_on_commit_callbacks):
    early = in_debt(days_ago=2)
    late = in_debt(days_ago=3, account='late', email='l@late.uz')

    assert enforce(django_capture_on_commit_callbacks)['suspended'] == 1

    early.refresh_from_db()
    late.refresh_from_db()
    assert not early.is_suspended
    assert late.is_suspended and late.suspended_by == Subscription.AUTO
    assert any('приостановлен' in m.subject and m.to == ['l@late.uz'] for m in mail.outbox)


def test_a_company_is_never_suspended_by_itself(priced, cloud, django_capture_on_commit_callbacks):  # noqa: F811
    company = in_debt(days_ago=40, kind=Applicant.COMPANY)

    enforce(django_capture_on_commit_callbacks)

    company.refresh_from_db()
    assert not company.is_suspended


def test_the_switch_turns_automatic_suspension_off(priced, cloud, settings,  # noqa: F811
                                                   django_capture_on_commit_callbacks):
    settings.SUBSCRIPTION_AUTO_SUSPEND = False
    subscription = in_debt(days_ago=10)

    enforce(django_capture_on_commit_callbacks)

    subscription.refresh_from_db()
    assert not subscription.is_suspended


# --- what it does in the cloud ---------------------------------------------------------


def test_suspension_closes_the_sign_in_and_stops_the_clients_machines(priced, cloud,  # noqa: F811
                                                                      django_capture_on_commit_callbacks):
    subscription = in_debt(days_ago=5)

    enforce(django_capture_on_commit_callbacks)

    subscription.refresh_from_db()
    assert cloud.enabled == {'dom-acme': False}
    assert cloud.status() == {'web': 'stopped', 'db': 'stopped', 'old': 'stopped', 'dns': 'active'}
    assert subscription.stopped_vms == ['web', 'db']
    assert subscription.cloud_blocked and subscription.cloud_error == ''


def test_a_paid_debt_lets_the_account_back_in_and_starts_only_what_was_stopped(
    client, priced, cloud, money_in, django_capture_on_commit_callbacks  # noqa: F811
):
    subscription = in_debt(days_ago=5)
    enforce(django_capture_on_commit_callbacks)
    order = subscriptions.renew(subscription, 1)

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    subscription.refresh_from_db()
    assert subscription.balance_tiyin >= 0
    assert not subscription.is_suspended and not subscription.cloud_blocked
    assert cloud.enabled == {'dom-acme': True}
    assert cloud.status() == {'web': 'active', 'db': 'active', 'old': 'stopped', 'dns': 'active'}
    assert subscription.stopped_vms == []
    assert any('снова работает' in m.subject for m in mail.outbox)


def test_a_payment_short_of_the_debt_keeps_it_suspended(client, priced, cloud, money_in,  # noqa: F811
                                                         django_capture_on_commit_callbacks):
    subscription = in_debt(days_ago=5)
    Subscription.objects.filter(pk=subscription.pk).update(balance_tiyin=-10_000_000_00)
    enforce(django_capture_on_commit_callbacks)
    subscription.refresh_from_db()
    order = subscriptions.renew(subscription, 1)

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    subscription.refresh_from_db()
    assert subscription.balance_tiyin < 0
    assert subscription.is_suspended and cloud.enabled == {'dom-acme': False}


def test_a_refusal_from_the_cloud_is_recorded_and_retried(priced, cloud,  # noqa: F811
                                                          django_capture_on_commit_callbacks):
    subscription = in_debt(days_ago=5)
    cloud.fail = 'db'

    enforce(django_capture_on_commit_callbacks)

    subscription.refresh_from_db()
    assert subscription.is_suspended and not subscription.cloud_blocked
    assert 'db' in subscription.cloud_error
    assert subscription.stopped_vms == ['web']

    cloud.fail = None
    assert enforce(django_capture_on_commit_callbacks)['synced'] == 1

    subscription.refresh_from_db()
    assert subscription.cloud_blocked and subscription.cloud_error == ''
    assert subscription.stopped_vms == ['web', 'db']


def test_a_machine_deleted_while_suspended_is_not_waited_for(priced, cloud,  # noqa: F811
                                                             django_capture_on_commit_callbacks):
    subscription = in_debt(days_ago=5)
    enforce(django_capture_on_commit_callbacks)
    cloud.vms = [v for v in cloud.vms if v['id'] != 'db']

    with django_capture_on_commit_callbacks(execute=True):
        suspension.resume(subscription.pk, 'ops@opencloud.uz')

    subscription.refresh_from_db()
    assert subscription.stopped_vms == [] and not subscription.cloud_blocked
    assert cloud.status()['web'] == 'active'


# --- the money while suspended ----------------------------------------------------------


def test_a_suspended_account_is_not_charged(priced, cloud, django_capture_on_commit_callbacks):  # noqa: F811
    subscription = in_debt(days_ago=5)
    enforce(django_capture_on_commit_callbacks)
    Subscription.objects.filter(pk=subscription.pk).update(charged_through=local_day() - timedelta(days=4))
    subscription.refresh_from_db()
    before = subscription.balance_tiyin
    charges = subscription.ledger.filter(kind=LedgerEntry.CHARGE).count()

    subscriptions.charge_due()

    subscription.refresh_from_db()
    assert subscription.balance_tiyin == before
    assert subscription.ledger.filter(kind=LedgerEntry.CHARGE).count() == charges
    assert subscription.charged_through == local_day()


def test_a_suspended_account_cannot_change_its_limits(client, signed_in, priced, cloud,  # noqa: F811
                                                      django_capture_on_commit_callbacks):
    in_debt(days_ago=5)
    enforce(django_capture_on_commit_callbacks)
    signed_in(account='acme')

    response = client.post('/api/v1/user/subscription/change', {'limits': {**LIMITS, 'vcpu': 1}},
                           content_type='application/json')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'suspended'


# --- telling people ---------------------------------------------------------------------


def test_the_debt_notice_names_the_day_of_suspension(priced):  # noqa: F811
    in_debt(days_ago=1)

    subscriptions.send_reminders()

    notice = next(m for m in mail.outbox if m.to == ['client@acme.uz'])
    assert 'будет приостановлен' in notice.body


def test_operators_are_told_once_when_the_data_keeping_is_over(priced, cloud, settings,  # noqa: F811
                                                               django_capture_on_commit_callbacks):
    settings.ORDER_NOTIFY_EMAILS = ['ops@opencloud.uz']
    subscription = in_debt(days_ago=5)
    enforce(django_capture_on_commit_callbacks)
    Subscription.objects.filter(pk=subscription.pk).update(suspended_at=timezone.now() - timedelta(days=31))
    mail.outbox.clear()

    assert enforce(django_capture_on_commit_callbacks)['retentionOver'] == 1
    assert enforce(django_capture_on_commit_callbacks)['retentionOver'] == 0
    assert [m.subject for m in mail.outbox] == ['[OpenCloud] «acme»: срок хранения данных истёк']


# --- paying from the e-mail sign-in ------------------------------------------------------


def test_a_suspended_client_pays_from_the_email_sign_in(client, applicant_client, priced, cloud,  # noqa: F811
                                                        django_capture_on_commit_callbacks):
    subscription = in_debt(days_ago=5)
    enforce(django_capture_on_commit_callbacks)
    applicant_client(email='client@acme.uz', profile=False)

    data = client.get('/api/v1/signup/subscription').json()['data']
    assert data['suspended'] is True and data['keptUntil']
    assert data['debtMonths'] == 1

    response = client.post('/api/v1/signup/subscription/renew', {'months': 1, 'method': 'card'},
                           content_type='application/json')

    assert response.status_code == 201, response.content
    data = response.json()['data']
    query = parse_qs(base64.b64decode(data['paymentUrl'].rsplit('/', 1)[1]).decode())
    assert query['return_url'] == [f'https://cabinet.test/orders/payment-return?order={data["id"]}']
    assert subscription.orders.filter(kind='renewal').count() == 1


def test_an_applicant_without_an_account_has_no_subscription(client, applicant_client):  # noqa: F811
    applicant_client(email='new@acme.uz', profile=False)

    assert client.get('/api/v1/signup/subscription').json()['data'] is None


# --- operators -------------------------------------------------------------------------


@pytest.mark.urls('config.urls_admin')
def test_an_operator_suspends_a_company_and_only_an_operator_resumes_it(
    client, platform_client, priced, cloud, money_in, django_capture_on_commit_callbacks  # noqa: F811
):
    subscription = in_debt(days_ago=1, kind=Applicant.COMPANY)
    platform_client(role=OPS, email='ops@opencloud.uz')
    url = f'/api/v1/platform/subscriptions/{subscription.pk}'

    assert client.post(f'{url}/suspend', {}, content_type='application/json').status_code == 400
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(f'{url}/suspend', {'reason': 'Долг по счёту'}, content_type='application/json')

    assert response.status_code == 202
    body = response.json()['data']
    assert body['suspended'] and body['suspendedBy'] == 'ops@opencloud.uz'
    subscription.refresh_from_db()
    assert subscription.cloud_blocked and cloud.enabled == {'dom-acme': False}

    # A payment does not undo an operator's decision.
    Subscription.objects.filter(pk=subscription.pk).update(balance_tiyin=10_00)
    enforce(django_capture_on_commit_callbacks)
    subscription.refresh_from_db()
    assert subscription.is_suspended

    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(f'{url}/resume', content_type='application/json').status_code == 202
    subscription.refresh_from_db()
    assert not subscription.is_suspended and cloud.enabled == {'dom-acme': True}


@pytest.mark.urls('config.urls_admin')
def test_finance_cannot_suspend(client, platform_client, priced, cloud):  # noqa: F811
    subscription = in_debt(days_ago=1)
    platform_client(role=FINANCE)

    response = client.post(f'/api/v1/platform/subscriptions/{subscription.pk}/suspend', {'reason': 'x'},
                           content_type='application/json')

    assert response.status_code == 403


@pytest.mark.urls('config.urls_admin')
def test_an_operator_corrects_the_kind_of_client(client, platform_client, priced):  # noqa: F811
    subscription = make_subscription(kind=Applicant.COMPANY)
    platform_client(role=OPS)

    response = client.patch(f'/api/v1/platform/subscriptions/{subscription.pk}', {'customerKind': 'individual'},
                            content_type='application/json')

    assert response.status_code == 200
    assert response.json()['data']['customerKind'] == 'individual'
    subscription.applicant.refresh_from_db()
    assert subscription.applicant.is_individual
