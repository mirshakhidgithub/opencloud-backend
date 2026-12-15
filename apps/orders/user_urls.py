from django.urls import path

from .user_views import SubscriptionOrderView, SubscriptionRenewView, SubscriptionView

urlpatterns = [
    path('subscription', SubscriptionView.as_view(), name='user-subscription'),
    path('subscription/renew', SubscriptionRenewView.as_view(), name='user-subscription-renew'),
    path('subscription/orders/<int:order_id>', SubscriptionOrderView.as_view(), name='user-subscription-order'),
]
