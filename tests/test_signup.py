"""
Self-service sign-up: an applicant proves an e-mail, describes their company,
configures a package and pays for it.

What must not happen:
  * a code that can be guessed, replayed or used for someone else's address;
  * an applicant session that opens the cabinet's cloud endpoints, or a cabinet
    session that acts as an applicant;
  * a package priced differently from the price list, or a free resource;
  * one applicant seeing another's orders;
  * an account name that is already a cloud account, or someone else's.
"""

import re
from decimal import Decimal

import pytest
from django.core import mail

from apps.billing.models import Resource, Tariff, TariffRate
from apps.integrations.zadara import service as zadara_service
from apps.orders import pricing
from apps.orders.models import Order
from apps.signup import codes
from apps.signup.models import Applicant

BASE = '/api/v1/signup'

PRICES = {
    Resource.VCPU: Decimal('46000'),
    Resource.RAM_GB: Decimal('12600'),
    Resource.SSD_GB: Decimal('1900'),
    Resource.HDD_GB: Decimal('500'),
    Resource.ELASTIC_IP: Decimal('50000'),
}

PROFILE = {
    'contactName': 'Ali Valiyev',
    'phone': '+998 90 123-45-67',
    'legalName': 'OOO Acme',
    'taxId': '123456789',
    'address': 'Tashkent',
    'director': 'Ali Valiyev',
    'accountName': 'acme',
}

PACKAGE = {'items': {'vcpu': 2, 'ram_gb': 4, 'ssd_gb': 50}, 'months': 1}
# 2×46 000 + 4×12 600 + 50×1 900 = 92 000 + 50 400 + 95 000 = 237 400 sum
PACKAGE_TIYIN = 23_740_000


@pytest.fixture(autouse=True)
def cloud_has_no_accounts(monkeypatch):
    monkeypatch.setattr(zadara_service, 'resolve_domain_id', lambda name: None)


@pytest.fixture
def priced(db):
    tariff = Tariff.objects.create(name='Default', currency='UZS')
    for resource, price in PRICES.items():
        TariffRate.objects.create(tariff=tariff, resource=resource, price_per_month=price)
    return tariff


def sent_code(email):
    message = next(m for m in reversed(mail.outbox) if email in m.to)
    return re.search(r'\b(\d{6})\b', message.body).group(1)


@pytest.fixture
def applicant_client(client, db):
    def _sign_in(email='client@acme.uz', profile=True):
        client.post(f'{BASE}/start', {'email': email}, content_type='application/json')
        response = client.post(
            f'{BASE}/verify', {'email': email, 'code': sent_code(email)}, content_type='application/json'
        )
        assert response.status_code == 200, response.content
        if profile:
            assert client.put(f'{BASE}/me', PROFILE, content_type='application/json').status_code == 200
        return Applicant.objects.get(email=email)

    return _sign_in


# --- signing in with a code ---------------------------------------------------


def test_a_code_is_mailed_and_signs_in(client, db):
    response = client.post(f'{BASE}/start', {'email': 'Client@Acme.uz '}, content_type='application/json')

    assert response.status_code == 200
    assert mail.outbox[-1].to == ['client@acme.uz']

    verified = client.post(
        f'{BASE}/verify',
        {'email': 'client@acme.uz', 'code': sent_code('client@acme.uz')},
        content_type='application/json',
    )
    assert verified.status_code == 200
    assert verified.json()['data']['email'] == 'client@acme.uz'
    assert client.get(f'{BASE}/me').status_code == 200


def test_a_code_works_once(client, db):
    client.post(f'{BASE}/start', {'email': 'a@acme.uz'}, content_type='application/json')
    code = sent_code('a@acme.uz')

    first = client.post(f'{BASE}/verify', {'email': 'a@acme.uz', 'code': code}, content_type='application/json')
    second = client.post(f'{BASE}/verify', {'email': 'a@acme.uz', 'code': code}, content_type='application/json')

    assert first.status_code == 200
    assert second.status_code == 401


def test_a_code_is_for_its_own_address_only(client, db):
    client.post(f'{BASE}/start', {'email': 'a@acme.uz'}, content_type='application/json')

    response = client.post(
        f'{BASE}/verify', {'email': 'b@acme.uz', 'code': sent_code('a@acme.uz')}, content_type='application/json'
    )

    assert response.status_code == 401
    assert not Applicant.objects.exists()


