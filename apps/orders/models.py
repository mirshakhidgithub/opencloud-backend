"""
Orders and the payments that settle them.

An order is what a customer asked for and what it costs, fixed at the moment it
was created: the amount Paylov is told to take is the amount on this row, so a
tariff change cannot reach an order someone is in the middle of paying.

The self-service flow: an applicant pays → an operator approves (the account
is then created in the cloud) or rejects (the money goes back).

    awaiting_payment ─┬─> paid ─┬─> approved ─> provisioning ─┬─> active
                      │         │                             └─> provision_failed (retry)
                      │         ├─> rejected            (payments refunded)
                      │         └─> payment_cancelled   (reversed at Paylov)
                      └─> expired ──> paid               (a late `perform`)

That is the first order, the one that creates the account (`kind` signup).
After it the account has a `Subscription`: its limits and a balance. Every
later payment is an order too — a top-up (`kind` renewal) — that nobody
reviews; its money goes on the balance, and the balance pays for the limits
day by day (`subscriptions.charge_due`):

    awaiting_payment ──> paid ──> applied   (the money is on the balance)
"""

from django.db import models
from django.utils import timezone

UZS = 860


class Order(models.Model):
    AWAITING_PAYMENT = 'awaiting_payment'
    PAID = 'paid'
    EXPIRED = 'expired'
    # Paid, then the payment was reversed at Paylov (by the customer or Paylov's
    # staff — `transaction.cancel`). The money is back with the customer.
    PAYMENT_CANCELLED = 'payment_cancelled'
    # An operator's decisions on a paid order.
    APPROVED = 'approved'
    REJECTED = 'rejected'
    # After approval: the account is being created in the cloud, is ready, or
    # creation stopped at a step (retried from the panel; every step resumes).
    PROVISIONING = 'provisioning'
    ACTIVE = 'active'
    PROVISION_FAILED = 'provision_failed'
    # A top-up whose money is confirmed and on the balance.
    APPLIED = 'applied'
    # Paid, but left to an operator (orders of the time before the balance,
    # when a paid change could go stale; nothing is held any more).
    HELD = 'held'

    STATUS_CHOICES = [
        (AWAITING_PAYMENT, 'Awaiting payment'),
        (PAID, 'Paid'),
        (EXPIRED, 'Expired'),
        (PAYMENT_CANCELLED, 'Payment cancelled'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (PROVISIONING, 'Provisioning'),
        (ACTIVE, 'Active'),
        (PROVISION_FAILED, 'Provisioning failed'),
        (APPLIED, 'Applied'),
        (HELD, 'Held for an operator'),
    ]

    # What the order is for.
    SIGNUP = 'signup'
    # Money onto the balance: months of the limits it was priced at (and,
    # when those differ from the current ones, the switch to them).
    RENEWAL = 'renewal'
    # More of some resource for the rest of a paid period, at its prorated
    # price — before the balance; its money is credited like a top-up's.
    UPGRADE = 'upgrade'
    KIND_CHOICES = [(SIGNUP, 'Sign-up'), (RENEWAL, 'Top-up'), (UPGRADE, 'Upgrade')]
    # Orders that pay into an existing subscription.
    PAID_TIME_KINDS = (RENEWAL, UPGRADE)

    # How it is paid. A bank transfer is confirmed by an operator by hand.
    CARD = 'card'
    BANK = 'bank'
    METHOD_CHOICES = [(CARD, 'Card (Paylov)'), (BANK, 'Bank transfer')]

    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default=AWAITING_PAYMENT, db_index=True)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=SIGNUP, db_index=True)
    method = models.CharField(max_length=8, choices=METHOD_CHOICES, default=CARD)
    # The account a renewal pays for. Null on a sign-up order: its account does
    # not exist yet (it gets one when provisioned — `Subscription.origin`).
    subscription = models.ForeignKey(
        'orders.Subscription', null=True, blank=True, related_name='orders', on_delete=models.PROTECT
    )

    # Null only for orders made by hand (`manage.py paylov test-order`).
    applicant = models.ForeignKey(
        'signup.Applicant', null=True, blank=True, related_name='orders', on_delete=models.PROTECT
    )
    # The cloud account this order is for, as it was when ordered.
    account_name = models.CharField(max_length=64, blank=True, default='')
    months = models.PositiveSmallIntegerField(default=1)

    # Who to talk to. The customer identity proper (registration) comes with the
    # sign-up stage; an order needs a contact either way.
    email = models.EmailField(blank=True, default='')
    description = models.CharField(max_length=255, blank=True, default='')
    # The package as ordered — resource → quantity, with the prices used —
    # kept verbatim so the order still says what was bought after a tariff edit.
    items = models.JSONField(default=list, blank=True)
    # What a renewal or upgrade was priced against — the subscription as it
    # stood — and, once applied, what applying it changed, so a reversal can
    # undo exactly that (`subscriptions.apply`, `subscriptions.reverse`).
    basis = models.JSONField(default=dict, blank=True)

    # Integers in tiyin (1/100 sum). Money never passes through a float here.
    amount_tiyin = models.PositiveBigIntegerField()
    currency = models.PositiveSmallIntegerField(default=UZS)

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    paid_at = models.DateTimeField(null=True, blank=True)

    # Operator decisions. `*_by` is the operator's e-mail verbatim: an operator
    # row may be deleted, the decision must still say who made it.
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.CharField(max_length=255, blank=True, default='')
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.CharField(max_length=255, blank=True, default='')
    reject_reason = models.TextField(blank=True, default='')

    # What was created in the cloud. Saved after each step, so a retry resumes
    # where the last attempt stopped instead of creating things twice.
    zadara_domain_id = models.CharField(max_length=64, blank=True, default='')
    zadara_project_id = models.CharField(max_length=64, blank=True, default='')
    zadara_user_id = models.CharField(max_length=64, blank=True, default='')
    zadara_username = models.CharField(max_length=255, blank=True, default='')
    # The account quotas last written to the cloud: paid package + system overhead.
    quota_limits = models.JSONField(default=dict, blank=True)
    # Elastic IPs the account holds, as last counted by the quota sync. This
    # cloud has no quota for them, so they are watched instead of capped.
    elastic_ips_used = models.PositiveIntegerField(default=0)
    provision_step = models.CharField(max_length=32, blank=True, default='')
    provision_error = models.TextField(blank=True, default='')
    provisioned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'orders'
        ordering = ['-created_at']

    def __str__(self):
        return f'Order #{self.pk} ({self.status})'

    @property
    def is_payable(self) -> bool:
        return self.status == self.AWAITING_PAYMENT and self.expires_at > timezone.now()

    def settling_payment(self):
        """The payment the order stands on: live and not a duplicate."""
        return self.payments.filter(cancelled_at__isnull=True, is_duplicate=False).order_by('performed_at').first()


