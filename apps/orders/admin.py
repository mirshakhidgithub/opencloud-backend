"""Read-only views of orders and payments for whoever has /django-admin/.

Money rows are written by the callback and the verifier, never by hand here.
"""

from django.contrib import admin

from .models import Order, Payment


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    can_delete = False
    fields = ('transaction_id', 'amount_tiyin', 'is_duplicate', 'provider_status', 'verified_at', 'performed_at')
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ('id', 'status', 'email', 'amount_tiyin', 'created_at', 'paid_at')
    list_filter = ('status',)
    search_fields = ('email', 'description')
    readonly_fields = ('created_at', 'paid_at', 'amount_tiyin', 'currency')
    inlines = [PaymentInline]


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ('transaction_id', 'order', 'amount_tiyin', 'is_duplicate', 'provider_status', 'verified_at')
    list_filter = ('is_duplicate', 'provider_status')
    search_fields = ('transaction_id',)
    readonly_fields = [f.name for f in Payment._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
