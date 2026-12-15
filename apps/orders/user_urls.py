from django.urls import path

from .user_views import (
    SubscriptionChangeQuoteView,
    SubscriptionChangeView,
    SubscriptionDowngradeView,
    SubscriptionOrderView,
    SubscriptionRenewView,
    SubscriptionView,
)

urlpatterns = [
    path('subscription', SubscriptionView.as_view(), name='user-subscription'),
    path('subscription/renew', SubscriptionRenewView.as_view(), name='user-subscription-renew'),
    path('subscription/change/quote', SubscriptionChangeQuoteView.as_view(), name='user-subscription-change-quote'),
    path('subscription/change', SubscriptionChangeView.as_view(), name='user-subscription-change'),
    path('subscription/downgrade', SubscriptionDowngradeView.as_view(), name='user-subscription-downgrade'),
    path('subscription/orders/<int:order_id>', SubscriptionOrderView.as_view(), name='user-subscription-order'),
]
