from django.urls import path

from .views import (
    CatalogView,
    LogoutView,
    MeView,
    OrderDetailView,
    OrderPayView,
    OrdersView,
    QuoteView,
    StartView,
    SubscriptionRenewView,
    SubscriptionView,
    VerifyView,
)

urlpatterns = [
    path('start', StartView.as_view(), name='signup-start'),
    path('verify', VerifyView.as_view(), name='signup-verify'),
    path('logout', LogoutView.as_view(), name='signup-logout'),
    path('me', MeView.as_view(), name='signup-me'),
    path('catalog', CatalogView.as_view(), name='signup-catalog'),
    path('quote', QuoteView.as_view(), name='signup-quote'),
    path('orders', OrdersView.as_view(), name='signup-orders'),
    path('orders/<int:order_id>', OrderDetailView.as_view(), name='signup-order'),
    path('orders/<int:order_id>/pay', OrderPayView.as_view(), name='signup-order-pay'),
    path('subscription', SubscriptionView.as_view(), name='signup-subscription'),
    path('subscription/renew', SubscriptionRenewView.as_view(), name='signup-subscription-renew'),
]
