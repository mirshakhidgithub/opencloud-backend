from django.urls import path

from .views import paylov_callback

urlpatterns = [
    path('paylov/callback', paylov_callback, name='paylov-callback'),
]
