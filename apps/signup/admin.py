from django.contrib import admin

from .models import Applicant


@admin.register(Applicant)
class ApplicantAdmin(admin.ModelAdmin):
    list_display = ('email', 'account_name', 'legal_name', 'tax_id', 'created_at', 'last_login_at')
    search_fields = ('email', 'account_name', 'legal_name', 'tax_id')
    readonly_fields = ('created_at', 'updated_at', 'last_login_at')