def test_five_wrong_codes_burn_the_real_one(client, db):
    client.post(f'{BASE}/start', {'email': 'a@acme.uz'}, content_type='application/json')
    real = sent_code('a@acme.uz')
    wrong = '000000' if real != '000000' else '111111'

    for _ in range(codes.MAX_ATTEMPTS):
        client.post(f'{BASE}/verify', {'email': 'a@acme.uz', 'code': wrong}, content_type='application/json')

    response = client.post(f'{BASE}/verify', {'email': 'a@acme.uz', 'code': real}, content_type='application/json')
    assert response.status_code == 401


def test_a_resend_is_held_back_but_answers_the_same(client, db):
    first = client.post(f'{BASE}/start', {'email': 'a@acme.uz'}, content_type='application/json')
    second = client.post(f'{BASE}/start', {'email': 'a@acme.uz'}, content_type='application/json')

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(mail.outbox) == 1


def test_one_client_cannot_request_codes_without_end(client, db):
    statuses = [
        client.post(f'{BASE}/start', {'email': f'user{i}@acme.uz'}, content_type='application/json').status_code
        for i in range(25)
    ]

    assert statuses[:20] == [200] * 20
    assert 429 in statuses[20:]


def test_start_wants_an_address(client, db):
    response = client.post(f'{BASE}/start', {'email': 'not-an-email'}, content_type='application/json')

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'invalid_email'


def test_the_code_is_not_stored_in_the_clear(client, db):
    import pickle

    from django.core.cache import cache

    client.post(f'{BASE}/start', {'email': 'a@acme.uz'}, content_type='application/json')
    code = sent_code('a@acme.uz')

    stored = [pickle.loads(v) for v in cache._cache.values()]  # locmem internals: test only
    entries = [v for v in stored if isinstance(v, dict)]
    assert entries, 'the code entry should be in the cache'
    for entry in entries:
        assert code not in entry.values()
        assert entry.get('digest') != code


def test_logout_ends_the_applicant_session(client, applicant_client):
    applicant_client(profile=False)

    client.post(f'{BASE}/logout')

    assert client.get(f'{BASE}/me').status_code == 401


# --- the session is its own --------------------------------------------------


def test_an_applicant_is_nobody_on_the_cloud_endpoints(client, applicant_client):
    applicant_client(profile=False)

    assert client.get('/api/v1/auth/me').status_code in (401, 403)
    assert client.get('/api/v1/user/vms').status_code in (401, 403)


def test_a_cabinet_user_is_not_an_applicant(client, signed_in):
    signed_in()

    assert client.get(f'{BASE}/me').status_code == 401
    assert client.get(f'{BASE}/orders').status_code == 401


# --- profile ------------------------------------------------------------------


def test_profile_is_validated(client, applicant_client):
    applicant_client(profile=False)

    response = client.put(
        f'{BASE}/me',
        {'phone': '12345', 'taxId': '12', 'accountName': 'Bad Name!'},
        content_type='application/json',
    )

    assert response.status_code == 400
    assert set(response.json()['error']['details']) == {'phone', 'taxId', 'accountName'}


def test_profile_normalises_the_phone(client, applicant_client):
    applicant = applicant_client()

    applicant.refresh_from_db()
    assert applicant.phone == '+998901234567'
    assert client.get(f'{BASE}/me').json()['data']['missingForOrder'] == []


def test_an_account_name_already_in_the_cloud_is_taken(client, applicant_client, monkeypatch):
    applicant_client(profile=False)
    monkeypatch.setattr(zadara_service, 'resolve_domain_id', lambda name: 'dom-1' if name == 'acme' else None)

    response = client.put(f'{BASE}/me', {'accountName': 'acme'}, content_type='application/json')

    assert response.status_code == 400
    assert 'accountName' in response.json()['error']['details']


def test_an_account_name_another_applicant_holds_is_taken(client, applicant_client):
    Applicant.objects.create(email='other@x.uz', account_name='acme')
    applicant_client(profile=False)

    response = client.put(f'{BASE}/me', {'accountName': 'acme'}, content_type='application/json')

    assert response.status_code == 400


# --- organisation or private person ------------------------------------------

INDIVIDUAL = {
    'kind': 'individual',
    'contactName': 'Ali Valiyev',
    'phone': '+998901234567',
    'legalName': 'Valiyev Ali Karimovich',
    'taxId': '52001020303030',
    'accountName': 'valiyev',
}


