from django.urls import path

from .auth_views import (
    CsrfView,
    LoginVerifyView,
    LoginView,
    LogoutView,
    MeView,
    PasswordChangeView,
)
from .billing_views import (
    AccountBillingView,
    AccountInvoiceView,
    AccountProfileView,
    BillingOverviewView,
    InvoiceListView,
    TariffView,
)
from .order_views import (
    OrderApproveView,
    OrderDetailView,
    OrderProvisionView,
    OrderRejectView,
    OrdersView,
    PaymentRefundView,
)
from .views import (
    AccountDetailView,
    AccountsView,
    ActivityView,
    AuditView,
    HealthView,
    ResourcesView,
    TrafficView,
    UserDetailView,
    UsersView,
)

urlpatterns = [
    path('auth/csrf', CsrfView.as_view(), name='platform-csrf'),
    path('auth/login', LoginView.as_view(), name='platform-login'),
    path('auth/login/verify', LoginVerifyView.as_view(), name='platform-login-verify'),
    path('auth/logout', LogoutView.as_view(), name='platform-logout'),
    path('auth/me', MeView.as_view(), name='platform-me'),
    path('auth/password', PasswordChangeView.as_view(), name='platform-password'),
    path('accounts', AccountsView.as_view(), name='platform-accounts'),
    path('accounts/<str:account_id>', AccountDetailView.as_view(), name='platform-account-detail'),
    path('users', UsersView.as_view(), name='platform-users'),
    path('users/<str:user_id>', UserDetailView.as_view(), name='platform-user-detail'),
    path('resources', ResourcesView.as_view(), name='platform-resources'),
    path('traffic', TrafficView.as_view(), name='platform-traffic'),
    path('health', HealthView.as_view(), name='platform-health'),
    path('audit', AuditView.as_view(), name='platform-audit'),
    path('activity', ActivityView.as_view(), name='platform-activity'),
    path('billing', BillingOverviewView.as_view(), name='platform-billing'),
    path('billing/<str:account>', AccountBillingView.as_view(), name='platform-account-billing'),
    path('billing/<str:account>/invoice', AccountInvoiceView.as_view(), name='platform-account-invoice'),
    path('billing/<str:account>/profile', AccountProfileView.as_view(), name='platform-account-profile'),
    path('invoices', InvoiceListView.as_view(), name='platform-invoices'),
    path('tariffs', TariffView.as_view(), name='platform-tariffs'),
    path('orders', OrdersView.as_view(), name='platform-orders'),
    path('orders/<int:order_id>', OrderDetailView.as_view(), name='platform-order'),
    path('orders/<int:order_id>/approve', OrderApproveView.as_view(), name='platform-order-approve'),
    path('orders/<int:order_id>/reject', OrderRejectView.as_view(), name='platform-order-reject'),
    path('orders/<int:order_id>/provision', OrderProvisionView.as_view(), name='platform-order-provision'),
    path('payments/<int:payment_id>/refund', PaymentRefundView.as_view(), name='platform-payment-refund'),
]