class Payment(models.Model):
    """One `transaction.perform` from Paylov: money taken for an order.

    The callback alone is a claim. `verified_at` is set once Paylov's own API,
    asked with our credentials, confirms the transaction as paid — nothing
    downstream (approval, provisioning) should act on an unverified payment.
    """

    PAYLOV = 'paylov'
    # A bank transfer an operator saw arrive (`subscriptions.mark_transfer_received`).
    BANK = 'bank'

    order = models.ForeignKey(Order, related_name='payments', on_delete=models.PROTECT)
    provider = models.CharField(max_length=32, default=PAYLOV)
    transaction_id = models.CharField(max_length=64)

    amount_tiyin = models.PositiveBigIntegerField()
    currency = models.PositiveSmallIntegerField(default=UZS)

    # Paid an order that was already paid (two checkouts racing). The money is
    # real and has to go back; the order does not change.
    is_duplicate = models.BooleanField(default=False)

    # Last status Paylov's API reported: payed, cancel, refunded, ...
    provider_status = models.CharField(max_length=32, blank=True, default='')
    verified_at = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    # Reversed at Paylov (`transaction.cancel` webhook). A cancelled payment
    # pays for nothing, whatever it was verified as before.
    cancelled_at = models.DateTimeField(null=True, blank=True)
    # Our own refund request (`/merchant/payment/cancel/`). A failed one keeps
    # Paylov's error code here until an operator retries it.
    refund_requested_at = models.DateTimeField(null=True, blank=True)
    refund_error = models.CharField(max_length=64, blank=True, default='')

    performed_at = models.DateTimeField(auto_now_add=True)
    # The callback's params verbatim, for the day someone disputes a payment.
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = 'payments'
        ordering = ['-performed_at']
        constraints = [
            models.UniqueConstraint(fields=['provider', 'transaction_id'], name='payment_unique_transaction'),
        ]

    def __str__(self):
        return f'{self.provider}:{self.transaction_id} → order #{self.order_id}'


