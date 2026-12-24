from django.urls import path

from .views import (
    VmActionView,
    VmConsolePasswordView,
    VmConsoleView,
    VmCreateOptionsView,
    VmCreateView,
    VmDetailView,
    VmListView,
    VmMetricsView,
    VmPasswordDataView,
    VmPasswordView,
    VmPublicIpView,
)

urlpatterns = [
    path('vms', VmListView.as_view(), name='user-vms'),
    # Before `vms/<vm_id>`, which would otherwise take these words for an id.
    path('vms/create-options', VmCreateOptionsView.as_view(), name='user-vm-create-options'),
    path('vms/create', VmCreateView.as_view(), name='user-vm-create'),
    path('vms/<str:vm_id>', VmDetailView.as_view(), name='user-vm-detail'),
    path('vms/<str:vm_id>/actions', VmActionView.as_view(), name='user-vm-actions'),
    path('vms/<str:vm_id>/console', VmConsoleView.as_view(), name='user-vm-console'),
    path('vms/<str:vm_id>/public-ip', VmPublicIpView.as_view(), name='user-vm-public-ip'),
    path('vms/<str:vm_id>/password', VmPasswordView.as_view(), name='user-vm-password'),
    path('vms/<str:vm_id>/console-password', VmConsolePasswordView.as_view(), name='user-vm-console-password'),
    path('vms/<str:vm_id>/password-data', VmPasswordDataView.as_view(), name='user-vm-password-data'),
    path('vms/<str:vm_id>/metrics', VmMetricsView.as_view(), name='user-vm-metrics'),
]
