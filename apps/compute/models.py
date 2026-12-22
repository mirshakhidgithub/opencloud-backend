from django.db import models


class MachineKey(models.Model):
    """A key pair the cabinet added to the cloud for one machine.

    It goes with the machine: deleting the machine deletes the key, unless
    another machine signs in with it. For Windows the private half is kept too,
    encrypted with the server's vault key, so the administrator password can be
    shown again from the cabinet without the client's key file.
    """

    vm_id = models.CharField(max_length=64, unique=True)
    key_name = models.CharField(max_length=128)
    key_id = models.CharField(max_length=64, blank=True)
    private_key = models.TextField(blank=True, help_text='Fernet-encrypted PEM; empty when not kept.')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.key_name} → {self.vm_id}'