class Subscription(models.Model):
    """A self-service account after its first order: the limits it has, and
    the money it has to pay for them.

    The balance is paid into by orders and charged once a day, on the
    customers' calendar, for that day at the limits of the moment — a month's
    price split over the month's days, so a whole month costs the monthly
    price. It may go below zero: that is the debt, and the next money pays it
    first. `paid_until` is where the balance runs out — the start of the first
    day it does not cover — kept on every movement, for the cabinet, the
    reminders and the operators' lists.
    """

    # The order that created the account.
    origin = models.OneToOneField(Order, related_name='created_subscription', on_delete=models.PROTECT)
    applicant = models.ForeignKey('signup.Applicant', related_name='subscriptions', on_delete=models.PROTECT)
    account_name = models.CharField(max_length=64, unique=True)
    zadara_domain_id = models.CharField(max_length=64, unique=True)

    # resource → quantity, as `orders.quotas.package` reads an order.
    limits = models.JSONField(default=dict)
    paid_until = models.DateTimeField()

    # Tiyin; below zero is a debt. Only moved with a `LedgerEntry` beside it.
    balance_tiyin = models.BigIntegerField(default=0)
    # The last day (Asia/Tashkent) charged. Null on an account from before the
    # balance: its first charge run turns the time it had paid into money.
    charged_through = models.DateField(null=True, blank=True)

    # The last reminder sent, as "<paid_until date>:<stage>", so a daily run
    # sends each one once.
    last_reminder = models.CharField(max_length=32, blank=True, default='')

    # Suspension: set while the account is cut off for not paying. What is
    # wanted is here; whether the cloud already does it is `cloud_blocked`,
    # and the worker brings the two together (`orders.suspension`).
    AUTO = 'auto'
    suspended_at = models.DateTimeField(null=True, blank=True)
    # 'auto' (an individual's debt outlived the grace days), or the operator's e-mail.
    suspended_by = models.CharField(max_length=255, blank=True, default='')
    suspend_reason = models.CharField(max_length=500, blank=True, default='')
    # The account is disabled in the cloud and its machines are stopped.
    cloud_blocked = models.BooleanField(default=False)
    # The machines we stopped — the ones to start again, and no others.
    stopped_vms = models.JSONField(default=list, blank=True)
    # The last thing the cloud refused while blocking or unblocking; retried.
    cloud_error = models.CharField(max_length=500, blank=True, default='')
    # The operators were told the data-keeping period is over (once).
    retention_notified = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'subscriptions'
        ordering = ['paid_until']

    def __str__(self):
        return f'{self.account_name} (paid until {self.paid_until:%Y-%m-%d})'

    @property
    def is_overdue(self) -> bool:
        return self.paid_until <= timezone.now()

    @property
    def email(self) -> str:
        return self.applicant.email or self.origin.email

    @property
    def is_suspended(self) -> bool:
        return self.suspended_at is not None


class LedgerEntry(models.Model):
    """One movement of a subscription's balance. The balance is the sum of
    them; `balance_after` is the running total, for reading without adding up."""

    # Time paid before the balance, turned into money once.
    OPENING = 'opening'
    # An order's confirmed money.
    PAYMENT = 'payment'
    # One day at the limits of that day.
    CHARGE = 'charge'
    # The rest of a day at limits raised during it.
    CHANGE = 'change'
    # An order's money given back (Paylov reversed it).
    REVERSAL = 'reversal'
    KIND_CHOICES = [
        (OPENING, 'Opening balance'),
        (PAYMENT, 'Payment'),
        (CHARGE, 'Daily charge'),
        (CHANGE, 'Limits raised'),
        (REVERSAL, 'Payment reversed'),
    ]

    subscription = models.ForeignKey(Subscription, related_name='ledger', on_delete=models.PROTECT)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    # Signed tiyin: money in is positive, charges negative.
    amount_tiyin = models.BigIntegerField()
    balance_after = models.BigIntegerField()
    # The day a charge is for.
    day = models.DateField(null=True, blank=True)
    order = models.ForeignKey(Order, null=True, blank=True, related_name='ledger', on_delete=models.PROTECT)
    # The limits a charge was made at.
    limits = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'subscription_ledger'
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['subscription', 'day'], condition=models.Q(kind='charge'), name='ledger_one_charge_a_day'
            ),
        ]

    def __str__(self):
        return f'{self.subscription_id} {self.kind} {self.amount_tiyin}'
