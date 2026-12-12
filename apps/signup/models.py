"""
People signing up for OpenCloud — before they have anything in the cloud.

Deliberately NOT `accounts.User`. That model mirrors a Zadara identity and is
created by a cloud login; an applicant has no cloud identity yet, and gets one
only once an operator approves their paid order. Until then they sign in with a
one-time code sent to their e-mail, on a session key of their own
(`signup.authentication`), which grants nothing anywhere else in the cabinet.
"""

from django.db import models
from django.db.models import Q


class Applicant(models.Model):
    # A company (or sole trader) gets a contract and invoices; a private person
    # pays as an individual, under their own name and ПИНФЛ.
    COMPANY = 'company'
    INDIVIDUAL = 'individual'
    KIND_CHOICES = [(COMPANY, 'Организация'), (INDIVIDUAL, 'Физическое лицо')]

    PINFL_LENGTH = 14

    email = models.EmailField(unique=True)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=COMPANY)

    contact_name = models.CharField(max_length=255, blank=True, default='')
    phone = models.CharField(max_length=32, blank=True, default='')

    # Who the invoice and the contract are made out to: the organisation's name,
    # or, for an individual, their full name.
    legal_name = models.CharField(max_length=255, blank=True, default='')
    # ИНН (9 digits) or ПИНФЛ (14); an individual has only a ПИНФЛ.
    tax_id = models.CharField('ИНН / ПИНФЛ', max_length=14, blank=True, default='')
    address = models.CharField(max_length=500, blank=True, default='')
    director = models.CharField(max_length=255, blank=True, default='')

    # The cloud account to create for them. Checked against the cloud when it is
    # set, and again when it is created — between the two someone else may take it.
    account_name = models.CharField(max_length=64, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    # What an order cannot be placed without.
    REQUIRED_FOR_ORDER = ('contact_name', 'phone', 'legal_name', 'tax_id', 'account_name')

    class Meta:
        db_table = 'signup_applicants'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['account_name'],
                condition=~Q(account_name=''),
                name='applicant_unique_account_name',
            ),
        ]

    def __str__(self):
        return self.email

    # DRF and permission classes ask these of whatever `request.user` is. Spelled
    # out so a check can never fall through to an AttributeError read as "allowed".
    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def is_anonymous(self) -> bool:
        return False

    @property
    def is_individual(self) -> bool:
        return self.kind == self.INDIVIDUAL

    def missing_for_order(self) -> list[str]:
        missing = [field for field in self.REQUIRED_FOR_ORDER if not getattr(self, field)]
        # An individual's ИНН will not do: the receipt is made out to the person.
        if self.is_individual and self.tax_id and len(self.tax_id) != self.PINFL_LENGTH:
            missing.append('tax_id')

        return missing