def test_an_applicant_is_a_company_unless_they_say_otherwise(client, applicant_client):
    applicant_client()

    assert client.get(f'{BASE}/me').json()['data']['kind'] == 'company'


def test_an_individual_can_order_with_name_and_pinfl(client, applicant_client):
    applicant_client(profile=False)

    response = client.put(f'{BASE}/me', INDIVIDUAL, content_type='application/json')

    assert response.status_code == 200, response.content
    data = response.json()['data']
    assert data['kind'] == 'individual'
    assert data['missingForOrder'] == []


def test_an_individual_needs_a_pinfl_not_an_inn(client, applicant_client):
    applicant_client(profile=False)

    response = client.put(f'{BASE}/me', {**INDIVIDUAL, 'taxId': '123456789'}, content_type='application/json')

    assert response.status_code == 400
    assert set(response.json()['error']['details']) == {'taxId'}


def test_switching_to_individual_with_a_company_inn_on_file_is_refused(client, applicant_client):
    applicant = applicant_client()  # a company, ИНН 123456789

    response = client.put(f'{BASE}/me', {'kind': 'individual'}, content_type='application/json')

    assert response.status_code == 400
    assert 'taxId' in response.json()['error']['details']
    applicant.refresh_from_db()
    assert applicant.kind == 'company'


def test_an_individual_has_no_director(client, applicant_client):
    applicant = applicant_client()  # a company, with a director

    response = client.put(
        f'{BASE}/me', {'kind': 'individual', 'taxId': '52001020303030'}, content_type='application/json'
    )

    assert response.status_code == 200, response.content
    applicant.refresh_from_db()
    assert applicant.director == ''


def test_an_unknown_kind_is_refused(client, applicant_client):
    applicant_client(profile=False)

    response = client.put(f'{BASE}/me', {'kind': 'government'}, content_type='application/json')

    assert response.status_code == 400
    assert set(response.json()['error']['details']) == {'kind'}


def test_an_individual_with_an_inn_on_file_cannot_order(client, applicant_client, priced):
    # Rows from before the check, or written past the API, still cannot order.
    applicant = applicant_client(profile=False)
    Applicant.objects.filter(pk=applicant.pk).update(**{
        'kind': 'individual', 'contact_name': 'A', 'phone': '+998901234567',
        'legal_name': 'A', 'tax_id': '123456789', 'account_name': 'aaa',
    })

    response = client.post(f'{BASE}/orders', PACKAGE, content_type='application/json')

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'profile_incomplete'
    assert 'taxId' in response.json()['error']['details']['missing']


# --- catalog and quote --------------------------------------------------------


def test_catalog_offers_only_priced_resources(client, priced):
    data = client.get(f'{BASE}/catalog').json()['data']

    offered = {item['resource'] for item in data['items']}
    assert offered == {'vcpu', 'ram_gb', 'ssd_gb', 'hdd_gb', 'elastic_ip'}  # snapshots carry no price here
    assert data['terms'] == [1, 3, 6, 12]


def test_quote_prices_the_package(client, priced):
    data = client.post(f'{BASE}/quote', PACKAGE, content_type='application/json').json()['data']

    assert data['total'] == '237400.00'
    assert data['amountTiyin'] == PACKAGE_TIYIN
    assert [line['resource'] for line in data['lines']] == ['vcpu', 'ram_gb', 'ssd_gb']


def test_quote_multiplies_by_the_term(client, priced):
    data = client.post(
        f'{BASE}/quote', {**PACKAGE, 'months': 3}, content_type='application/json'
    ).json()['data']

    assert data['amountTiyin'] == PACKAGE_TIYIN * 3


def test_quote_adds_vat_when_configured(client, priced, settings):
    settings.BILLING_VAT_RATE = '12'
    settings.BILLING_PRICES_INCLUDE_VAT = False

    data = client.post(f'{BASE}/quote', PACKAGE, content_type='application/json').json()['data']

    assert data['subtotal'] == '237400.00'
    assert data['vatAmount'] == '28488.00'
    assert data['total'] == '265888.00'
    assert data['amountTiyin'] == 26_588_800


@pytest.mark.parametrize(
    'body, field',
    [
        ({'items': {'vcpu': 2, 'ram_gb': 4, 'ssd_gb': 50}, 'months': 2}, 'months'),
        ({'items': {'ram_gb': 4, 'ssd_gb': 50}, 'months': 1}, 'vcpu'),
        ({'items': {'vcpu': 2, 'ram_gb': 4}, 'months': 1}, 'items'),
        ({'items': {'vcpu': 2, 'ram_gb': 4, 'ssd_gb': 50, 'snapshot_gb': 10}, 'months': 1}, 'snapshot_gb'),
        ({'items': {'vcpu': 999, 'ram_gb': 4, 'ssd_gb': 50}, 'months': 1}, 'vcpu'),
        ({'items': {'vcpu': -1, 'ram_gb': 4, 'ssd_gb': 50}, 'months': 1}, 'vcpu'),
        ({'items': {'vcpu': 1.5, 'ram_gb': 4, 'ssd_gb': 50}, 'months': 1}, 'vcpu'),
        ({'items': {'gpu': 1, 'vcpu': 2, 'ram_gb': 4, 'ssd_gb': 50}, 'months': 1}, 'items'),
    ],
)
def test_quote_refuses_a_bad_package(client, priced, body, field):
    response = client.post(f'{BASE}/quote', body, content_type='application/json')

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'invalid_package'
    assert response.json()['error']['details']['field'] == field


def test_quote_with_no_price_list_offers_nothing(db):
    with pytest.raises(pricing.QuoteError):
        pricing.quote({'vcpu': 1, 'ram_gb': 1, 'ssd_gb': 10}, 1)


# --- orders -------------------------------------------------------------------


def test_placing_an_order_needs_a_complete_profile(client, applicant_client, priced):
    applicant_client(profile=False)

    response = client.post(f'{BASE}/orders', PACKAGE, content_type='application/json')

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'profile_incomplete'
    assert 'accountName' in response.json()['error']['details']['missing']


def test_an_order_costs_what_was_quoted_and_comes_with_a_link(client, applicant_client, priced):
    applicant = applicant_client()

    response = client.post(f'{BASE}/orders', PACKAGE, content_type='application/json')

    assert response.status_code == 201
    data = response.json()['data']
    assert data['amountTiyin'] == PACKAGE_TIYIN
    assert data['accountName'] == 'acme'
    assert data['paymentUrl'].startswith('https://checkout.paylov.test/checkout/create/')

    order = Order.objects.get()
    assert order.applicant == applicant
    assert order.email == 'client@acme.uz'
    assert order.amount_tiyin == PACKAGE_TIYIN


def test_an_applicant_sees_only_their_own_orders(client, applicant_client, priced):
    other = Applicant.objects.create(email='other@x.uz')
    foreign = Order.objects.create(applicant=other, amount_tiyin=100, expires_at='2030-01-01T00:00:00Z')
    applicant_client()

    assert client.get(f'{BASE}/orders').json()['data'] == []
    assert client.get(f'{BASE}/orders/{foreign.pk}').status_code == 404
    assert client.post(f'{BASE}/orders/{foreign.pk}/pay').status_code == 404


def test_no_second_order_while_one_is_paid(client, applicant_client, priced):
    applicant_client()
    client.post(f'{BASE}/orders', PACKAGE, content_type='application/json')
    Order.objects.update(status=Order.PAID)

    response = client.post(f'{BASE}/orders', PACKAGE, content_type='application/json')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'order_in_progress'


def test_the_account_name_is_fixed_once_paid(client, applicant_client, priced):
    applicant_client()
    client.post(f'{BASE}/orders', PACKAGE, content_type='application/json')
    Order.objects.update(status=Order.PAID)

    response = client.put(f'{BASE}/me', {'accountName': 'other-name'}, content_type='application/json')

    assert response.status_code == 400


def test_an_expired_order_gives_no_new_link(client, applicant_client, priced):
    applicant_client()
    order_id = client.post(f'{BASE}/orders', PACKAGE, content_type='application/json').json()['data']['id']
    Order.objects.update(status=Order.EXPIRED)

    response = client.post(f'{BASE}/orders/{order_id}/pay')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'order_not_payable'


def test_a_payable_order_gives_a_link_again(client, applicant_client, priced):
    applicant_client()
    order_id = client.post(f'{BASE}/orders', PACKAGE, content_type='application/json').json()['data']['id']

    response = client.post(f'{BASE}/orders/{order_id}/pay')

    assert response.status_code == 200
    assert response.json()['data']['paymentUrl'].startswith('https://checkout.paylov.test/')
